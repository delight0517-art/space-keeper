#!/usr/bin/env python3
"""Google Drive backup & stale-item offload judgment/execution for Space Steward MCP.

Classifies stale items into:
- closed_logs -> backup_to_drive_then_delete
- stale_codex_sessions -> backup_to_drive_then_delete
- idle_media -> backup_to_drive_then_symlink
- preserved -> active/open items with explicit reasons
"""

from __future__ import annotations

import filecmp
import os
import re
import shutil
import subprocess
import tarfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
NO_BACKUP_CACHE_NAMES = frozenset({
    "build", ".build", ".dart_tool", "Pods", "node_modules", ".gradle",
    "xcuserdata", "DerivedData", "Carthage", "target", "__pycache__", ".next", ".venv", "venv",
})
MEDIA_EXTS = frozenset({
    ".mp4", ".mov", ".m4v", ".mkv", ".avi", ".wav", ".aiff", ".flac",
    ".png", ".jpg", ".jpeg", ".heic", ".psd", ".zip", ".dmg", ".iso",
})


def _find_no_backup_subdirs(root: Path) -> List[Path]:
    found: List[Path] = []
    if not root.is_dir():
        return found
    for dirpath, dirnames, _ in os.walk(root, followlinks=False):
        keep: List[str] = []
        for d in dirnames:
            if d in NO_BACKUP_CACHE_NAMES or d.startswith("moasis-cargo-target"):
                found.append(Path(dirpath) / d)
            else:
                keep.append(d)
        dirnames[:] = keep
    return found


def _newest_descendant_age_days(root: Path, now: float) -> float:
    newest = 0.0
    try:
        newest = root.stat().st_mtime
    except OSError:
        return 0.0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in NO_BACKUP_CACHE_NAMES and d != ".git"]
        for fn in filenames:
            try:
                mt = (Path(dirpath) / fn).stat().st_mtime
                if mt > newest:
                    newest = mt
            except OSError:
                continue
    return max(0.0, (now - newest) / 86400.0)


def _registered_mcp_paths(home_dir: Path) -> List[Path]:
    paths: List[Path] = []
    for cfg in (home_dir / ".gemini/config/mcp_config.json", home_dir / ".codex/config.toml"):
        if not cfg.exists():
            continue
        try:
            text = cfg.read_text(encoding="utf-8", errors="ignore")
            for m in re.findall(r"/Users/[^\"'\s]+", text):
                paths.append(Path(m))
        except OSError:
            continue
    return paths


def discover_google_drive_root(home: Optional[Path] = None) -> Optional[Path]:
    home_dir = (home or Path.home()).resolve()
    cloud_dir = home_dir / "Library" / "CloudStorage"
    if not cloud_dir.exists():
        return None
    for child in sorted(cloud_dir.iterdir()):
        if child.is_dir() and child.name.startswith("GoogleDrive-"):
            my_drive = child / "My Drive"
            if my_drive.exists():
                return my_drive
    return None


def _has_open_files(path: Path) -> bool:
    lsof = Path("/usr/sbin/lsof")
    if not lsof.exists():
        return False
    try:
        flag = "+D" if path.is_dir() else ""
        cmd = [str(lsof), flag, str(path)] if flag else [str(lsof), str(path)]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5, check=False)
        return bool(res.stdout.strip())
    except Exception:
        return True


def _dir_size_kb(path: Path) -> int:
    try:
        res = subprocess.run(["du", "-sk", str(path)], capture_output=True, text=True, timeout=15, check=False)
        if res.returncode == 0 and res.stdout.strip():
            return int(res.stdout.strip().split()[0])
    except Exception:
        pass
    return 0


def _age_days(path: Path, now: float) -> float:
    try:
        return max(0.0, (now - path.stat().st_mtime) / 86400.0)
    except OSError:
        return 0.0


def scan_stale_offload(
    *,
    active_hours: float = 72.0,
    log_min_mb: float = 50.0,
    codex_days: int = 14,
    media_min_mb: float = 50.0,
    media_days: int = 7,
    limit: int = 50,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    home_dir = (home or Path.home()).resolve()
    drive_root = discover_google_drive_root(home_dir)
    now = time.time()
    active_days = active_hours / 24.0

    candidates: List[Dict[str, Any]] = []
    preserved: List[Dict[str, Any]] = []

    # 1. Closed logs (>= log_min_mb) -> ephemeral logs do NOT need Google Drive backup
    log_roots = [
        home_dir / "Library" / "Logs" / "4VPN" / "Diagnostics",
        home_dir / ".gemini" / "antigravity-cli" / "log",
        home_dir / "Library" / "Logs" / "ForAI",
    ]
    for lr in log_roots:
        if not lr.exists() or lr.is_symlink():
            continue
        kb = _dir_size_kb(lr)
        mb = round(kb / 1024.0, 2)
        if mb < log_min_mb:
            continue
        if _has_open_files(lr):
            preserved.append({"path": str(lr), "kind": "closed_logs", "reason": "열린 로그 파일(lsof) 감지"})
            continue
        candidates.append({
            "path": str(lr),
            "kind": "closed_logs",
            "judgment": "delete_no_backup_needed",
            "reason": f"백업 불필요 닫힌 로그 {mb} MB (>= {log_min_mb} MB)",
            "sizeKB": kb,
            "sizeMB": mb,
            "driveDestSubdir": None,
        })

    # 2. Stale Codex session folders (~/Documents/Codex/YYYY-MM-DD)
    mcp_paths = _registered_mcp_paths(home_dir)
    codex_dir = home_dir / "Documents" / "Codex"
    if codex_dir.exists():
        for entry in sorted(codex_dir.iterdir()):
            if not entry.is_dir() or entry.is_symlink() or not DATE_DIR_RE.match(entry.name):
                continue
            resolved_entry = entry.resolve()
            if any(resolved_entry == mp or resolved_entry in mp.parents for mp in mcp_paths):
                preserved.append({"path": str(entry), "kind": "stale_codex_sessions", "reason": "등록된 MCP 서버 경로 포함"})
                continue
            age = _newest_descendant_age_days(entry, now)
            if age < max(codex_days, active_days):
                preserved.append({"path": str(entry), "kind": "stale_codex_sessions", "reason": f"최근 {round(age, 1)}일 내 하위 파일 활동"})
                continue
            if _has_open_files(entry):
                preserved.append({"path": str(entry), "kind": "stale_codex_sessions", "reason": "열린 파일(lsof) 감지"})
                continue

            cache_subdirs = _find_no_backup_subdirs(entry)
            cache_kb = 0
            for cdir in cache_subdirs:
                ckb = _dir_size_kb(cdir)
                cmb = round(ckb / 1024.0, 2)
                if cmb >= 1.0:
                    cache_kb += ckb
                    candidates.append({
                        "path": str(cdir),
                        "kind": "stale_codex_caches",
                        "judgment": "delete_no_backup_needed",
                        "reason": f"백업 불필요 빌드/의존성 캐시 ({cmb} MB)",
                        "sizeKB": ckb,
                        "sizeMB": cmb,
                        "driveDestSubdir": None,
                    })

            kb = _dir_size_kb(entry)
            non_cache_kb = max(0, kb - cache_kb)
            non_cache_mb = round(non_cache_kb / 1024.0, 2)
            if non_cache_mb < 10.0:
                continue
            candidates.append({
                "path": str(entry),
                "kind": "stale_codex_sessions",
                "judgment": "backup_to_drive_then_delete",
                "reason": f"{round(age, 1)}일 경과 Codex 세션 (캐시 제외 {non_cache_mb} MB)",
                "sizeKB": non_cache_kb,
                "sizeMB": non_cache_mb,
                "driveDestSubdir": "Mac Storage Recovery/Codex Sessions",
            })

    # 3. Large idle media files
    media_roots = [home_dir / "Desktop", home_dir / "Documents", home_dir / "Movies", home_dir / "Pictures"]
    min_media_bytes = int(media_min_mb * 1024 * 1024)
    for mr in media_roots:
        if not mr.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(mr, followlinks=False):
            cur = Path(dirpath)
            dirnames[:] = [d for d in dirnames if d not in ("Codex", "appDev", ".git", "node_modules")]
            if len(cur.parts) - len(mr.parts) > 4:
                dirnames[:] = []
                continue
            for fn in filenames:
                fp = cur / fn
                if fp.is_symlink() or fp.suffix.lower() not in MEDIA_EXTS:
                    continue
                try:
                    st = fp.stat()
                except OSError:
                    continue
                if st.st_size < min_media_bytes:
                    continue
                age = max(0.0, (now - st.st_mtime) / 86400.0)
                if age < media_days:
                    preserved.append({"path": str(fp), "kind": "idle_media", "reason": f"최근 {round(age, 1)}일 내 수정"})
                    continue
                if _has_open_files(fp):
                    preserved.append({"path": str(fp), "kind": "idle_media", "reason": "열린 파일(lsof) 감지"})
                    continue
                kb = max(1, st.st_size // 1024)
                mb = round(st.st_size / (1024 * 1024), 2)
                candidates.append({
                    "path": str(fp),
                    "kind": "idle_media",
                    "judgment": "backup_to_drive_then_symlink",
                    "reason": f"{round(age, 1)}일 유휴 미디어 ({mb} MB)",
                    "sizeKB": kb,
                    "sizeMB": mb,
                    "driveDestSubdir": f"Mac Storage Recovery/Media Backup/{datetime.now().strftime('%Y-%m-%d')}",
                })

    candidates.sort(key=lambda x: x["sizeKB"], reverse=True)
    total_kb = sum(c["sizeKB"] for c in candidates)
    return {
        "ok": True,
        "googleDriveAvailable": drive_root is not None,
        "googleDriveRoot": str(drive_root) if drive_root else None,
        "candidateCount": len(candidates),
        "totalReclaimableMB": round(total_kb / 1024.0, 2),
        "totalReclaimableGB": round(total_kb / (1024.0 * 1024.0), 2),
        "items": candidates[:limit],
        "preservedCount": len(preserved),
        "preserved": preserved[:30],
    }


def _append_restore_index(index_path: Path, entry_line: str) -> None:
    index_path.parent.mkdir(parents=True, exist_ok=True)
    with index_path.open("a", encoding="utf-8") as fh:
        fh.write(entry_line.rstrip("\n") + "\n")


def apply_stale_offload(
    paths: Optional[Sequence[str]] = None,
    *,
    max_items: int = 10,
    home: Optional[Path] = None,
    restore_index_path: Optional[Path] = None,
) -> Dict[str, Any]:
    home_dir = (home or Path.home()).resolve()
    drive_root = discover_google_drive_root(home_dir)
    scan = scan_stale_offload(home=home_dir, limit=100)
    by_path = {item["path"]: item for item in scan["items"]}
    if paths:
        targets = [by_path[str(Path(p).expanduser().resolve())] for p in paths if str(Path(p).expanduser().resolve()) in by_path]
    else:
        targets = scan["items"][:max_items]

    targets.sort(key=lambda x: 0 if x["judgment"] == "delete_no_backup_needed" else 1)

    index_file = restore_index_path or (home_dir / "appDev" / "AI_RESTORE_INDEX.md")
    backed_up: List[Dict[str, Any]] = []
    deleted_direct: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    for item in targets[:max_items]:
        src = Path(item["path"])
        if not src.exists() or src.is_symlink():
            skipped.append({"path": str(src), "reason": "missing_or_symlink"})
            continue
        if _has_open_files(src):
            skipped.append({"path": str(src), "reason": "open_files"})
            continue

        if item["judgment"] == "delete_no_backup_needed":
            if src.is_dir():
                shutil.rmtree(src)
            else:
                src.unlink()
            deleted_direct.append({
                "path": str(src),
                "judgment": item["judgment"],
                "freedMB": item["sizeMB"],
            })
            continue

        if drive_root is None:
            skipped.append({"path": str(src), "reason": "google_drive_unavailable"})
            continue

        dest_dir = drive_root / item["driveDestSubdir"]
        dest_dir.mkdir(parents=True, exist_ok=True)

        if item["judgment"] == "backup_to_drive_then_delete":
            archive_path = dest_dir / f"{src.name}_{stamp}.tar.gz"
            with tarfile.open(archive_path, "w:gz") as tf:
                tf.add(src, arcname=src.name)
            # Verify archive readability before local deletion
            with tarfile.open(archive_path, "r:gz") as tf:
                members = tf.getmembers()
                if not members:
                    raise RuntimeError(f"아카이브 검증 실패(빈 아카이브): {archive_path}")
            if src.is_dir():
                shutil.rmtree(src)
            else:
                src.unlink()
            _append_restore_index(
                index_file,
                f"- [{stamp}] `{src}` -> `{archive_path}` ({item['sizeMB']} MB, {item['kind']})",
            )
            backed_up.append({
                "path": str(src),
                "archivePath": str(archive_path),
                "judgment": item["judgment"],
                "freedMB": item["sizeMB"],
            })
        elif item["judgment"] == "backup_to_drive_then_symlink":
            dest_file = dest_dir / src.name
            if dest_file.exists():
                dest_file = dest_dir / f"{src.stem}_{stamp}{src.suffix}"
            shutil.copy2(src, dest_file)
            if not filecmp.cmp(src, dest_file, shallow=False):
                dest_file.unlink(missing_ok=True)
                raise RuntimeError(f"미디어 바이트 검증(cmp) 실패: {dest_file}")
            src.unlink()
            src.symlink_to(dest_file)
            _append_restore_index(
                index_file,
                f"- [{stamp}] `{src}` -> `{dest_file}` (symlink, {item['sizeMB']} MB)",
            )
            backed_up.append({
                "path": str(src),
                "drivePath": str(dest_file),
                "judgment": item["judgment"],
                "freedMB": item["sizeMB"],
            })

    return {
        "ok": True,
        "googleDriveRoot": str(drive_root) if drive_root else None,
        "deletedDirectCount": len(deleted_direct),
        "backedUpCount": len(backed_up),
        "skippedCount": len(skipped),
        "deletedDirect": deleted_direct,
        "backedUp": backed_up,
        "skipped": skipped,
    }

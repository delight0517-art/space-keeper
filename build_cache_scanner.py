#!/usr/bin/env python3
"""Deep build-cache & global developer cache scanner/cleaner for Space Steward MCP.

Bridges the gap between generated_cleanup.py's narrow inventory and deep
build/global cache discovery (Xcode DerivedData, Flutter/Dart, Cargo/moasis,
CocoaPods, Gradle, Node, Codex caches, and unavailable iOS simulators) while
enforcing active-project (6h) and open-file (lsof) safety guards.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SAFE_DIR_NAMES = frozenset({
    "build",
    ".build",
    ".dart_tool",
    "Pods",
    "node_modules",
    ".gradle",
    "xcuserdata",
    "DerivedData",
    "Carthage",
    "target",
})

GLOBAL_SAFE_CACHES: Tuple[Tuple[str, str], ...] = (
    ("Library/Developer/Xcode/DerivedData", "Xcode DerivedData"),
    ("Library/Developer/CoreSimulator/Caches", "CoreSimulator Caches"),
    ("Library/Caches/DeleteFix/flutter_space_safe_paths", "DeleteFix Flutter cache"),
    ("Library/Caches/com.openai.codex", "Codex app cache"),
    ("Library/Caches/Codex", "Codex CLI cache"),
    ("Library/Caches/CocoaPods", "CocoaPods global cache"),
    ("Library/Caches/Homebrew", "Homebrew download cache"),
    (".gradle/caches", "Gradle global cache"),
    (".cargo/registry/cache", "Cargo registry cache"),
    (".npm/_cacache", "npm global cache"),
    ("Library/Caches/pnpm", "pnpm global cache"),
    ("Library/Caches/pip", "pip global cache"),
)

ALLOWED_CLEAN_BASENAMES = frozenset({
    *SAFE_DIR_NAMES,
    "flutter_space_safe_paths",
    "com.openai.codex",
    "Codex",
    "CocoaPods",
    "Homebrew",
    "Caches",
    "caches",
    "cache",
    "_cacache",
    "pnpm",
    "pip",
})

PRESERVE_PARENT_SUFFIXES = (
    "/Library/Developer/Xcode/DerivedData",
    "/Library/Developer/CoreSimulator/Caches",
    "/Library/Caches/DeleteFix/flutter_space_safe_paths",
    "/Library/Caches/com.openai.codex",
    "/Library/Caches/Codex",
    "/Library/Caches/CocoaPods",
    "/Library/Caches/Homebrew",
    "/.gradle/caches",
    "/.cargo/registry/cache",
    "/.npm/_cacache",
    "/Library/Caches/pnpm",
    "/Library/Caches/pip",
)


def _is_allowed_basename(name: str) -> bool:
    # Keep Xcode's compiler-cache names in sync with the exact-path cleanup
    # review. These directories are intentionally nested below DerivedData,
    # so the project-cache scanner never discovers them by basename alone.
    try:
        import generated_cleanup  # type: ignore

        xcode_cache_names = generated_cleanup.XCODE_CACHE_NAMES
    except (ImportError, AttributeError):
        xcode_cache_names = frozenset()
    return (
        name in ALLOWED_CLEAN_BASENAMES
        or name in xcode_cache_names
        or name.startswith("moasis-cargo-target")
    )


def _dir_size_kb(path: Path) -> int:
    try:
        res = subprocess.run(
            ["du", "-sk", str(path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return int(res.stdout.strip().split()[0])
    except Exception:
        pass
    return 0


def _has_open_files(path: Path) -> bool:
    lsof = Path("/usr/sbin/lsof")
    if not lsof.exists():
        return False
    try:
        res = subprocess.run(
            [str(lsof), "+D", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=False,
        )
        return bool(res.stdout.strip())
    except Exception:
        return False


def _project_root_for_cache(cache_path: Path, scan_roots: Sequence[Path]) -> Optional[Path]:
    for parent in cache_path.parents:
        if (parent / ".git").exists() or (parent / "pubspec.yaml").exists() or (parent / "package.json").exists() or (parent / "Cargo.toml").exists():
            return parent
        if parent in scan_roots:
            break
    return cache_path.parent


def _is_recently_active(path: Path, active_hours: float, now: Optional[float] = None) -> bool:
    if active_hours <= 0:
        return False
    cutoff = (now or time.time()) - (active_hours * 3600.0)
    try:
        if path.stat().st_mtime >= cutoff:
            return True
    except OSError:
        return True
    if (path / ".git").exists():
        try:
            res = subprocess.run(
                ["git", "-C", str(path), "log", "-1", "--format=%ct"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip().isdigit():
                if int(res.stdout.strip()) >= cutoff:
                    return True
        except Exception:
            pass
    # Bounded check of top-level & 1-level-deep source files/dirs
    try:
        for child in path.iterdir():
            if child.name in SAFE_DIR_NAMES or child.name == ".git":
                continue
            try:
                if child.stat().st_mtime >= cutoff:
                    return True
            except OSError:
                continue
    except OSError:
        pass
    return False


def _has_release_deliverable(target: Path) -> bool:
    try:
        import generated_cleanup  # type: ignore

        return bool(generated_cleanup._contains_release_deliverable(target))
    except Exception:
        return False


def scan_build_caches(
    *,
    roots: Optional[Sequence[Path]] = None,
    active_hours: float = 6.0,
    min_mb: float = 1.0,
    limit: int = 100,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    home_dir = (home or Path.home()).resolve()
    if roots is None:
        raw_roots = [
            home_dir / "appDev",
            home_dir / "Documents" / "Codex",
            home_dir / "Desktop" / "appDev",
        ]
        scan_roots: List[Path] = []
        seen_real: set[Path] = set()
        for r in raw_roots:
            if r.exists():
                real_r = r.resolve()
                if real_r not in seen_real:
                    seen_real.add(real_r)
                    scan_roots.append(real_r)
    else:
        scan_roots = [Path(r).expanduser().resolve() for r in roots if Path(r).expanduser().exists()]

    min_kb = max(1, int(min_mb * 1024))
    candidates: List[Dict[str, Any]] = []
    preserved: List[Dict[str, Any]] = []
    seen_paths: set[str] = set()
    now = time.time()

    # 1. Deep project build-cache walk (pruning matched cache dirs so we don't double count)
    for root in scan_roots:
        root_depth = len(root.parts)
        for dirpath, dirnames, _filenames in os.walk(root, followlinks=False):
            cur = Path(dirpath)
            depth = len(cur.parts) - root_depth
            if depth >= 12:
                dirnames[:] = []
                continue

            matched_here: List[str] = []
            keep_dirs: List[str] = []
            for d in dirnames:
                if d == ".git":
                    continue
                if d in SAFE_DIR_NAMES or d.startswith("moasis-cargo-target"):
                    matched_here.append(d)
                else:
                    keep_dirs.append(d)
            dirnames[:] = keep_dirs

            for d in matched_here:
                target = cur / d
                key = str(target)
                if key in seen_paths:
                    continue
                seen_paths.add(key)

                proj = _project_root_for_cache(target, scan_roots)
                if _is_recently_active(target, active_hours, now=now) or (
                    proj is not None and proj != root and _is_recently_active(proj, active_hours, now=now)
                ):
                    preserved.append({"path": key, "reason": f"최근 {int(active_hours)}시간 내 활성 프로젝트"})
                    continue
                if _has_release_deliverable(target):
                    preserved.append({"path": key, "reason": "릴리스 산출물(.app/.xcarchive/.pkg/.dmg) 포함"})
                    continue

                kb = _dir_size_kb(target)
                if kb < min_kb:
                    continue
                candidates.append({
                    "path": key,
                    "kind": "project_build_cache",
                    "name": d,
                    "sizeKB": kb,
                    "sizeMB": round(kb / 1024.0, 2),
                    "sizeBytes": kb * 1024,
                })

    # 2. Global developer & AI agent caches
    for rel, label in GLOBAL_SAFE_CACHES:
        target = home_dir / rel
        if not target.exists():
            continue
        key = str(target.resolve())
        if key in seen_paths:
            continue
        seen_paths.add(key)
        kb = _dir_size_kb(target)
        if kb < min_kb:
            continue
        candidates.append({
            "path": key,
            "kind": "global_cache",
            "name": label,
            "sizeKB": kb,
            "sizeMB": round(kb / 1024.0, 2),
            "sizeBytes": kb * 1024,
        })

    candidates.sort(key=lambda x: x["sizeKB"], reverse=True)
    total_kb = sum(c["sizeKB"] for c in candidates)
    return {
        "ok": True,
        "rootsScanned": [str(r) for r in scan_roots],
        "activeHoursGuard": active_hours,
        "candidateCount": len(candidates),
        "totalReclaimableMB": round(total_kb / 1024.0, 2),
        "totalReclaimableGB": round(total_kb / (1024.0 * 1024.0), 2),
        "items": candidates[:limit],
        "preservedCount": len(preserved),
        "preserved": preserved[:30],
    }


def clean_build_caches(
    paths: Optional[Sequence[str]] = None,
    *,
    target_gb: float = 0.0,
    active_hours: float = 6.0,
    max_items: int = 50,
    clean_simulators: bool = True,
    home: Optional[Path] = None,
    roots: Optional[Sequence[Path]] = None,
) -> Dict[str, Any]:
    home_dir = (home or Path.home()).resolve()
    before_free_gb = round(shutil.disk_usage("/").free / (1024 ** 3), 2)

    if paths:
        target_entries = [{"path": str(p), "sizeKB": _dir_size_kb(Path(p))} for p in paths]
    else:
        scan_res = scan_build_caches(roots=roots, active_hours=active_hours, limit=max_items, home=home_dir)
        target_entries = scan_res["items"]

    cleaned: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    freed_kb = 0

    for entry in target_entries[:max_items]:
        raw_path = str(entry.get("path") or "")
        if not raw_path:
            continue
        raw_target = Path(raw_path).expanduser()
        if raw_target.is_symlink():
            skipped.append({"path": str(raw_target), "reason": "symlink_rejected"})
            continue
        target = raw_target.resolve()

        if home_dir not in target.parents:
            skipped.append({"path": str(target), "reason": "outside_home"})
            continue
        if not _is_allowed_basename(target.name):
            skipped.append({"path": str(target), "reason": "not_in_allowlist"})
            continue
        if _has_release_deliverable(target):
            skipped.append({"path": str(target), "reason": "release_deliverable_preserved"})
            continue
        if not target.exists():
            skipped.append({"path": str(target), "reason": "missing"})
            continue
        if _has_open_files(target):
            skipped.append({"path": str(target), "reason": "open_files"})
            continue

        kb = int(entry.get("sizeKB") or _dir_size_kb(target))
        target_str = str(target)
        try:
            if any(target_str.endswith(suffix) for suffix in PRESERVE_PARENT_SUFFIXES):
                for child in list(target.iterdir()):
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child, ignore_errors=False)
                    else:
                        child.unlink(missing_ok=True)
            else:
                shutil.rmtree(target)
            freed_kb += kb
            cleaned.append({"path": target_str, "freedMB": round(kb / 1024.0, 2)})
        except Exception as exc:
            skipped.append({"path": target_str, "reason": f"error:{exc}"})

        if target_gb > 0:
            cur_free_gb = shutil.disk_usage("/").free / (1024 ** 3)
            if cur_free_gb >= target_gb:
                break

    simulators_cleaned = False
    if clean_simulators:
        try:
            res = subprocess.run(
                ["xcrun", "simctl", "delete", "unavailable"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            simulators_cleaned = res.returncode == 0
        except Exception:
            simulators_cleaned = False

    after_free_gb = round(shutil.disk_usage("/").free / (1024 ** 3), 2)
    return {
        "ok": True,
        "freeBeforeGB": before_free_gb,
        "freeAfterGB": after_free_gb,
        "cleanedCount": len(cleaned),
        "skippedCount": len(skipped),
        "estimatedFreedMB": round(freed_kb / 1024.0, 2),
        "estimatedFreedGB": round(freed_kb / (1024.0 * 1024.0), 2),
        "simulatorsCleaned": simulators_cleaned,
        "cleaned": cleaned,
        "skipped": skipped,
    }

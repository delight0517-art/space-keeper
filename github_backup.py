"""Read-only GitHub backup readiness planner. Never creates or pushes remotes."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

MAX_BLOB_BYTES = 100 * 1024 * 1024
WARN_BLOB_BYTES = 50 * 1024 * 1024
MAX_PUSH_BYTES = 2 * 1024 * 1024 * 1024
RECOMMENDED_REPO_BYTES = 5 * 1024 * 1024 * 1024
IDEAL_REPO_BYTES = 1024 * 1024 * 1024
LFS_INCLUDED_BYTES = 10 * 1024 * 1024 * 1024
SENSITIVE_PATH = re.compile(
    r"(?i)(^|[/_.-])(\.ssh|\.gnupg|keychain|credentials?|secrets?|oauth|tokens?|"
    r"signing|private[-_]?keys?|medical|health|financial|tax|passport|photos?|messages?|\.env)([/_.-]|$)"
)
SECRET_TEXT = re.compile(
    r"(?i)(-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|"
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})|"
    r"\bAKIA[0-9A-Z]{16}\b|\b(client_secret|password|api[_-]?key)\s*[:=]\s*['\"]?[^\s'\"]{12,})"
)
SKIP_DIRS = {".git", ".hg", ".svn"}


def _git(root: Path, *args: str, input: str | None = None) -> str:
    result = subprocess.run(
        ["/usr/bin/git", "-C", str(root), *args], input=input, text=True,
        capture_output=True, timeout=120,
    )
    if result.returncode:
        raise ValueError(result.stderr.strip()[:500] or "git inspection failed")
    return result.stdout


def discover_repositories(root: str | Path) -> list[str]:
    """Find independent working trees without descending into a found repository."""
    base = Path(root).expanduser().resolve(strict=True)
    if not base.is_dir():
        raise ValueError("backup root must be a directory")
    found: list[str] = []
    for current, dirs, _files in os.walk(base, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not (Path(current) / d).is_symlink())
        path = Path(current)
        if (path / ".git").exists():
            found.append(str(path))
            dirs[:] = []
    return found


def _current_tree(root: Path) -> list[dict]:
    raw = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    rows = []
    for name in raw.split("\0"):
        if not name:
            continue
        path = root / name
        try:
            if path.is_symlink() or not path.is_file():
                rows.append({"path": name, "state": "unsupported_file_type"})
                continue
            rows.append({"path": name, "bytes": path.stat().st_size, "sha256": _sha(path)})
        except OSError:
            rows.append({"path": name, "state": "unreadable"})
    return rows


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def inspect_repository(path: str | Path) -> dict:
    root = Path(path).expanduser().resolve(strict=True)
    if _git(root, "rev-parse", "--show-toplevel").strip() != str(root):
        raise ValueError("path must be the exact Git worktree root")
    head = _git(root, "rev-parse", "HEAD").strip()
    branch = subprocess.run(["/usr/bin/git", "-C", str(root), "symbolic-ref", "--short", "-q", "HEAD"],
                            capture_output=True, text=True, timeout=20).stdout.strip() or "DETACHED"
    files = _current_tree(root)
    history = _git(root, "rev-list", "--objects", "--all").splitlines()
    object_ids = sorted({line.split(" ", 1)[0] for line in history if line})
    object_sizes = _git(root, "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)",
                        input="".join(f"{oid}\n" for oid in object_ids)).splitlines()
    # Parse only blob rows; commit/tree objects are not part of the large-file cap.
    blobs = []
    for row in object_sizes:
        fields = row.split()
        if len(fields) == 3 and fields[1] == "blob":
            blobs.append(int(fields[2]))
    status = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    changed = [line[3:] for line in status.split("\0") if len(line) >= 4]
    ignored_result = subprocess.run(["/usr/bin/git", "-C", str(root), "ls-files", "--others", "--ignored", "--exclude-standard", "-z"],
                                    capture_output=True, text=True, timeout=120)
    if ignored_result.returncode:
        raise ValueError("ignored-file inventory failed")
    ignored_paths = [name for name in ignored_result.stdout.split("\0") if name]
    large_blobs = sum(1 for size in blobs if size > MAX_BLOB_BYTES)
    warning_blobs = sum(1 for size in blobs if WARN_BLOB_BYTES < size <= MAX_BLOB_BYTES)
    historical_bytes = sum(blobs)
    current_bytes = sum(int(row.get("bytes", 0)) for row in files)
    lfs_attrs = subprocess.run(["/usr/bin/git", "-C", str(root), "lfs", "ls-files", "--size"],
                               capture_output=True, text=True, timeout=30)
    lfs_detected = lfs_attrs.returncode == 0 and bool(lfs_attrs.stdout.strip())
    lfs_bytes = None
    if lfs_detected:
        sizes = re.findall(r"\((\d+)\s+bytes\)", lfs_attrs.stdout)
        lfs_bytes = sum(map(int, sizes)) if sizes else None
    sensitive_paths = [row["path"] for row in files if SENSITIVE_PATH.search(row["path"])]
    secret_hits: list[str] = []
    unscanned = []
    for row in files:
        if "bytes" not in row or SENSITIVE_PATH.search(row["path"]):
            continue
        if row["bytes"] > MAX_BLOB_BYTES:
            unscanned.append(row["path"])
            continue
        try:
            data = (root / row["path"]).read_bytes()
            if b"\0" not in data[:8192]:
                text = data.decode("utf-8", errors="ignore")
                if SECRET_TEXT.search(text):
                    secret_hits.append(row["path"])
        except OSError:
            unscanned.append(row["path"])
    blockers = []
    if sensitive_paths:
        blockers.append("sensitive_path_review_required")
    if secret_hits:
        blockers.append("secret_pattern_detected")
    if unscanned:
        blockers.append("working_tree_secret_scan_incomplete")
    if ignored_paths:
        blockers.append("ignored_files_excluded_pending_review")
    if large_blobs:
        blockers.append("historical_blob_exceeds_100_mib")
    if historical_bytes > MAX_PUSH_BYTES:
        blockers.append("history_exceeds_single_push_2_gib")
    if historical_bytes > RECOMMENDED_REPO_BYTES:
        blockers.append("history_exceeds_recommended_5_gib_repo_size")
    if lfs_detected and (lfs_bytes is None or lfs_bytes > LFS_INCLUDED_BYTES):
        blockers.append("lfs_usage_unverified_or_exceeds_included_10_gib")
    # Full history content scanning and GitHub visibility/readback are not performed here.
    blockers.extend(["historical_secret_scan_not_implemented", "private_visibility_not_verified"])
    return {
        "repository": str(root), "head": head, "branch": branch,
        "workingTreeChangedPaths": changed, "workingTreeFiles": len(files),
        "workingTreeBytes": current_bytes, "workingTreeManifest": files,
        "ignoredPathsExcluded": ignored_paths,
        "reachableBlobCount": len(blobs), "reachableBlobBytes": historical_bytes,
        "historicalLargeBlobCount": large_blobs, "historicalWarningBlobCount": warning_blobs,
        "sensitivePaths": sensitive_paths, "secretPatternPaths": secret_hits,
        "unscannedPaths": unscanned, "lfsDetected": lfs_detected,
        "lfsBytes": lfs_bytes, "blockers": sorted(set(blockers)),
        "uploadEligible": False,
        "note": "Read-only local plan. No repository creation, push, Git LFS upload, or local deletion is performed.",
    }


def plan(root: str | Path) -> dict:
    repositories = [inspect_repository(path) for path in discover_repositories(root)]
    return {
        "schemaVersion": 1, "root": str(Path(root).expanduser().resolve()),
        "repositoryCount": len(repositories),
        "repositories": repositories,
        "totalWorkingTreeBytes": sum(item["workingTreeBytes"] for item in repositories),
        "totalLfsBytes": sum(item["lfsBytes"] for item in repositories if item["lfsBytes"] is not None),
        "lfsUsageUnmeasured": any(item["lfsDetected"] and item["lfsBytes"] is None for item in repositories),
        "uploadEligible": False,
        "policy": {
            "visibility": "private_only", "ordinaryFileLimitBytes": MAX_BLOB_BYTES,
            "singlePushLimitBytes": MAX_PUSH_BYTES, "recommendedRepositoryBytes": RECOMMENDED_REPO_BYTES,
            "idealRepositoryBytes": IDEAL_REPO_BYTES, "warningBlobBytes": WARN_BLOB_BYTES,
            "includedLfsBytes": LFS_INCLUDED_BYTES,
        },
        "nextGate": "Complete historical secret scan, verify a private GitHub repository and permissions, then require explicit per-repository push approval.",
    }


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", help="Directory to inventory; read-only")
    parser.add_argument("--json", action="store_true", help="Emit the complete JSON plan")
    args = parser.parse_args(argv)
    result = plan(args.root)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"repos={result['repositoryCount']} workingTreeBytes={result['totalWorkingTreeBytes']} uploads=0")
        for repo in result["repositories"]:
            print(f"{repo['repository']} head={repo['head'][:12]} bytes={repo['reachableBlobBytes']} blockers={','.join(repo['blockers'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

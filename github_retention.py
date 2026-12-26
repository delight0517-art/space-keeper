"""Space Keeper module: GitHub Release & Actions Artifact retention manager.

Dry-run by default. Never deletes releases or artifacts unless ``apply=True``
(or ``--apply`` on the CLI) is explicitly requested. Works with the official
``gh`` CLI so Space Keeper never handles or stores raw GitHub tokens.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
import json
import os
import shutil
import subprocess
import sys
from typing import Any

DEFAULT_KEEP_RELEASES = 2
DEFAULT_KEEP_ARTIFACT_DAYS = 14
DEFAULT_TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class RetentionPolicy:
    keep_latest_releases: int = DEFAULT_KEEP_RELEASES
    keep_artifact_days: int = DEFAULT_KEEP_ARTIFACT_DAYS
    skip_archived: bool = True
    skip_drafts: bool = True


def _resolve_gh(gh_path: str | None = None) -> str:
    if gh_path:
        return gh_path
    found = shutil.which("gh")
    if found:
        return found
    raise RuntimeError("gh CLI not found on PATH; install GitHub CLI or pass --gh-path")


def _run_gh_json(
    args: list[str],
    *,
    gh_path: str,
    account: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> Any:
    env = os.environ.copy()
    if account:
        env["AGY_ACCOUNT"] = account
    proc = subprocess.run(
        [gh_path, *args],
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip()[:400] or proc.stdout.strip()[:400] or "gh command failed"
        raise RuntimeError(f"gh {' '.join(args)} failed: {detail}")
    raw = proc.stdout.strip()
    return json.loads(raw) if raw else None


def _run_gh_delete(
    endpoint: str,
    *,
    gh_path: str,
    account: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> None:
    env = os.environ.copy()
    if account:
        env["AGY_ACCOUNT"] = account
    proc = subprocess.run(
        [gh_path, "api", "-X", "DELETE", endpoint],
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip()[:400] or "gh DELETE failed"
        raise RuntimeError(f"DELETE {endpoint} failed: {detail}")


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    normalized = ts.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def list_repositories(
    owner: str,
    *,
    gh_path: str,
    account: str | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    repos = _run_gh_json(
        [
            "repo",
            "list",
            owner,
            "--limit",
            str(limit),
            "--json",
            "name,diskUsage,isArchived,isFork,isPrivate,pushedAt",
        ],
        gh_path=gh_path,
        account=account,
    )
    return list(repos or [])


def plan_repo_retention(
    owner: str,
    repo: str,
    policy: RetentionPolicy,
    *,
    gh_path: str,
    account: str | None = None,
    now: datetime | None = None,
    check_releases: bool = True,
    check_artifacts: bool = True,
) -> dict[str, Any]:
    """Compute a deterministic, side-effect-free retention plan for one repo."""
    current = now or datetime.now(timezone.utc)
    artifact_cutoff = current - timedelta(days=policy.keep_artifact_days)

    releases_to_delete: list[dict[str, Any]] = []
    artifacts_to_delete: list[dict[str, Any]] = []

    if check_releases:
        rels = _run_gh_json(
            ["api", f"repos/{owner}/{repo}/releases?per_page=100"],
            gh_path=gh_path,
            account=account,
        ) or []
        candidates = [
            r for r in rels if not (policy.skip_drafts and r.get("draft"))
        ]
        candidates.sort(
            key=lambda r: _parse_iso(r.get("published_at") or r.get("created_at"))
            or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        for rel in candidates[max(0, policy.keep_latest_releases) :]:
            size_bytes = sum(int(a.get("size", 0)) for a in rel.get("assets", []))
            releases_to_delete.append(
                {
                    "id": rel["id"],
                    "tag": rel.get("tag_name", ""),
                    "published_at": rel.get("published_at") or rel.get("created_at"),
                    "bytes": size_bytes,
                }
            )

    if check_artifacts:
        payload = _run_gh_json(
            ["api", f"repos/{owner}/{repo}/actions/artifacts?per_page=100"],
            gh_path=gh_path,
            account=account,
        ) or {}
        for art in payload.get("artifacts", []):
            if art.get("expired"):
                continue
            created = _parse_iso(art.get("created_at"))
            if created is None or created >= artifact_cutoff:
                continue
            artifacts_to_delete.append(
                {
                    "id": art["id"],
                    "name": art.get("name", ""),
                    "created_at": art.get("created_at"),
                    "bytes": int(art.get("size_in_bytes", 0)),
                }
            )

    release_bytes = sum(item["bytes"] for item in releases_to_delete)
    artifact_bytes = sum(item["bytes"] for item in artifacts_to_delete)
    return {
        "owner": owner,
        "repo": repo,
        "releases_to_delete": releases_to_delete,
        "artifacts_to_delete": artifacts_to_delete,
        "reclaimable_release_bytes": release_bytes,
        "reclaimable_artifact_bytes": artifact_bytes,
        "reclaimable_total_bytes": release_bytes + artifact_bytes,
    }


def execute_retention(
    owner: str,
    repos: list[str] | None = None,
    *,
    policy: RetentionPolicy | None = None,
    account: str | None = None,
    gh_path: str | None = None,
    check_releases: bool = True,
    check_artifacts: bool = True,
    apply: bool = False,
) -> dict[str, Any]:
    """Scan repositories and optionally delete expired releases and artifacts."""
    active_policy = policy or RetentionPolicy()
    resolved_gh = _resolve_gh(gh_path)
    acct = account or owner

    if repos:
        target_names = list(repos)
    else:
        meta = list_repositories(owner, gh_path=resolved_gh, account=acct)
        target_names = [
            r["name"]
            for r in sorted(meta, key=lambda x: x.get("diskUsage", 0), reverse=True)
            if not (active_policy.skip_archived and r.get("isArchived"))
        ]

    plans: list[dict[str, Any]] = []
    deleted_releases = 0
    deleted_artifacts = 0
    errors: list[str] = []

    for name in target_names:
        try:
            plan = plan_repo_retention(
                owner,
                name,
                active_policy,
                gh_path=resolved_gh,
                account=acct,
                check_releases=check_releases,
                check_artifacts=check_artifacts,
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{owner}/{name}: {exc}")
            continue

        if plan["reclaimable_total_bytes"] == 0 and not plan["releases_to_delete"] and not plan["artifacts_to_delete"]:
            continue

        if apply:
            for rel in plan["releases_to_delete"]:
                _run_gh_delete(
                    f"repos/{owner}/{name}/releases/{rel['id']}",
                    gh_path=resolved_gh,
                    account=acct,
                )
                deleted_releases += 1
            for art in plan["artifacts_to_delete"]:
                _run_gh_delete(
                    f"repos/{owner}/{name}/actions/artifacts/{art['id']}",
                    gh_path=resolved_gh,
                    account=acct,
                )
                deleted_artifacts += 1

        plans.append(plan)

    total_bytes = sum(p["reclaimable_total_bytes"] for p in plans)
    return {
        "schema_version": 1,
        "module": "github-retention",
        "owner": owner,
        "mode": "apply" if apply else "dry-run",
        "policy": asdict(active_policy),
        "scanned_repos": len(target_names),
        "affected_repos": len(plans),
        "deleted_releases": deleted_releases,
        "deleted_artifacts": deleted_artifacts,
        "reclaimable_bytes": total_bytes,
        "reclaimable_mb": round(total_bytes / (1024 * 1024), 2),
        "plans": plans,
        "errors": errors,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Space Keeper GitHub Release & Artifact retention manager (dry-run by default)"
    )
    parser.add_argument("--owner", required=True, help="GitHub account/org name")
    parser.add_argument("--account", default=None, help="AGY_ACCOUNT override (defaults to --owner)")
    parser.add_argument("--repo", action="append", default=[], help="Target repo name (repeatable)")
    parser.add_argument("--keep-releases", type=int, default=DEFAULT_KEEP_RELEASES)
    parser.add_argument("--keep-artifact-days", type=int, default=DEFAULT_KEEP_ARTIFACT_DAYS)
    parser.add_argument("--no-releases", action="store_true")
    parser.add_argument("--no-artifacts", action="store_true")
    parser.add_argument("--gh-path", default=None)
    parser.add_argument("--apply", action="store_true", help="Actually delete expired items")
    parser.add_argument("--json", action="store_true", help="Emit JSON report")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    policy = RetentionPolicy(
        keep_latest_releases=args.keep_releases,
        keep_artifact_days=args.keep_artifact_days,
    )
    report = execute_retention(
        args.owner,
        repos=args.repo or None,
        policy=policy,
        account=args.account,
        gh_path=args.gh_path,
        check_releases=not args.no_releases,
        check_artifacts=not args.no_artifacts,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"[github-retention] owner={report['owner']} mode={report['mode']} "
            f"affected={report['affected_repos']}/{report['scanned_repos']} "
            f"reclaimable={report['reclaimable_mb']} MB"
        )
        for p in report["plans"]:
            mb = round(p["reclaimable_total_bytes"] / (1024 * 1024), 2)
            print(
                f"  - {p['repo']}: releases={len(p['releases_to_delete'])}, "
                f"artifacts={len(p['artifacts_to_delete'])}, {mb} MB"
            )
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())

"""Copy GitHub repositories from one account to another without touching the originals.

Preview by default. Needs `gh` logged in to BOTH accounts (`gh auth login` twice).
Never transfers, deletes, force-pushes or changes visibility. Secret values are never read
or printed: only secret *names* go into the checklist.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

SECRET_FILE = re.compile(r"(?i)(^|/)(\.env(\.(local|production|prod))?|id_rsa|id_ed25519|[^/]+\.(pem|p8|p12|pfx|jks|keystore))$")
SECRET_PATTERN = (r"-----BEGIN [A-Z ]*PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{50}"
                  r"|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|sk-[A-Za-z0-9_-]{32}")
NAME = re.compile(r"^[A-Za-z0-9._-]+$")


def _run(args, *, token=None, cwd=None, check=True, timeout=1800):
    env = dict(os.environ)
    if token:
        env["GH_TOKEN"] = token
    result = subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise ValueError((result.stderr or result.stdout).strip()[-400:] or "command failed")
    return result


def _token(account):
    result = _run(["gh", "auth", "token", "--user", account], check=False)
    if result.returncode or not result.stdout.strip():
        raise ValueError(f"gh 에 {account} 로그인이 없습니다. `gh auth login` 으로 먼저 로그인하세요.")
    return result.stdout.strip()


def _api(token, path, *extra, check=False):
    result = _run(["gh", "api", path, *extra], token=token, check=check)
    if result.returncode:
        if "HTTP 404" in result.stderr:
            return None
        raise ValueError(result.stderr.strip()[-400:])
    return json.loads(result.stdout) if result.stdout.strip() else {}


def _source_repos(token, owner):
    result = _run(["gh", "api", "--paginate", "user/repos?affiliation=owner&per_page=100",
                   "--jq", ".[] | @json"], token=token)
    rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    return [row for row in rows if row["owner"]["login"].lower() == owner.lower()]


def target_state(found, to_owner, name):
    """new | exists | redirected (a repo once lived here and now points somewhere else)."""
    if found is None:
        return "new"
    return "exists" if found.get("full_name", "").lower() == f"{to_owner}/{name}".lower() else "redirected"


def _git(token, *args, cwd=None, check=True):
    helper = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
    return _run(["git", *helper, *args], token=token, cwd=cwd, check=check)


def scan_secrets(mirror):
    """File names that look like secrets in the default branch. Contents are never returned."""
    names = _run(["git", "ls-tree", "-r", "--name-only", "HEAD"], cwd=mirror, check=False).stdout.splitlines()
    flagged = {n for n in names if SECRET_FILE.search(n)}
    hits = _run(["git", "grep", "-I", "-l", "-E", "-e", SECRET_PATTERN, "HEAD"], cwd=mirror, check=False)
    flagged.update(line.split(":", 1)[1] for line in hits.stdout.splitlines() if ":" in line)
    return sorted(flagged), names


def cloudflare_bindings(mirror, names):
    found = {"d1": [], "kv": [], "r2": []}
    for name in names:
        if Path(name).name not in ("wrangler.toml", "wrangler.json", "wrangler.jsonc"):
            continue
        text = _run(["git", "show", f"HEAD:{name}"], cwd=mirror, check=False).stdout
        for key, pattern in (("d1", r"database_name\"?\s*[=:]\s*\"([^\"]+)\""),
                             ("r2", r"bucket_name\"?\s*[=:]\s*\"([^\"]+)\"")):
            found[key] += [m for m in re.findall(pattern, text) if NAME.fullmatch(m)]
        if "kv_namespaces" in text:
            found["kv"].append(name)
    return {k: sorted(set(v)) for k, v in found.items()}


def _checklist(token, full_name, mirror, names):
    """What a git copy does NOT carry. Secret and variable names only."""
    items = []
    for label, path, key in (("Actions 비밀값", "actions/secrets", "secrets"),
                             ("Actions 변수", "actions/variables", "variables")):
        try:
            data = _api(token, f"repos/{full_name}/{path}") or {}
        except ValueError:
            continue
        if data.get(key):
            items.append(f"{label} 다시 입력: " + ", ".join(row["name"] for row in data[key]))
    try:
        if _api(token, f"repos/{full_name}/pages"):
            items.append("GitHub Pages: 원본 주소를 그대로 두세요 (복사본은 다른 주소)")
        if _api(token, f"repos/{full_name}/releases/latest"):
            items.append("Releases/설치 파일은 복사 안 됨: 자동 업데이트 주소 확인")
    except ValueError:
        pass
    bindings = cloudflare_bindings(mirror, names)
    items += [f"D1 백업: npx wrangler d1 export {db} --remote --output {db}.sql" for db in bindings["d1"]]
    items += [f"R2 데이터 확인: {bucket}" for bucket in bindings["r2"]]
    items += [f"KV 데이터 확인: {conf}" for conf in bindings["kv"]]
    if any(bindings.values()) or any(n.startswith(".github/workflows/") for n in names):
        items.append("배포 연결(Cloudflare 등)은 원본에 그대로 있음: 옮기려면 따로 연결")
    return items


def _copy(row, src_token, dst_token, to_owner, state, *, allow_flagged, enable_actions, workdir):
    name, full_name = row["name"], row["full_name"]
    mirror = Path(workdir) / f"{name}.git"
    _git(src_token, "clone", "--quiet", "--mirror", f"https://github.com/{full_name}.git", str(mirror))
    try:
        if _run(["git", "rev-parse", "--verify", "-q", "HEAD"], cwd=mirror, check=False).returncode:
            return {"result": "skipped", "why": "빈 저장소"}
        flagged, names = scan_secrets(mirror)
        report = {"checklist": _checklist(src_token, full_name, mirror, names)}
        if flagged:
            report["flaggedFiles"] = flagged[:20]
            if not allow_flagged:
                return {**report, "result": "skipped", "why": "비밀값처럼 보이는 파일 (확인 후 --allow-flagged)"}
        target = f"{to_owner}/{name}"
        if state == "new":
            _run(["gh", "api", "-X", "POST", "user/repos", "-f", f"name={name}",
                  "-F", f"private={'true' if row['private'] else 'false'}"], token=dst_token)
            if not enable_actions:  # a copy must not run scheduled jobs or deploy a second time
                _run(["gh", "api", "-X", "PUT", f"repos/{target}/actions/permissions",
                      "-F", "enabled=false"], token=dst_token)
        url = f"https://github.com/{target}.git"
        if "filter=lfs" in _run(["git", "show", "HEAD:.gitattributes"], cwd=mirror, check=False).stdout:
            _git(src_token, "lfs", "fetch", "--all", cwd=mirror)
            _git(dst_token, "lfs", "push", "--all", url, cwd=mirror)
        push = _git(dst_token, "push", "--quiet", url, "refs/heads/*:refs/heads/*",
                    "refs/tags/*:refs/tags/*", cwd=mirror, check=False)
        if push.returncode:
            return {**report, "result": "partial", "why": "일부 가지가 달라 덮어쓰지 않음: " + push.stderr.strip()[-300:]}
        if state == "new":
            _run(["gh", "api", "-X", "PATCH", f"repos/{target}", "-f",
                  f"default_branch={row['default_branch']}"], token=dst_token, check=False)
        return {**report, "result": "copied" if state == "new" else "updated"}
    finally:
        shutil.rmtree(mirror, ignore_errors=True)


def migrate(from_owner, to_owner, *, apply=False, only=None, include_redirected=False,
            allow_flagged=False, enable_actions=False):
    if not (NAME.fullmatch(from_owner) and NAME.fullmatch(to_owner)) or from_owner.lower() == to_owner.lower():
        raise ValueError("보내는 계정과 받는 계정을 서로 다르게 지정하세요.")
    src_token, dst_token = _token(from_owner), _token(to_owner)
    repos = _source_repos(src_token, from_owner)
    if only:
        wanted = {n.lower() for n in only}
        repos = [r for r in repos if r["name"].lower() in wanted]
    results = []
    with tempfile.TemporaryDirectory(prefix="repo-migrate-") as workdir:
        for row in repos:
            entry = {"repo": row["name"], "private": row["private"], "sizeKB": row.get("size", 0)}
            try:
                state = target_state(_api(dst_token, f"repos/{to_owner}/{row['name']}"), to_owner, row["name"])
                entry["target"] = state
                if row.get("fork"):
                    entry.update(result="skipped", why="fork: 받는 계정에서 원본을 직접 fork")
                elif state == "redirected" and not include_redirected:
                    entry.update(result="skipped", why="예전 이전 주소: 새로 만들면 옛 링크가 끊김 (--include-redirected)")
                elif not apply:
                    entry["result"] = "preview"
                else:
                    entry.update(_copy(row, src_token, dst_token, to_owner, state, allow_flagged=allow_flagged,
                                       enable_actions=enable_actions, workdir=workdir))
            except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                entry.update(result="failed", why=str(exc)[-300:])
            results.append(entry)
    counts = {}
    for entry in results:
        counts[entry["result"]] = counts.get(entry["result"], 0) + 1
    return {"from": from_owner, "to": to_owner, "applied": apply, "counts": counts, "repos": results}

#!/usr/bin/env bash
# Copy all repositories from one GitHub account to another (originals stay).
# Works in GitHub Codespaces, macOS or Linux.  Usage: bash migrate.sh OLD NEW
set -euo pipefail
FROM=${1:?"usage: bash migrate.sh OLD NEW"}; TO=${2:?"usage: bash migrate.sh OLD NEW"}
unset GITHUB_TOKEN GH_TOKEN   # a Codespaces token would block `gh auth login`
cd "$(dirname "$0")"
for account in "$FROM" "$TO"; do
  gh auth token --user "$account" >/dev/null 2>&1 && continue
  echo; echo "== $account 로그인: 인증 화면에서 반드시 $account 계정인지 확인하세요"
  gh auth login -h github.com -p https -w -s repo,workflow
done
run() {
  python3 - "$FROM" "$TO" "$1" <<'PY'
import json, sys, repo_migrate
result = repo_migrate.migrate(sys.argv[1], sys.argv[2], apply=sys.argv[3] == "apply")
name = f"migrate-report-{sys.argv[3]}.json"
open(name, "w", encoding="utf-8").write(json.dumps(result, ensure_ascii=False, indent=2))
for row in result["repos"]:
    if row["result"] in ("skipped", "failed", "partial"):
        print(row["result"], row["repo"], row.get("why", ""))
print(result["counts"], "-> 자세한 내용:", name)
PY
}
run preview
read -r -p "위 목록대로 복사할까요? (y/N) " answer
[ "$answer" = y ] && run apply || echo "아무것도 복사하지 않았습니다."

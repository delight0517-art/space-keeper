#!/bin/bash
# install -> run -> update -> failed update rolls back -> uninstall, in a throwaway HOME.
# usage: test_install.sh EXPORTED_REPO [--no-app]
set -euo pipefail
repo_src="$(cd "$1" && pwd)"; shift
T="$(mktemp -d)"
export HOME="$T/home"; mkdir -p "$HOME"
unset SPACEKEEPER_HOME SPACEKEEPER_STATE_DIR SPACEKEEPER_GUARD_STATE APP_SIGNING_IDENTITY
export PATH=/usr/bin:/bin:/usr/sbin:/sbin   # what a new Mac has
git clone --quiet --bare "$repo_src" "$T/remote.git"
git clone --quiet "$T/remote.git" "$T/clone"
SRC="$HOME/Library/Application Support/SpaceKeeper/src"
APP="$HOME/Applications/Space Keeper.app"
g() { git -C "$T/clone" -c user.name=t -c user.email=t@example.invalid -c commit.gpgsign=false "$@"; }
step() { echo "== $*"; }

step install
bash "$T/clone/install.sh" --no-auto-update "$@"
step run
"$HOME/.local/bin/spacekeeper" --help >/dev/null
"$HOME/.local/bin/spacekeeper" status
"$HOME/bin/storage-guard" preflight --peak-gib 0.1
[[ "${1:-}" == --no-app ]] || codesign --verify --deep --strict "$APP"

step update
echo v2 > "$T/clone/VERSION"; g add VERSION; g commit --quiet -m v2; g tag v9.0.0; g push --quiet origin HEAD v9.0.0
bash "$SRC/update.sh"
[[ "$(cat "$SRC/VERSION")" == v2 ]]
bash "$SRC/update.sh" | grep -q 'up to date'

step "broken release rolls back"
printf 'exit 1\n' > "$T/clone/install.sh"; g commit --quiet -am broken; g tag v9.0.1; g push --quiet origin HEAD v9.0.1
if bash "$SRC/update.sh"; then echo "broken update reported success"; exit 1; fi
"$HOME/.local/bin/spacekeeper" --help >/dev/null
[[ "$(cat "$SRC/VERSION")" == v2 ]]

step uninstall
mkdir -p "$HOME/Library/Application Support/SpaceSteward"
bash "$SRC/uninstall.sh"
for gone in "$HOME/.local/bin/spacekeeper" "$HOME/bin/storage-guard" "$APP" "$SRC"; do
    [[ ! -e "$gone" && ! -L "$gone" ]] || { echo "left behind: $gone"; exit 1; }
done
[[ -d "$HOME/Library/Application Support/SpaceSteward" ]]
echo "PASS (scratch home: $T)"

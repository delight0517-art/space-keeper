#!/bin/bash
# Space Keeper installer. Usage: ./install.sh [--no-auto-update] [--no-app]
set -euo pipefail

APP_HOME="${SPACEKEEPER_HOME:-$HOME/Library/Application Support/SpaceKeeper}"
SRC="$APP_HOME/src"
BIN="$HOME/.local/bin/spacekeeper"
APP="$HOME/Applications/Space Keeper.app"
BUNDLE_ID="io.github.spacekeeper.spacesteward"
LABEL="io.github.spacekeeper.update"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
MARK="# installed-by-space-keeper"

die() { echo "space-keeper: $*" >&2; exit 1; }

bundle_id() { /usr/bin/plutil -extract CFBundleIdentifier raw "$1/Contents/Info.plist" 2>/dev/null || true; }

# Build/link everything from the checked-out source. Also run by update.sh.
apply() {
    mkdir -p "$(dirname "$BIN")"
    if [[ -e "$BIN" && ! -L "$BIN" ]]; then die "$BIN exists and is not ours; not overwriting"; fi
    ln -sfn "$SRC/spacekeeper" "$BIN"
    [[ -e "$SRC/dev-backup-paths.txt" ]] ||
        printf '# Home-relative paths copied by: spacekeeper format-backup <drive> --dev\nDocuments\n.ssh\n' > "$SRC/dev-backup-paths.txt"

    if [[ ! -e "$HOME/bin/storage-guard" ]]; then
        mkdir -p "$HOME/bin"
        printf '#!/bin/sh\n%s\nexec /usr/bin/python3 -B "%s/guard/storage_guard.py" "$@"\n' "$MARK" "$SRC" > "$HOME/bin/storage-guard"
        chmod 755 "$HOME/bin/storage-guard"
    fi

    if [[ -e "$APP_HOME/no-app" ]]; then return 0; fi
    if ! xcrun -f swiftc >/dev/null 2>&1; then
        echo "space-keeper: swiftc not found; installed the CLI only"; return 0
    fi
    if [[ -e "$APP" && "$(bundle_id "$APP")" != "$BUNDLE_ID" ]]; then
        die "$APP belongs to another app; move it or use --no-app"
    fi
    APP_PATH="$APP" APP_BUNDLE_ID="$BUNDLE_ID" bash "$SRC/build.sh"
}

write_agent() {
    mkdir -p "$(dirname "$PLIST")" "$APP_HOME"
    /usr/bin/python3 - "$PLIST" "$LABEL" "$SRC/update.sh" "$APP_HOME" "$HOME" <<'PY'
import plistlib, sys
plist, label, script, home, user_home = sys.argv[1:]
with open(plist, 'wb') as f:
    plistlib.dump({'Label': label, 'ProgramArguments': ['/bin/bash', script],
                   'EnvironmentVariables': {'HOME': user_home, 'SPACEKEEPER_HOME': home},
                   'StartInterval': 86400, 'RunAtLoad': True,
                   'StandardOutPath': home + '/update.log', 'StandardErrorPath': home + '/update.log'}, f)
PY
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST" || echo "space-keeper: could not load auto-update; it starts at next login"
}

main() {
    local auto=1 no_app=0 arg
    for arg in "$@"; do
        case "$arg" in
            --apply) apply; return ;;
            --no-auto-update) auto=0 ;;
            --no-app) no_app=1 ;;
            *) die "unknown option $arg" ;;
        esac
    done
    [[ "$(uname)" == Darwin ]] || die "macOS only"
    xcode-select -p >/dev/null 2>&1 || die "Command Line Tools required: xcode-select --install"

    local repo="${SPACEKEEPER_REPO:-}"
    if [[ -z "$repo" ]]; then
        repo="$(git -C "$(dirname "$0")" remote get-url origin 2>/dev/null)" || die "set SPACEKEEPER_REPO to the git URL"
    fi
    mkdir -p "$APP_HOME"
    if [[ ! -d "$SRC/.git" ]]; then git clone --quiet "$repo" "$SRC"; fi
    git -C "$SRC" fetch --quiet --tags origin
    local tag; tag="$(git -C "$SRC" tag --list 'v*' --sort=-v:refname | head -n 1)"
    [[ -n "$tag" ]] || die "no v* release tag in $repo"
    git -C "$SRC" -c advice.detachedHead=false checkout --quiet "$tag"
    if (( no_app )); then touch "$APP_HOME/no-app"; else rm -f "$APP_HOME/no-app"; fi
    apply
    if (( auto )); then write_agent; fi
    echo "Space Keeper $tag installed. CLI: $BIN"
}
main "$@"; exit

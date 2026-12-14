#!/bin/bash
# Remove Space Keeper. Settings, history and backup ledger are kept unless --purge.
set -euo pipefail

APP_HOME="${SPACEKEEPER_HOME:-$HOME/Library/Application Support/SpaceKeeper}"
APP="$HOME/Applications/Space Keeper.app"
BUNDLE_ID="io.github.spacekeeper.spacesteward"

main() {
    local purge=0
    case "${1:-}" in
        --purge) purge=1 ;;
        "") ;;
        *) echo "usage: uninstall.sh [--purge]" >&2; exit 2 ;;
    esac

    local plist
    for plist in "$HOME/Library/LaunchAgents/io.github.spacekeeper."*.plist; do
        [[ -e "$plist" ]] || continue
        launchctl bootout "gui/$(id -u)/$(basename "$plist" .plist)" 2>/dev/null || true
        rm -f "$plist"
    done

    local bin="$HOME/.local/bin/spacekeeper"
    if [[ -L "$bin" && "$(readlink "$bin")" == "$APP_HOME/src/spacekeeper" ]]; then rm -f "$bin"; fi
    if grep -qx '# installed-by-space-keeper' "$HOME/bin/storage-guard" 2>/dev/null; then rm -f "$HOME/bin/storage-guard"; fi
    if [[ "$(/usr/bin/plutil -extract CFBundleIdentifier raw "$APP/Contents/Info.plist" 2>/dev/null || true)" == "$BUNDLE_ID" ]]; then
        rm -rf "$APP"
    fi
    rm -rf "$APP_HOME"
    if (( purge )); then
        rm -rf "$HOME/Library/Application Support/SpaceSteward"
        rm -f "$HOME/Library/Preferences/$BUNDLE_ID.plist"
    fi
    echo "Space Keeper removed."
}
main "$@"; exit

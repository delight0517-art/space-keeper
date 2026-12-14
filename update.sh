#!/bin/bash
# Move the installation to the newest v* release tag; roll back if it does not build.
set -euo pipefail

APP_HOME="${SPACEKEEPER_HOME:-$HOME/Library/Application Support/SpaceKeeper}"
SRC="$APP_HOME/src"

checkout() { git -C "$SRC" -c advice.detachedHead=false checkout --quiet "$1"; }

main() {
    [[ -d "$SRC/.git" ]] || { echo "space-keeper: not installed" >&2; exit 1; }
    git -C "$SRC" fetch --quiet --tags --force origin
    local tag old
    tag="$(git -C "$SRC" tag --list 'v*' --sort=-v:refname | head -n 1)"
    old="$(git -C "$SRC" rev-parse HEAD)"
    if [[ "$(git -C "$SRC" rev-parse "$tag^{commit}")" == "$old" ]]; then
        echo "space-keeper: up to date ($tag)"; return 0
    fi
    checkout "$tag"
    if ! bash "$SRC/install.sh" --apply; then
        checkout "$old"
        bash "$SRC/install.sh" --apply || true
        echo "space-keeper: update to $tag failed; restored $old" >&2
        return 1
    fi
    echo "space-keeper: updated to $tag"
}
main "$@"; exit

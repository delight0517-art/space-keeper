# Space Keeper

A small macOS storage assistant: a SwiftUI app plus the `spacekeeper` CLI. An AI may
suggest what to clean; a deterministic guard decides what can actually be removed, and
every deletion needs your confirmation.

The interface and messages are mostly Korean.

## Requirements

- macOS 14 or later
- Command Line Tools (`xcode-select --install`), which provide git, python3 and swiftc

## Install

```bash
git clone https://github.com/delight0517-art/space-keeper.git
```

```bash
./space-keeper/install.sh
```

Options: `--no-app` (CLI only), `--no-auto-update`.

| What | Where |
| --- | --- |
| Source | `~/Library/Application Support/SpaceKeeper/src` |
| CLI | `~/.local/bin/spacekeeper` (add `~/.local/bin` to `PATH`) |
| App, built on your Mac | `~/Applications/Space Keeper.app` |
| Disk guard shim, only if absent | `~/bin/storage-guard` |
| Auto-update job | `~/Library/LaunchAgents/io.github.spacekeeper.update.plist` |

## Run

```bash
~/.local/bin/spacekeeper status
```

```bash
open ~/Applications/"Space Keeper.app"
```

## Update

Once a day (and at login) the installed copy moves to the newest `v*` tag of the
repository it was cloned from, and rolls back if that release does not build.
**Auto-update runs whatever that repository tags**; install with `--no-auto-update` if
you prefer to review releases yourself. To update by hand:

```bash
bash ~/Library/"Application Support"/SpaceKeeper/src/update.sh
```

The app is ad-hoc signed, so macOS may ask for permissions such as Full Disk Access
again after an update. Set `APP_SIGNING_IDENTITY` to your own certificate to avoid that.

## Uninstall

```bash
bash ~/Library/"Application Support"/SpaceKeeper/src/uninstall.sh
```

Your settings, history and backup ledger in `~/Library/Application Support/SpaceSteward`
are kept; add `--purge` to delete them too. Keychain items are not removed.

## Move repositories to another GitHub account

```bash
gh auth login   # once for each account
spacekeeper repo-migrate OLD NEW            # preview
spacekeeper repo-migrate OLD NEW --apply    # copy; originals stay as they are
```

Copies branches and tags with the same visibility, and turns Actions off in new copies.
It never force-pushes. Forks, files that look like secrets, and names that still redirect
from an earlier transfer are skipped unless you say otherwise. The output lists what a git
copy does not carry: secrets, Pages, releases, and Cloudflare D1/R2/KV data.

## Optional integrations

Google Drive backup needs `rclone`. AI assessment needs your own ChatGPT sign-in.
Some panels read the local workflow files of coding agents and stay empty without them.

## Test

`bash test_install.sh .` runs install, run, update, rollback and uninstall in a
throwaway `HOME`.

## License

MIT. See [LICENSE](LICENSE).

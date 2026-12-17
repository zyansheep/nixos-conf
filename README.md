# Nix Configuration

Zyan's NixOS and Home Manager configuration, adapted from truelector (thank you!).
The `isomorph` desktop uses Niri and Waybar.

Keep this checkout at `~/nixos-conf`: the desktop dotfiles are linked directly
from it, and the rebuild wrapper uses that location.

## Rebuild

Run from the checkout on a configured machine:

```sh
nrb   # stage changes, rebuild and switch the current host
nrbu  # update flake inputs, then run nrb
```

`nrb` stages all changes with `git add .`; it does not commit them. Without the
aliases, the switch command for `isomorph` is:

```sh
sudo nixos-rebuild switch --flake .#isomorph
```

Add new files to Git before rebuilding so the flake includes them.

Usually nothing needs a hand rebuild: a commit on `main` reaches both hosts by
itself. nixos-ci (on functor) builds it, nixos-deploy switches functor to it,
then isomorph once functor runs it, rolling back if a check fails
(`nixos-deploy status`). A host switched with `nrb` from uncommitted changes
runs a "local build": `rebuild` records the tree it built as a commit, and
nixos-deploy only replaces it once main holds those changes (or after
`nixos-deploy drop-local`). Z3 Code restarts onto a new version on its own,
once no agent is running (`z3-autoupdate status`).

Agents don't push to main or run `nrb`: they push `review/<topic>` branches, and
once nixos-ci built one, the review bot on functor asks you on your phone (or
the dither-chat page, with the laptop's fingerprint reader) whether to merge it.
A failed deploy and a local build that holds back main ask there too, and every
nixos-deploy alert arrives as a dither-chat notice
(`cells/nixos/profiles/services/dither-approvals.nix`). See [AGENTS.md](AGENTS.md).

## Where to look

| Location | Contents |
| --- | --- |
| [flake.nix](flake.nix) | Inputs and available host configurations |
| [cells/nixos/hosts](cells/nixos/hosts) | Host-specific settings and hardware |
| [cells/nixos/profiles](cells/nixos/profiles) | Reusable system and service configuration |
| [cells/home](cells/home) | Home Manager configuration |
| [dotfiles/.config](dotfiles/.config) | Desktop and application configuration |
| [cells/common](cells/common) | Local packages and patches |

For desktop controls and customization, see the [Waybar guide](dotfiles/.config/waybar/README.md).
For the launcher, Wi-Fi, VPNs, saved connections and Flatpak troubleshooting,
see [the isomorph guide](cells/nixos/hosts/isomorph/README.md).

## SQLite storage

The ZFS backup profile creates a sibling of the home dataset, mounted at
`/media/sqlite` with 16 KiB records. It inherits encryption and compression.
Each configured user has a private directory there. Nothing moves on deploy.
Leave general files in home. This is for frequently updated SQLite databases.

### Move an application

Use a dedicated directory whose application supports a symlink to the whole
directory. Keep the database, WAL and journal paths together. Do not use this
for a live service, T3 data, or a directory containing mounts, links or sockets.

1. Check `findmnt /media/sqlite` and `zfs-backup status`. Wait for the first
   matching home and SQLite snapshots and a successful backup. Make sure
   there is room for a second copy.
2. Stop the application and its automatic restarts. Check that all connections
   have closed cleanly. Never discard leftover SQLite sidecars by hand.
3. Run `sqlite-storage migrate "$HOME/.local/share/example-db"` as the user.
   The command checks for open files as a precaution. It copies the directory,
   checks database integrity and exchanges the original directory with a
   symlink. The unchanged original remains beside the link with the suffix
   `.pre-sqlite`. If the command fails, inspect both paths before restarting.
4. Restart the application and verify its data. Keep the original until a
   subsequent backup and test restore succeed. For immediate rollback before
   new writes, stop the application, unlink only the symlink and rename the
   original back. If the application made changes, preserve those first.

### Backup and restore

Sanoid snapshots both datasets under the same parent. The nightly backup
keeps two Restic histories, tagged `zfs-home` and `zfs-sqlite`. Home exclusions
apply only to home. A missing matching SQLite snapshot fails the run after
backing up home, except for an empty new store awaiting its first snapshot.
Use `zfs-backup dry-run` to check both and `zfs-backup status` for freshness.

Restore the two tags separately into empty staging directories. For example,
select snapshots from the same run with `zfs-backup restic snapshots` and run
`zfs-backup restic restore SNAPSHOT_ID --target STAGING_DIRECTORY` for each.
The SQLite backup contains paths relative to the user's private store. Put
it back there before starting services, or replace the restored home symlinks
with the actual directories on a system without ZFS. Do not follow restored
absolute symlinks while inspecting a staged home.

Run `python tests/sqlite-storage.py "$(command -v zfs-backup)"` to exercise
migration and a restore using a temporary local repository.

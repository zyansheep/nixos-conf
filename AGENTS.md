# For agents working in this repo

## Test anything with a window in a background compositor, always

This repo configures the desktop its owner is sitting at (Waybar, niri, the panels under the bar). Never test on the
live session: no pointer moves, clicks, typing, workspace switches or test windows on the real screen. On the real
session do only the install itself (file edits, a build, restarting the one service you changed) and at most a plain
`grim` screenshot, which needs no input.

A screenshot of something drawn is not a test of it. Before saying a button, a key or a link works, press it with
real input in the background compositor and look at what it did.

- **Looking:** `WLR_BACKENDS=headless WLR_LIBINPUT_NO_DEVICES=1 WLR_RENDERER=pixman sway -c <config>` with a private
  `XDG_RUNTIME_DIR` (a temp dir, mode 700) and `output HEADLESS-1 resolution 2820x1880 scale 2` (isomorph is
  1410 x 940 logical), then `grim` on that display. `wtype` keys reach it.
- **Clicking and typing:** a pure headless sway has no pointer, so `swaymsg seat … cursor press` and `wlrctl pointer`
  do nothing. Run `sway-unwrapped` on its X11 backend (`WLR_BACKENDS=x11`, output `X11-1`) inside a private `Xvfb`
  and drive it with `xdotool` on that X server only (X pixels are logical pixels times the scale).
- sway is not on this system: get it, `xvfb` and `xdotool` with
  `nix build --inputs-from . nixpkgs#<name> --no-link --print-out-paths`, never by changing a profile.
- Keep the private `XDG_RUNTIME_DIR` path short (a Wayland socket path over 108 characters fails). In a sandboxed
  agent shell `dbus-run-session` has no config and `/etc/localtime` is UTC: start `dbus-daemon` with a config file of
  your own that has a `<listen>` address, and set `TZ` for what you start.
- A program started in the test display must not take the real session's D-Bus name (use its standalone flag or a
  private bus), and must not open the real browser: give it a stand-in for `xdg-open`. A real browser may run there
  only with `--no-remote` and a throwaway profile.
- sway takes keyboard focus straight back from an on-demand layer surface, where niri leaves it, so a panel that
  closes on focus loss closes at once there: use the panel's keep-open flag for the rest of the checks.
- For niri's own focus rules (what a click on the bar does to an open panel), run a nested niri in the same
  private Xvfb: `niri -c <minimal config>` with `DISPLAY=:97`, the private `XDG_RUNTIME_DIR` and bus, then size
  its window to the screen with `xdotool windowsize`. It starts a `waybar` with your own config on its display
  even so: kill that by PID before testing. `niri msg layers` (with its `NIRI_SOCKET`) says which layer
  surfaces are mapped, to tell open from closed.
- Sizes measured there are not the real ones (fonts differ); positions relative to the screen's middle are.
- Stop what you started by the PIDs you recorded, not by matching command lines: a pattern on a store path once
  killed the real session's copy of the same program.
- Restarting Waybar kills anything started from it that still lives in its unit (a browser once did). Check
  `systemd-cgls --user-unit waybar.service` first; to reload its config without a restart, send SIGUSR2 to its main
  PID only, never `systemctl kill`.

## Where to work: a worktree, then a review branch

Make changes in a worktree of this repo off `origin/main`, never in `~/nixos-conf`: it may hold the user's uncommitted
work, and nixos-deploy reads it. Create one with `nixos-worktree new <topic>`, which puts it under
`~/.cache/nixos-conf-worktrees/<topic>` and initializes submodules (`cells/common/vendor/nm-sidebar`) from the local
reference so `nix build` works right away (or pass `--reference ~/nixos-conf/cells/common/vendor/nm-sidebar` to
`git submodule update --init` if creating one manually). Clean worktrees under `~/.cache/nixos-conf-worktrees/` whose
HEAD is merged into `origin/main` are pruned automatically after deploys (or on demand with `nixos-worktree prune`;
`--all` also cleans legacy `~/nixos-conf-*` worktrees).

Build the hosts you touched there (`nix build --no-link .#nixosConfigurations.<host>.config.system.build.toplevel`).
Commits must be signed (nixos-deploy deploys only signed commits): `git -c gpg.format=ssh -c
user.signingkey=$HOME/.ssh/id_ed25519.pub commit -S`. A commit on main reaches both hosts by itself (README: nixos-ci,
then nixos-deploy, functor first), so merging to main is deploying.

Don't push to main: since nixos-deploy.requireApprovals, a commit pushed straight to main blocks every deploy after it
until the user approves deploying it by hand. Push your branch as `review/<topic>` (`git push origin HEAD:refs/heads/review/<topic>`). Once
nixos-ci has built it, the review bot on functor asks the user to merge it, on their phone or laptop, with your
commits, the diff stat and the CI result. On Approve the bot merges it into main (a merge commit carrying the user's
signed approval) and deletes the branch. Follow it with

```sh
dither-ask review status <topic> --repo nixos-conf   # exit 0 merged, 77 sent back, 75 still waiting (or a conflict)
```

Sent back: read the user's message in its output, fix, and push the branch again (a new head asks again). A conflict
with main: rebase on `origin/main` and push again. Pushing a newer head withdraws the question about the older one.

## Applying changes: only via `review/<topic>`, never switch directly

Agents don't switch the system themselves (and `nrb-request` is retired):

- Never copy changes into `~/nixos-conf` to run a local rebuild, and never invoke `sudo rebuild`, `nrb`,
  `update-manager do rebuild`, the switch units, or `systemd-run` to apply a system configuration.
- Every system change goes through a signed commit on `review/<topic>` → `nixos-ci` build → user approval on phone or
  laptop (`dither-review` merges it to `main`) → `nixos-deploy` switches the hosts automatically.
- If a change is denied or waiting on approval, stop and wait for the user's decision; never route around it.

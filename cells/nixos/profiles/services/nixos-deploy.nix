# nixos-deploy: keep each host on the newest commit of main that nixos-ci built for it, the way dither-chat's
# deployer does: only green commits, checked after the switch, rolled back if a check fails.
#
# Every 5 minutes (a user service of zyansheep's, plus immediately on the CI host when nixos-ci finishes building
# main, and on laptops when AC power connects while an update is waiting):
#   1. Where this host stands: the commit it runs (`nixos-version --configuration-revision`), or, for a local build
#      (`nrb` from a tree with uncommitted changes, "<rev>-dirty"), the commit `rebuild` recorded for the tree it
#      built (core.rebuild; /var/lib/nixos-deploy/local-builds). Its base is where that meets main.
#   2. The candidates are the commits on main after the base, newest first; it takes the first that nixos-ci built
#      for this host (`nixos-ci results` on functor) and that hasn't failed here before.
#      Every commit between the base and the candidate must carry a good SSH signature from a key in
#      cells/home/profiles/_files/git-allowed-signers, as that file was in the RUNNING system (baked in at build
#      time, so a pushed commit can't vouch for itself). A commit that isn't signed blocks it and every candidate
#      after it, and says so once; `nrb` from a tree you checked is the way past one.
#   3. A host that isn't the CI host (isomorph) is the second wave: it only takes a candidate that the CI host
#      (functor, the canary) already runs, or has moved past, and never one the CI host marked bad.
#   4. A local build is never switched away from while main lacks its changes: the candidate must have, for every
#      file the local build changed, the same contents (nixos-deploy.liveFiles excepted). Otherwise it waits and
#      says so once; `nixos-deploy drop-local` lets it go anyway, and `nrb` from a tree with main merged in moves on.
#   5. It waits only for what a switch itself disturbs: no builds running, and AC power or battery at least
#      nixos-deploy.minBatteryPercent (default 40%). Agent runs and someone at the machine don't hold it: a switch
#      restarts no T3 server (their units have restartIfChanged = false), and z3-autoupdate restarts Z3 Code on its
#      own gates (`nixos-deploy busy --restart`).
#   6. It switches to nixos-ci's store path, through update-manager-switch@ (fetched from functor's cache with
#      signatures checked). ~/nixos-conf is fast-forwarded too when it can be, but needn't be.
#   7. Checks: no unit failed that hadn't before, every unit in nixos-deploy.checkUnits that was active still is,
#      and each nixos-deploy.postSwitch command prints nothing and succeeds.
#   8. A switch that fails without switching anything (a fetch, the cache) is tried again on the next 2 runs. A failed
#      check switches back to the previous system, runs the postSwitch commands again, marks the commit bad (never
#      tried again on this host), pauses, and starts a T3 thread in nixos-conf to find out why.
#
#   nixos-deploy status           what runs, what would deploy, gates, pause, history
#   nixos-deploy plan             what a run would deploy now, without the gates or switching
#   nixos-deploy apply [--force]  run now (--force skips the gates and the canary)
#   nixos-deploy pause [reason] / resume
#   nixos-deploy hold / unhold    keep this host where it is until unhold (a pause that starts no thread)
#   nixos-deploy drop-local       let the next deploy replace this host's local build although main lacks its changes
#   nixos-deploy busy [--restart] why a switch (or, with --restart, a restart of Z3 Code) should wait, or nothing
#
# With dither-approvals (profiles/services/dither-approvals.nix) on the host, the user hears of it on their phone: every
# alert also goes out as a dither-chat notice, and two moments become questions (kind `deploy`) whose answers count
# only when a device's signature checks against /etc/dither-approvals/keys:
#   - a failed deploy: Try it again (clears the bad mark), Resume (skip that commit), Keep paused, or Deny;
#   - a local build that blocks main: Replace it with main (= drop-local), or Deny.
# Each run reads the answers (`dither-ask status`); `nixos-deploy resume` by hand withdraws the questions.
# And (nixos-deploy.requireApprovals) a candidate deploys only when every commit on main's first-parent chain since the
# running one is approved (`dither-ask verify-range`): a merge the review bot made of a review/ branch you approved, or
# a bot's commit under a standing policy (z3-autoupdate's version bumps). A host key's signature alone no longer
# deploys anything. Stuck behind other commits, it asks you once whether to deploy main up to there anyway.
#   nixos-deploy log [-f]         the unit's journal
#
# `rebuild` (core.rebuild) refuses to switch to a tree that doesn't contain the running commit, so a stale
# ~/nixos-conf can't undo a deploy.
{
  inputs,
  common,
}: {
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.nixos-deploy;
  user = "zyansheep";
  onCiHost = config.networking.hostName == cfg.ciHost;
  # Read from this build, never from the commit being checked.
  allowedSigners = ../../../home/profiles/_files/git-allowed-signers;
  dither = config.dither-approvals or null;

  # Helper for creating and cleaning up nixos-conf worktrees under ~/.cache/nixos-conf-worktrees
  # instead of scattering sibling directories in ~/. Automatically initializes submodules from
  # ~/nixos-conf so `nix build` works with `?submodules=1`.
  worktreeCli = pkgs.writeShellApplication {
    name = "nixos-worktree";
    runtimeInputs = with pkgs; [coreutils git];
    text = ''
      conf=$HOME/nixos-conf
      cache=''${XDG_CACHE_HOME:-$HOME/.cache}
      root=$cache/nixos-conf-worktrees

      die() { echo "nixos-worktree: $*" >&2; exit 1; }

      cmd_new() {
        local topic=''${1:-} base=''${2:-origin/main} dir sm_path
        [ -n "$topic" ] || die "usage: nixos-worktree new <topic> [base]"
        if [[ ! $topic =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || [[ $topic == *..* ]]; then
          die "invalid topic '$topic' (use letters, digits, '.', '_' or '-')"
        fi
        dir=$root/$topic
        [ ! -e "$dir" ] || die "already exists: $dir"
        if [[ $base == origin/* ]]; then
          git -C "$conf" fetch --quiet origin main 2>/dev/null || true
        fi
        mkdir -p "$root"
        git -C "$conf" worktree add --quiet "$dir" -b "$topic" "$base"
        while read -r _ sm_path; do
          [ -n "$sm_path" ] || continue
          if [ -e "$conf/$sm_path/.git" ]; then
            git -C "$dir" submodule update --quiet --init --recursive --reference "$conf/$sm_path" -- "$sm_path"
          else
            git -C "$dir" submodule update --quiet --init --recursive -- "$sm_path"
          fi
        done < <(git -C "$dir" config --file .gitmodules --get-regexp '^submodule\..*\.path$' 2>/dev/null || true)
        printf '%s\n' "$dir"
      }

      cmd_list() {
        local wt="" head="" branch="" locked=0 bare=0 dirty merged line st
        emit() {
          [ -n "$wt" ] || return 0
          if [ "$bare" = 1 ]; then
            printf '%-58s %-24s %-7s %s\n' "$wt" "(bare)" "-" "-"
            return 0
          fi
          if [ ! -d "$wt" ]; then
            dirty="missing"
          elif st=$(git -C "$wt" status --porcelain --ignore-submodules=none 2>/dev/null); then
            if [ -z "$st" ]; then dirty="clean"; else dirty="dirty"; fi
          else
            dirty="error"
          fi
          if [ "$wt" = "$conf" ]; then
            merged="main-tree"
          elif [ -n "$head" ] && git -C "$conf" merge-base --is-ancestor "$head" origin/main 2>/dev/null; then
            merged="merged"
          else
            merged="unmerged"
          fi
          [ "$locked" = 1 ] && merged="$merged (locked)"
          printf '%-58s %-24s %-7s %s\n' "$wt" "''${branch:-detached}" "$dirty" "$merged"
        }
        while IFS= read -r line; do
          case $line in
            "")
              emit
              wt="" head="" branch="" locked=0 bare=0
              ;;
            "worktree "*) wt=''${line#worktree } ;;
            "HEAD "*) head=''${line#HEAD } ;;
            "branch refs/heads/"*) branch=''${line#branch refs/heads/} ;;
            "locked"*) locked=1 ;;
            "bare") bare=1 ;;
          esac
        done < <(git -C "$conf" worktree list --porcelain; echo)
      }

      cmd_prune() {
        local all=0 dry_run=0 do_fetch=1 quiet=0 arg p c
        local active_cwds=()
        for arg in "$@"; do
          case $arg in
            --all) all=1 ;;
            --dry-run) dry_run=1 ;;
            --no-fetch) do_fetch=0 ;;
            --quiet) quiet=1 ;;
            *) die "usage: nixos-worktree prune [--all] [--dry-run] [--no-fetch] [--quiet]" ;;
          esac
        done
        if [ "$do_fetch" = 1 ]; then
          git -C "$conf" fetch --quiet origin main 2>/dev/null || true
        fi
        git -C "$conf" worktree prune 2>/dev/null || true
        for p in /proc/[0-9]*/cwd; do
          c=$(readlink "$p" 2>/dev/null) || continue
          active_cwds+=("$c")
        done
        in_use() {
          local cur
          for cur in "''${active_cwds[@]}"; do
            if [ "$cur" = "$1" ] || [[ $cur == "$1/"* ]]; then
              return 0
            fi
          done
          return 1
        }

        local wt="" head="" branch="" locked=0 bare=0 line st
        maybe_remove() {
          [ -n "$wt" ] || return 0
          [ "$wt" != "$conf" ] || return 0
          [ "$bare" = 0 ] && [ "$locked" = 0 ] || return 0
          if [ "$all" = 1 ]; then
            [[ $wt == "$root/"* || $wt == "$HOME/nixos-conf-"* || $wt == "$cache/nixos-conf-"* ]] || return 0
          else
            [[ $wt == "$root/"* ]] || return 0
          fi
          [ -d "$wt" ] || return 0
          if in_use "$wt"; then return 0; fi
          st=$(git -C "$wt" status --porcelain --ignore-submodules=none 2>/dev/null) || return 0
          [ -z "$st" ] || return 0
          [ -n "$head" ] || return 0
          git -C "$conf" merge-base --is-ancestor "$head" origin/main 2>/dev/null || return 0
          if [ "$dry_run" = 1 ]; then
            echo "would remove $wt''${branch:+ (branch $branch)}"
            return 0
          fi
          # --force is required by git when a clean worktree contains initialized submodules.
          if git -C "$conf" worktree remove --force "$wt"; then
            if [ -n "$branch" ] && [ "$branch" != main ]; then
              git -C "$conf" branch -d "$branch" >/dev/null 2>&1 || true
            fi
            [ "$quiet" = 1 ] || echo "removed $wt''${branch:+ (branch $branch)}"
          fi
        }
        while IFS= read -r line; do
          case $line in
            "")
              maybe_remove
              wt="" head="" branch="" locked=0 bare=0
              ;;
            "worktree "*) wt=''${line#worktree } ;;
            "HEAD "*) head=''${line#HEAD } ;;
            "branch refs/heads/"*) branch=''${line#branch refs/heads/} ;;
            "locked"*) locked=1 ;;
            "bare") bare=1 ;;
          esac
        done < <(git -C "$conf" worktree list --porcelain; echo)
      }

      case ''${1:-list} in
        new) shift; cmd_new "$@" ;;
        list) cmd_list ;;
        prune) shift; cmd_prune "$@" ;;
        *) die "usage: nixos-worktree [new <topic> [base]|list|prune [--all] [--dry-run] [--no-fetch] [--quiet]]" ;;
      esac
    '';
  };

  cli = pkgs.writeShellApplication {
    name = "nixos-deploy";
    runtimeInputs = with pkgs; [
      bash
      coreutils
      gawk
      git
      gnugrep
      jq
      libnotify
      openssh
      procps
      sqlite
      systemd
      util-linux
    ];
    text = ''
      conf=$HOME/nixos-conf
      url=https://github.com/zyansheep/nixos-conf.git
      state=''${XDG_STATE_HOME:-$HOME/.local/state}/nixos-deploy
      runtime=''${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/nixos-deploy
      local_builds=/var/lib/nixos-deploy/local-builds
      host=${config.networking.hostName}
      ci_host=${cfg.ciHost}
      on_ci_host=${lib.boolToString onCiHost}
      check_units=(${lib.escapeShellArgs cfg.checkUnits})
      post_switch=(${lib.escapeShellArgs cfg.postSwitch})
      live_files=(${lib.escapeShellArgs cfg.liveFiles})
      min_battery=${lib.escapeShellArg (if cfg.minBatteryPercent == null then "" else toString cfg.minBatteryPercent)}
      alert_command=${lib.escapeShellArg (toString cfg.alertCommand)}
      dither_ask=${lib.optionalString (dither != null) "${dither.package}/bin/dither-ask"}
      require_approvals=${lib.boolToString cfg.requireApprovals}
      keys=/etc/dither-approvals/keys
      export DITHER_ASK_URL=${lib.escapeShellArg (lib.optionalString (dither != null) dither.url)}
      export DITHER_ASK_TOKEN_FILE=${lib.escapeShellArg (lib.optionalString (dither != null) dither.tokenFile)}
      thread_args=(--provider ${lib.escapeShellArg cfg.thread.provider} --model ${lib.escapeShellArg cfg.thread.model})
      t3_db=$HOME/.t3/userdata/statev2.sqlite
      clone=$state/main.git
      allowed_signers=${allowedSigners}
      mkdir -p "$state/bad" "$state/tries" "$state/dropped" "$state/asks" "$state/approved" "$state/unapproved-base" "$runtime"

      say() { echo "nixos-deploy: $*" >&2; }
      record() { printf '%s %s\n' "$(date -Is)" "$*" >>"$state/history"; say "$*"; }
      # $1 title, $2 body, $3 urgency (low, normal, critical): a notification here, and (unless $4 is "here", when a
      # question about it follows) a dither-chat notice and nixos-deploy.alertCommand, which reach the user wherever
      # they are.
      alert() {
        notify-send --app-name "nixos-deploy" --urgency "''${3:-normal}" "$1" "''${2:-}" 2>/dev/null || true
        [ "''${4:-}" = here ] && return 0
        if [ -n "$dither_ask" ]; then
          local urgency=normal
          case ''${3:-normal} in critical) urgency=high ;; low) urgency=low ;; esac
          printf '%s\n' "''${2:-}" | "$dither_ask" alert --title "$1 ($host)" --body-file - --urgency "$urgency" >>"$state/alert.log" 2>&1 || true
        fi
        if [ -n "$alert_command" ]; then
          bash -c "$alert_command" alert "$1" "''${2:-}" "''${3:-normal}" >>"$state/alert.log" 2>&1 || true
        fi
      }

      # --- questions (dither-approvals) ---------------------------------------------------------------------------
      # $1 key (one question per key, its id kept in $state/asks/KEY), $2 title, $3 body, $4 state and $5 reason for
      # the dither-deploy-v1 payload, the rest --action specs. Returns 1 when it couldn't ask (no dither, the hub).
      ask() {
        local key=$1 title=$2 body=$3 st=$4 reason=$5 out id
        shift 5
        [ -n "$dither_ask" ] || return 1
        [ -e "$state/asks/$key" ] && return 0
        reason=$(printf '%s' "$reason" | tr '\n' ' ' | LC_ALL=C tr -cd ' -~' | cut -c1-300)
        out=$(printf '%s\n' "$body" | "$dither_ask" request --kind deploy --title "$title" --body-file - \
          --payload-file <(printf 'dither-deploy-v1\nhost %s\ncommit %s\nstate %s\nreason %s\n' "$host" "$candidate" "$st" "$reason") \
          "$@" --urgency high --expires 604800 2>>"$state/alert.log") || true
        id=$(jq -r '.id // empty' <<<"$out" 2>/dev/null || true)
        if [ -z "$id" ]; then
          record "could not ask on dither-chat (see $state/alert.log)"
          return 1
        fi
        echo "$id" >"$state/asks/$key"
        record "asked on dither-chat: $title ($id)"
      }
      # The answer to question $1, if it came: sets ans_action and ans_note (" on <device>: <message>") and forgets
      # the question. Returns 1 while it waits or the hub can't be reached, and when it ended unanswered or its answer
      # doesn't verify (both recorded, and the question forgotten).
      answer() {
        local id out rc=0 st
        id=$(cat "$state/asks/$1" 2>/dev/null) || return 1
        out=$("$dither_ask" status "$id" --keys "$keys" 2>>"$state/alert.log") || rc=$?
        st=$(jq -r '.state // empty' <<<"$out" 2>/dev/null || true)
        case $rc in
          0 | 77)
            ans_action=$(jq -r '.action' <<<"$out")
            ans_note=" on $(jq -r '.device.name // "the page"' <<<"$out")$(jq -r 'if .message then ": " + .message else "" end' <<<"$out")"
            rm -f "$state/asks/$1"
            record "answered $id: $ans_action$ans_note"
            return 0
            ;;
          75)
            [ "$st" = waiting ] && return 1
            record "question $id ended unanswered ($st)"
            ;;
          76) record "the answer to $id does not verify against $keys: ignored" ;;
          64) record "question $id is gone from the hub" ;;
          *) return 1 ;;
        esac
        rm -f "$state/asks/$1"
        return 1
      }
      # $1 why: withdraws every open question.
      withdraw() {
        local f
        for f in "$state"/asks/*; do
          [ -e "$f" ] || continue
          "$dither_ask" cancel "$(cat "$f")" --reason "$1" >/dev/null 2>>"$state/alert.log" || true
          rm -f "$f"
        done
      }
      # Acts on the answers that came since the last run.
      take_answers() {
        local f key rev sys
        [ -n "$dither_ask" ] || return 0
        for f in "$state"/asks/failed-*; do
          [ -e "$f" ] || continue
          key=$(basename "$f")
          rev=''${key#failed-}
          answer "$key" || continue
          case $ans_action in
            retry | resume)
              if [ "$ans_action" = retry ]; then rm -f "''${state:?}/bad/$rev" "''${state:?}/tries/$rev"; fi
              rm -f "''${state:?}/paused"
              record "resumed ($ans_action$ans_note)"
              ;;
            *) record "kept paused$ans_note" ;;
          esac
        done
        for f in "$state"/asks/unapproved-*; do
          [ -e "$f" ] || continue
          key=$(basename "$f")
          rev=''${key#unapproved-}
          answer "$key" || continue
          if [ "$ans_action" = deploy-range ] && [ -s "$state/unapproved-base/$rev" ]; then
            cp "$state/unapproved-base/$rev" "$state/approved/$rev"
            record "deploying main up to ''${rev:0:12} approved by hand$ans_note"
          fi
        done
        for f in "$state"/asks/local-*; do
          [ -e "$f" ] || continue
          key=$(basename "$f")
          sys=''${key#local-}
          answer "$key" || continue
          if [ "$ans_action" = drop-local ]; then
            touch "$state/dropped/$sys"
            record "the local build may be replaced by main's build$ans_note"
          fi
        done
      }
      wait_for() {
        echo "$(date -Is) $1" >"$state/waiting"
        say "$1"
      }
      # Says $2 once per key $1, in the history and as an alert.
      tell_once() {
        [ -e "$state/told-$1" ] && return 0
        touch "$state/told-$1"
        record "$2"
        alert "Update waiting on $host" "$2" low
      }

      paused() { [ -e "$state/paused" ]; }
      pause() {
        { echo "since   $(date -Is)"; echo "reason  $1"; } >"$state/paused"
        record "paused: $1"
      }

      # --- gates ------------------------------------------------------------------------------------------------
      graphical_session() {
        local s
        while read -r s _; do
          [ "$(loginctl show-session "$s" -p Name --value 2>/dev/null)" = "$USER" ] || continue
          [ "$(loginctl show-session "$s" -p Type --value 2>/dev/null)" = wayland ] || continue
          [ "$(loginctl show-session "$s" -p State --value 2>/dev/null)" = active ] && return 0
        done < <(loginctl list-sessions --no-legend 2>/dev/null)
        return 1
      }

      t3_runs() {
        [ -r "$t3_db" ] || { echo 0; return 0; }
        # Runs left "running" by a crash would block forever, so only recent ones count.
        sqlite3 -readonly "$t3_db" "select count(*) from orchestration_v2_projection_runs
          where status in ('queued', 'preparing', 'starting', 'running')
            and julianday(requested_at) > julianday('now', '-12 hours')" 2>/dev/null || echo 0
      }

      # Prints why a switch should wait, or nothing.
      switch_busy() {
        local supply on_ac=0 battery=0 max_cap=-1 cap
        for supply in /sys/class/power_supply/*; do
          [ -r "$supply/type" ] || continue
          case $(cat "$supply/type") in
            Battery)
              battery=1
              cap=$(cat "$supply/capacity" 2>/dev/null || true)
              if [[ $cap =~ ^[0-9]+$ ]] && [ "$cap" -gt "$max_cap" ]; then
                max_cap=$cap
              fi
              ;;
            Mains | USB) [ "$(cat "$supply/online" 2>/dev/null)" = 1 ] && on_ac=1 ;;
          esac
        done
        if [ "$battery" = 1 ] && [ "$on_ac" = 0 ]; then
          if [ -z "$min_battery" ]; then
            echo "on battery"
            return
          elif [ "$max_cap" -lt 0 ]; then
            echo "on battery (charge unknown)"
            return
          elif [ "$max_cap" -lt "$min_battery" ]; then
            echo "on battery (''${max_cap}% < ''${min_battery}%)"
            return
          fi
        fi
        if [ -n "$(systemctl list-units --no-legend --plain --state=activating,active nixos-ci.service nixos-ci-update.service nixos-ci-poll.service 2>/dev/null)" ]; then
          echo "nixos-ci is building"
          return
        fi
        # Nix builds run as nixbld users; cargo and rustc are local Rust builds.
        if pgrep -G nixbld >/dev/null || pgrep -x 'cargo|rustc|nixos-rebuild' >/dev/null; then
          echo "a build is running"
          return
        fi
        return 0
      }

      # Prints why restarting the T3 server or the desktop app should wait, or nothing: a switch is being made or
      # checked (its check would see the units restarting), an agent run would be cut off, or (with a graphical
      # session) someone is using the machine.
      restart_busy() {
        local runs
        # nixos-deploy.service is a oneshot: while it runs, it is "activating", which is-active doesn't count.
        if [ -n "$(systemctl --user list-units --no-legend --plain --state=activating,active nixos-deploy.service 2>/dev/null)" ] ||
          [ -n "$(systemctl list-units --no-legend --plain --state=activating,active 'update-manager-switch@*' 'update-manager-boot@*' 2>/dev/null)" ]; then
          echo "a switch is under way"
          return
        fi
        runs=$(t3_runs)
        [ "''${runs:-0}" -gt 0 ] && { echo "$runs T3 agent run(s) in progress"; return; }
        if graphical_session && [ ! -e "$runtime/idle" ] && ! pgrep -x swaylock >/dev/null; then
          echo "someone is at the machine (input in the last 15 minutes, screen unlocked)"
          return
        fi
        return 0
      }

      # --- what to deploy ---------------------------------------------------------------------------------------
      ci_results() {
        if [ "$on_ci_host" = true ]; then
          nixos-ci results "$@"
        else
          ssh -o BatchMode=yes -o ConnectTimeout=5 "$ci_host" nixos-ci results "$@"
        fi
      }

      # Prints the CI host's running commit (without -dirty) on the first line, then the commits it marked bad.
      canary_state() {
        ssh -o BatchMode=yes -o ConnectTimeout=5 "$ci_host" \
          'r=$(nixos-version --configuration-revision 2>/dev/null); echo "''${r%-dirty}"; ls "''${XDG_STATE_HOME:-$HOME/.local/state}/nixos-deploy/bad" 2>/dev/null; true'
      }

      # Prints the first commit in $1..$2 (oldest first) without a good signature from an allowed signer, or nothing.
      # Fails closed: if the range can't be listed, $2 itself counts as unsigned.
      unsigned_commit() {
        local c list
        list=$(git -C "$clone" rev-list --reverse "$1..$2") || { echo "$2"; return 0; }
        while read -r c; do
          [ -n "$c" ] || continue
          git -C "$clone" -c gpg.format=ssh -c gpg.ssh.allowedSignersFile="$allowed_signers" \
            verify-commit "$c" >/dev/null 2>&1 || { echo "$c"; return 0; }
        done <<<"$list"
        return 0
      }

      # Whether every commit on main's first-parent chain from $1 (excluded) to $2 is approved: a merge of a review/
      # branch carrying an approval signed by a device in $keys, or a bot's commit under a standing policy
      # (`dither-ask verify-range`, dither-chat docs/approvals.md). Or you approved deploying that range itself, from
      # the question `apply` asks when it is stuck (an approval of a range ending at $2 that began at or before $1).
      approved_range() {
        local from
        "$dither_ask" verify-range "$1" "$2" --keys "$keys" --repo nixos-conf --git-dir "$clone" >/dev/null 2>>"$state/verify.log" && return 0
        from=$(cat "$state/approved/$2" 2>/dev/null) || return 1
        git -C "$clone" merge-base --is-ancestor "$from" "$1" 2>/dev/null
      }

      # Prints a commit of ~/nixos-conf's tracked files as they are on disk, parented on HEAD, for a local build
      # that `rebuild` didn't record (one from before it recorded them); nothing if the tree has no changes.
      snapshot_tree() {
        local index tree commit
        index=$(mktemp)
        cp "$(git -C "$conf" rev-parse --path-format=absolute --git-path index)" "$index" || { rm -f "$index"; return 1; }
        GIT_INDEX_FILE=$index git -C "$conf" add -u
        # Files programs edit live stay as HEAD has them, so editing them doesn't make another local build.
        [ ''${#live_files[@]} -eq 0 ] || GIT_INDEX_FILE=$index git -C "$conf" reset -q HEAD -- "''${live_files[@]}"
        tree=$(GIT_INDEX_FILE=$index git -C "$conf" write-tree)
        rm -f "$index"
        [ "$tree" != "$(git -C "$conf" rev-parse "HEAD^{tree}")" ] || return 0
        # Dated like HEAD, so the same tree gives the same commit on every run.
        commit=$(GIT_AUTHOR_DATE=$(git -C "$conf" log -1 --format=%cI HEAD) GIT_COMMITTER_DATE=$(git -C "$conf" log -1 --format=%cI HEAD) \
          git -C "$conf" commit-tree "$tree" -p HEAD -m "local build on $host (snapshot by nixos-deploy)")
        git -C "$conf" update-ref "refs/nixos-deploy/local/$commit" "$commit"
        echo "$commit"
      }

      # Prints the files whose changes from $1 to local build $2 candidate $3 lacks (nixos-deploy.liveFiles left
      # out), or nothing: the candidate holds the changes if the patch $1..$2 applies to it in reverse. Files main
      # changed too (flake.lock) count as held when the local build's hunks are there, whatever else main did.
      local_changes_missing() {
        local f changed=() patch index names missing=""
        # A list that can't be made (a blob fetch offline) holds the deploy rather than letting it through.
        names=$(git -C "$clone" diff --no-renames --name-only "$1" "$2") || { echo "(could not list the local build's changes)"; return 0; }
        while read -r f; do
          [ -n "$f" ] || continue
          printf '%s\n' "''${live_files[@]}" | grep -qxF -- "$f" && continue
          changed+=("$f")
        done <<<"$names"
        [ ''${#changed[@]} -gt 0 ] || return 0
        patch=$(mktemp)
        index=$(mktemp -u)
        git -C "$clone" diff --no-renames --binary "$1" "$2" -- "''${changed[@]}" >"$patch"
        GIT_INDEX_FILE=$index git -C "$clone" read-tree "$3"
        if ! GIT_INDEX_FILE=$index git -C "$clone" apply --cached --reverse --check "$patch" 2>/dev/null; then
          # Name the files that differ, for the message.
          for f in "''${changed[@]}"; do
            git -C "$clone" diff --no-renames --binary "$1" "$2" -- "$f" >"$patch"
            GIT_INDEX_FILE=$index git -C "$clone" apply --cached --reverse --check "$patch" 2>/dev/null || missing+="$f"$'\n'
          done
          [ -n "$missing" ] || missing="(the changes together)"
        fi
        rm -f "$patch" "$index"
        printf '%s' "$missing"
      }

      # Sets running (what `nixos-version` says), local (the local build's commit, or empty), base (where this host
      # meets main), candidate and candidate_path (the commit to deploy and nixos-ci's system for it), and blocked
      # (why a candidate can't be used yet, or empty); or sets why (there's nothing to deploy) and returns 1.
      # Not in $(...): the caller needs the variables.
      plan() {
        local rev revs results path tip tip_result unsigned recorded at missing sigbase head
        local unsigned_seen="" canary_rev="" canary_bad="" canary_skipped=""
        unapproved=
        unapproved_base=
        why=
        blocked=
        lbuild=
        running=$(nixos-version --configuration-revision 2>/dev/null || true)
        at=''${running%-dirty}
        if ! [[ $at =~ ^[0-9a-f]{40}$ ]]; then
          why="the running system doesn't record its commit ('$running'): switch once with nrb"
          return 1
        fi
        [ -d "$clone" ] || git clone --quiet --bare --filter=blob:none "$url" "$clone"
        git -C "$clone" fetch --quiet origin +refs/heads/main:refs/heads/main || {
          why="could not fetch main"
          return 1
        }
        if [[ $running == *-dirty ]]; then
          recorded="$local_builds/$(basename "$(readlink -f /run/current-system)")"
          if [ -r "$recorded" ]; then
            lbuild=$(cat "$recorded")
          else
            # Built before `rebuild` recorded local builds: the tree as it is now is the best guess, if it still
            # holds the commit that was built.
            head=$(git -C "$conf" rev-parse HEAD 2>/dev/null || true)
            if [ -n "$head" ] && git -C "$conf" merge-base --is-ancestor "$at" "$head" 2>/dev/null; then
              if ! lbuild=$(snapshot_tree); then
                why="could not read $conf to tell what this host's local build holds"
                return 1
              fi
              # A clean tree: what was built is now committed, so HEAD stands for it.
              [ -n "$lbuild" ] || lbuild=$head
            fi
          fi
          if [ -z "$lbuild" ]; then
            why="this host runs a local build of ''${at:0:12} whose tree is unknown (no record, and $conf moved on): nrb once to record it"
            return 1
          fi
        elif ! git -C "$clone" merge-base --is-ancestor "$at" main 2>/dev/null; then
          # A commit off main (nrb from a branch): it counts as a local build.
          lbuild=$at
        fi
        # Signatures are checked from the newest commit of main this host is known to run.
        sigbase=$at
        if [ -n "$lbuild" ]; then
          git -C "$clone" fetch --quiet "$conf" "+refs/nixos-deploy/*:refs/conf/nixos-deploy/*" "+refs/heads/*:refs/conf/heads/*" 2>/dev/null || true
          if ! git -C "$clone" cat-file -e "$lbuild^{commit}" 2>/dev/null; then
            why="this host runs ''${lbuild:0:12}, which neither main nor $conf has: nrb from main to rejoin"
            return 1
          fi
          base=$(git -C "$clone" merge-base "$lbuild" main) || {
            why="this host's build ''${lbuild:0:12} shares no history with main"
            return 1
          }
          git -C "$clone" merge-base --is-ancestor "$at" main 2>/dev/null || sigbase=$(git -C "$clone" merge-base "$at" main 2>/dev/null || echo "$base")
          # A local build that is on main after all (committed, merged) is no local build.
          if git -C "$clone" merge-base --is-ancestor "$lbuild" main; then base=$lbuild; lbuild=; fi
        else
          base=$at
        fi

        mapfile -t revs < <(git -C "$clone" rev-list --first-parent --max-count 50 "$base..main")
        if [ ''${#revs[@]} -eq 0 ]; then
          if [ -n "$lbuild" ]; then why="runs a local build of ''${base:0:12}, the tip of main"; else why="up to date with main (''${base:0:12})"; fi
          return 1
        fi
        tip=''${revs[0]}
        results=$(ci_results "''${revs[@]}") || { why="could not ask $ci_host for nixos-ci's results"; return 1; }
        if [ "$on_ci_host" != true ]; then
          local cs
          cs=$(canary_state) || { why="could not reach $ci_host to check what it runs (the canary)"; return 1; }
          canary_rev=$(head -n 1 <<<"$cs")
          canary_bad=$(tail -n +2 <<<"$cs")
        fi
        candidate=
        candidate_path=
        for rev in "''${revs[@]}"; do
          [ -e "$state/bad/$rev" ] && continue
          path=$(awk -v rev="$rev" -v host="$host" '
            $1 == "rev" { cur = $2; next }
            cur == rev && $1 == host && $2 == "ok" { print $3 }' <<<"$results")
          [ -n "$path" ] || continue
          if [ "$on_ci_host" != true ] && [ "''${CANARY:-1}" = 1 ]; then
            grep -qxF "$rev" <<<"$canary_bad" && continue
            if ! git -C "$clone" merge-base --is-ancestor "$rev" "$canary_rev" 2>/dev/null; then
              canary_skipped=$rev
              continue
            fi
          fi
          unsigned=$(unsigned_commit "$sigbase" "$rev")
          if [ -n "$unsigned" ]; then
            # Older candidates may still be clean of it; but say so, once per commit.
            tell_once "unsigned-$unsigned" "commit ''${unsigned:0:12} on main isn't signed by a trusted key: not deploying it or anything after it"
            unsigned_seen=$unsigned
            continue
          fi
          if [ "$require_approvals" = true ] && ! approved_range "$sigbase" "$rev"; then
            # An older candidate may be covered still (an approved merge before an unapproved push).
            [ -n "$unapproved" ] || unapproved=$rev
            continue
          fi
          candidate=$rev
          candidate_path=$path
          break
        done
        if [ -z "$candidate" ] && [ -n "$unapproved" ]; then
          unapproved_base=$sigbase
          why="main up to ''${unapproved:0:12} holds commits you haven't approved (not a merge of an approved review/ branch, nor a bot's commit under a standing policy); nothing after them deploys until you approve them"
          return 1
        fi
        if [ -z "$candidate" ] && [ -n "$unsigned_seen" ]; then
          why="commit ''${unsigned_seen:0:12} on main isn't signed by a key in git-allowed-signers; nothing after it deploys (nrb from a checked tree to move past it)"
          return 1
        fi
        if [ -z "$candidate" ]; then
          tip_result=$(awk -v rev="$tip" -v host="$host" '$1 == "rev" { cur = $2; next } cur == rev && $1 == host { print $2 }' <<<"$results")
          if [ -n "$canary_skipped" ]; then
            why="waiting for $ci_host (the canary) to run ''${canary_skipped:0:12} first (it runs ''${canary_rev:0:12})"
          elif [ "$tip_result" = FAILED ]; then
            why="main (''${tip:0:12}) doesn't build for $host, and no commit between it and ''${base:0:12} did"
          else
            why="nixos-ci hasn't built a newer commit for $host yet (main is ''${tip:0:12})"
          fi
          return 1
        fi
        if [ -n "$lbuild" ] && [ ! -e "$state/dropped/$(basename "$(readlink -f /run/current-system)")" ]; then
          missing=$(local_changes_missing "$base" "$lbuild" "$candidate")
          if [ -n "$missing" ]; then
            blocked="$host runs a local build (''${lbuild:0:12}) whose changes to $(echo "$missing" | tr '\n' ' ')aren't on main as built: commit them to main, or nixos-deploy drop-local to let them go"
          fi
        fi
        return 0
      }

      # --- checks after a switch --------------------------------------------------------------------------------
      failed_units() {
        { systemctl --failed --no-legend --plain 2>/dev/null; systemctl --user --failed --no-legend --plain 2>/dev/null; } |
          awk '{print $1}' | sort -u
      }
      active_check_units() {
        local unit
        for unit in "''${check_units[@]}"; do
          systemctl --user is-active --quiet "$unit" && echo "$unit"
        done
        return 0
      }
      run_post_switch() {
        local cmd out
        for cmd in "''${post_switch[@]}"; do
          # What it says on stderr is its log, not a problem.
          if ! out=$(bash -c "$cmd" 2>>"$state/post-switch.log") || [ -n "$out" ]; then
            echo "$cmd: ''${out:-exited non-zero}"
          fi
        done
        return 0
      }
      # Prints what is wrong after the switch to $1, or nothing. $2/$3: failed units and active check units before.
      health() {
        local want=$1 failed_before=$2 active_before=$3 unit new problems
        [ "$(readlink -f /run/current-system)" = "$want" ] || { echo "/run/current-system is not $want"; return; }
        # Let restarted units settle before judging them.
        sleep 20
        problems=$(run_post_switch)
        [ -z "$problems" ] || { echo "$problems"; return; }
        while read -r unit; do
          [ -z "$unit" ] || systemctl --user is-active --quiet "$unit" || { echo "$unit is no longer active"; return; }
        done <<<"$active_before"
        new=$(comm -13 <(echo "$failed_before") <(failed_units))
        if [ -n "$new" ]; then echo "units failed after the switch: $(echo "$new" | tr '\n' ' ')"; fi
        return 0
      }

      switch_unit() {
        # The instance is the escaped store name: a bare "-" would decode to "/".
        echo "update-manager-switch@$(systemd-escape "$(basename "$1")").service"
      }

      # --- the T3 debug thread ------------------------------------------------------------------------------------
      # $1 title, $2 brief, $3 "here" when a question follows (the alert stays on this host).
      start_thread() {
        local title=$1 body=$2 out link
        t3 project add "$conf" >/dev/null 2>&1 || true
        if out=$(printf '%s\n' "$body" | t3 thread start "$conf" - --title "$title" "''${thread_args[@]}" --json 2>>"$state/thread.err"); then
          link=$(jq -r '.link // .threadId // empty' <<<"$out" 2>/dev/null || true)
          echo "thread  ''${link:-$out}" >>"$state/paused"
          record "debug thread: ''${link:-$out}"
          alert "$title" "Paused. A T3 thread on $host is looking into it: ''${link:-see nixos-deploy status}" critical "''${3:-}"
        else
          record "could not start the debug thread (see $state/thread.err)"
          alert "$title" "Paused. Could not start a T3 thread; see nixos-deploy status on $host." critical "''${3:-}"
        fi
      }

      debug_prompt() {
        # $1 what failed, $2 log file, $3 what was done about it
        cat <<EOF
      nixos-deploy on $host switched to commit $candidate of nixos-conf and a check failed. Find out why.

      What happened: $1
      $3

      Deploys on $host are paused (\`nixos-deploy status\`; its state is in $state, the log of this attempt is
      $2, and \`nixos-deploy log\` shows the unit's journal), and $candidate is marked bad on $host, so it is
      never tried again; a later commit on main is. How it works is in
      ~/nixos-conf/cells/nixos/profiles/services/nixos-deploy.nix.

      Last lines of the log:
      $(tail -n 60 "$2" 2>/dev/null)

      If the cause is clear and the fix is small and safe, fix it: work in a fresh worktree of nixos-conf off
      origin/main (\`nixos-worktree new <topic>\`, never in ~/nixos-conf, which may hold uncommitted work), build
      the hosts you touched (\`nix build --no-link .#nixosConfigurations.$host.config.system.build.toplevel\`),
      sign the commit (\`git -c gpg.format=ssh -c user.signingkey=$HOME/.ssh/id_ed25519.pub commit -S\`), and push
      to \`origin HEAD:refs/heads/review/<topic>\` (never straight to main). Follow review with
      \`dither-ask review status <topic> --repo nixos-conf\`; once approved and merged, \`nixos-deploy resume\` on
      $host deploys the fix once nixos-ci has built it. Don't run \`nixos-deploy apply --force\` yourself.

      If it isn't clear, or the fix is risky, change nothing: leave deploys paused, and end with what broke, the
      evidence, and the options, for the user to review.
      EOF
      }

      # --- apply --------------------------------------------------------------------------------------------------
      apply() {
        local force=$1 reason prev log failed_before active_before problem="" running lbuild base candidate candidate_path
        local why blocked tries key
        exec 9>"$runtime/lock"
        flock -n 9 || { say "another run is in progress"; return 0; }
        take_answers
        if paused; then say "paused ($(sed -n 's/^reason  //p' "$state/paused"))"; return 0; fi

        if [ "$force" = 1 ]; then export CANARY=0; fi
        if ! plan; then
          wait_for "$why"
          if [ -n "$unapproved" ] && [ ! -e "$state/told-unapproved-$unapproved" ]; then
            touch "$state/told-unapproved-$unapproved"
            record "$why"
            echo "$unapproved_base" >"$state/unapproved-base/$unapproved"
            candidate=$unapproved
            ask "unapproved-$unapproved" "Deploy unapproved commits on main to $host?" \
              "$why."$'\n\n'"The commits ($unapproved_base..$unapproved, first parent):"$'\n'"$(git -C "$clone" log --first-parent --format='%h %an: %s' "$unapproved_base..$unapproved" | head -n 40)"$'\n\n'"Deploy them: this host may switch to main up to ''${unapproved:0:12} as they are. Deny: it stays where it is." \
              unapproved "$unapproved_base..$unapproved" --action 'deploy-range:signed=Deploy them' ||
              alert "Unapproved commits on main" "$why" normal
          fi
          return 0
        fi
        if [ -n "$blocked" ]; then
          wait_for "$blocked"
          key=local-$(basename "$(readlink -f /run/current-system)")
          if [ -n "$dither_ask" ] && [ ! -e "$state/told-$key" ]; then
            touch "$state/told-$key"
            record "$blocked"
            ask "$key" "A local build on $host holds back ''${candidate:0:12}" \
              "$blocked"$'\n\n'"Replace it with main: main's build ''${candidate:0:12} replaces the running local build; its changes stay in ~/nixos-conf, uncommitted." \
              blocked "$blocked" --action 'drop-local:signed=Replace it with main' ||
              alert "Update waiting on $host" "$blocked" low
          fi
          tell_once "$key" "$blocked"
          return 0
        fi
        if [ "$force" != 1 ]; then
          if [ "$on_ci_host" = true ]; then
            # When woken by nixos-ci's main-ready stamp, give the oneshot a few seconds to finish exiting.
            for _ in 1 2 3 4 5; do
              [ -n "$(systemctl list-units --no-legend --plain --state=activating,active nixos-ci.service nixos-ci-update.service nixos-ci-poll.service 2>/dev/null)" ] || break
              sleep 1
            done
          fi
          reason=$(switch_busy || true)
          if [ -n "$reason" ]; then
            wait_for "waiting to deploy ''${candidate:0:12}: $reason"
            return 0
          fi
        fi
        rm -f "''${state:?}/waiting"

        log=$state/deploy-''${candidate:0:12}.log
        : >>"$log"
        prev=$(readlink -f /run/current-system)
        failed_before=$(failed_units)
        active_before=$(active_check_units)
        record "deploying ''${candidate:0:12} ($candidate_path, running ''${running:0:12}$([ -n "$lbuild" ] && echo ", a local build ''${lbuild:0:12}"))"
        if ! systemctl start "$(switch_unit "$candidate_path")" >>"$log" 2>&1; then
          problem="the switch to $candidate_path failed ($(switch_unit "$candidate_path"))"
          if [ "$(readlink -f /run/current-system)" = "$prev" ]; then
            # Nothing switched: a fetch or the cache, most likely. Try again on the next runs before calling it bad.
            tries=$(($(cat "$state/tries/$candidate" 2>/dev/null || echo 0) + 1))
            echo "$tries" >"$state/tries/$candidate"
            if [ "$tries" -lt 3 ]; then
              record "$problem; nothing switched, trying again next run ($tries of 3)"
              return 0
            fi
          fi
        fi
        # Keep origin/main fresh in ~/nixos-conf (used by nixos-worktree prune) and fast-forward when on main.
        git -C "$conf" fetch --quiet origin main >/dev/null 2>&1 || true
        if [ "$(git -C "$conf" symbolic-ref --short HEAD 2>/dev/null)" = main ]; then
          git -C "$conf" merge --ff-only --quiet "$candidate" >/dev/null 2>&1 || true
        fi
        if [ -z "$problem" ]; then
          problem=$(health "$candidate_path" "$failed_before" "$active_before" 2>&1 | tee -a "$log" || true)
        fi
        if [ -z "$problem" ]; then
          rm -f "''${state:?}/tries/$candidate"
          record "deployed ''${candidate:0:12}"
          ${lib.getExe worktreeCli} prune --no-fetch --quiet || true
          notify-send --app-name "nixos-deploy" "System updated" "$host runs ''${candidate:0:12} of nixos-conf now" 2>/dev/null || true
          return 0
        fi

        record "deploying ''${candidate:0:12} failed: $problem"
        touch "$state/bad/$candidate"
        local rolled="Nothing was switched."
        if [ "$(readlink -f /run/current-system)" != "$prev" ]; then
          if systemctl start "$(switch_unit "$prev")" >>"$log" 2>&1; then
            run_post_switch >>"$log" 2>&1
            rolled="It was switched back to the previous system ($prev)."
          else
            rolled="Switching back to $prev FAILED ($(switch_unit "$prev")); the new system is still active."
          fi
        fi
        record "$rolled"
        pause "deploying ''${candidate:0:12} failed: $problem"
        start_thread "nixos-conf ''${candidate:0:12} failed on $host" "$(debug_prompt "$problem" "$log" "$rolled")" "''${dither_ask:+here}"
        if [ -n "$dither_ask" ]; then
          ask "failed-$candidate" "nixos-conf ''${candidate:0:12} failed on $host" \
            "$problem"$'\n'"$rolled"$'\n\n'"Deploys on $host are paused. $(sed -n 's/^thread  /Debug thread: /p' "$state/paused")"$'\n\n'"The log's end:"$'\n'"$(tail -n 40 "$log")" \
            failed "$problem" \
            --action "retry:signed=Try ''${candidate:0:12} again" --action 'resume:signed=Resume, skipping it' --action 'hold:any=Keep paused' ||
            alert "nixos-conf ''${candidate:0:12} failed on $host" "Paused: $problem" critical
        fi
        return 1
      }

      status() {
        local running lbuild base candidate candidate_path why blocked
        echo "host        $host"
        echo "running     $(nixos-version --configuration-revision 2>/dev/null || echo unknown)"
        if plan; then
          [ -n "$lbuild" ] && echo "local build $lbuild (base ''${base:0:12})"
          echo "next        $candidate $candidate_path"
          [ -n "$blocked" ] && echo "blocked     $blocked"
        else
          [ -n "$lbuild" ] && echo "local build $lbuild"
          echo "next        none: $why"
        fi
        if paused; then sed 's/^/paused      /' "$state/paused"; else echo "paused      no"; fi
        [ -e "$state/waiting" ] && echo "waiting     $(cat "$state/waiting")"
        echo "busy now    $(switch_busy || true)"
        echo
        tail -n 8 "$state/history" 2>/dev/null || true
        echo
        systemctl --user list-timers --no-pager --all nixos-deploy.timer 2>/dev/null || true
      }

      case ''${1:-status} in
        status) status ;;
        plan)
          if plan; then
            echo "would deploy $candidate: $candidate_path"
            [ -z "$blocked" ] || echo "but: $blocked"
          else
            echo "$why"
          fi
          ;;
        apply)
          if [ "''${2:-}" = --force ]; then apply 1; else apply 0; fi
          ;;
        busy)
          if [ "''${2:-}" = --restart ]; then restart_busy || true; else switch_busy || true; fi
          ;;
        pause) pause "''${2:-paused by hand}" ;;
        hold) pause "held by hand (nixos-deploy unhold)" ;;
        drop-local)
          plan || true
          if [ -z "''${lbuild:-}" ]; then say "this host runs no local build"; exit 0; fi
          touch "$state/dropped/$(basename "$(readlink -f /run/current-system)")"
          record "the local build ''${lbuild:0:12} may be replaced by main's build"
          systemctl --user start --no-block nixos-deploy.service
          ;;
        resume | unhold)
          [ -z "$dither_ask" ] || withdraw "resumed on $host by hand"
          rm -f "''${state:?}/paused"
          record "resumed"
          systemctl --user start --no-block nixos-deploy.service
          say "deploys on its next run (nixos-deploy status); nixos-deploy apply --force deploys now"
          ;;
        log)
          shift
          journalctl --user --no-pager --lines 200 -u nixos-deploy.service "$@"
          ;;
        *)
          echo "usage: nixos-deploy [status|plan|apply [--force]|busy [--restart]|pause [reason]|resume|hold|unhold|drop-local|log [-f]]" >&2
          exit 2
          ;;
      esac
    '';
  };
in {
  options.nixos-deploy = {
    ciHost = lib.mkOption {
      type = lib.types.str;
      default = "functor";
      description = ''
        The host that runs nixos-ci (reached as `ssh <ciHost>` from the others). It is also the canary: the other
        hosts only deploy a commit it already runs.
      '';
    };
    checkUnits = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [];
      description = "User units that must still be active after a switch if they were active before it.";
    };
    postSwitch = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [];
      description = ''
        Commands run (as the user) after a switch and after a switch back. Each prints what is wrong, or
        nothing; output or a non-zero exit fails the deploy.
      '';
    };
    liveFiles = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [];
      description = ''
        Paths in nixos-conf that running programs edit in ~/nixos-conf and read from there (the kaomoji list), so a
        local build's changes to them don't hold a deploy.
      '';
    };
    minBatteryPercent = lib.mkOption {
      type = lib.types.nullOr (lib.types.ints.between 0 100);
      default = 40;
      description = ''
        Minimum battery charge (%) required to switch on battery power, or null to require AC power.
        Because nixos-deploy switches to a prebuilt closure from the binary cache (no local compilation),
        switching on a healthy battery is cheap while low-battery switches still wait for AC.
      '';
    };
    alertCommand = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = ''
        A shell command that tells the user something wherever they are, beyond this host's notifications: run as
        `bash -c CMD alert TITLE BODY URGENCY` (urgency low, normal or critical).
      '';
    };
    requireApprovals = lib.mkOption {
      type = lib.types.bool;
      default = dither != null;
      description = ''
        Deploy a commit only when every commit on main between the running one and it is approved (`dither-ask
        verify-range` against /etc/dither-approvals/keys): a merge of a review/ branch you approved, or a bot's commit
        under a standing policy. When main holds others, it asks you whether to deploy them anyway.
      '';
    };
    thread = {
      provider = lib.mkOption {
        type = lib.types.str;
        default = "claudeAgent";
        description = "T3 provider instance for the threads that look into a failed deploy.";
      };
      model = lib.mkOption {
        type = lib.types.str;
        default = "claude-opus-5-5";
        description = "Model for those threads (`t3 thread start` needs one: the nixos-conf project has no default).";
      };
    };
  };

  config = {
    environment.systemPackages = [cli worktreeCli];
    # rebuild (core.rebuild) records local builds here.
    systemd.tmpfiles.rules = ["d /var/lib/nixos-deploy/local-builds 0755 root root -"];

    # On laptops, wake nixos-deploy immediately when AC connects if an update was waiting (e.g. low battery).
    systemd.services.nixos-deploy-ac-wake = {
      description = "Wake nixos-deploy when AC power connects while an update is waiting";
      unitConfig.ConditionPathExists = "/home/${user}/.local/state/nixos-deploy/waiting";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = pkgs.writeShellScript "nixos-deploy-ac-wake" ''
          uid=$(${pkgs.coreutils}/bin/id -u ${user} 2>/dev/null) || exit 0
          [ -S "/run/user/$uid/systemd/private" ] || exit 0
          exec ${pkgs.util-linux}/bin/runuser -u ${user} -- \
            ${pkgs.coreutils}/bin/env "XDG_RUNTIME_DIR=/run/user/$uid" \
            ${pkgs.systemd}/bin/systemctl --user start --no-block nixos-deploy.service
        '';
      };
    };

    services.udev.extraRules = ''
      ACTION=="change", SUBSYSTEM=="power_supply", ATTR{type}=="Mains", ATTR{online}=="1", RUN+="${pkgs.systemd}/bin/systemctl --no-block start nixos-deploy-ac-wake.service"
    '';

    systemd.user.services = {
      nixos-deploy = {
        description = "Deploy the newest commit of nixos-conf that nixos-ci built";
        unitConfig.ConditionUser = user;
        # A switch must not restart (and so kill) the run that started it.
        restartIfChanged = false;
        environment.PATH = lib.mkForce "/run/wrappers/bin:/etc/profiles/per-user/%u/bin:/run/current-system/sw/bin:%h/.nix-profile/bin";
        serviceConfig = {
          Type = "oneshot";
          ExecStart = "${lib.getExe cli} apply";
          Nice = 5;
        };
      };
      # Marks the session idle after 15 minutes without input, for the restart gate (`nixos-deploy busy --restart`).
      nixos-deploy-idle = {
        description = "Tell nixos-deploy when this session has been idle for 15 minutes";
        unitConfig.ConditionUser = user;
        partOf = ["graphical-session.target"];
        after = ["graphical-session.target"];
        wantedBy = ["graphical-session.target"];
        serviceConfig = {
          ExecStartPre = [
            "${pkgs.coreutils}/bin/mkdir -p %t/nixos-deploy"
            "${pkgs.coreutils}/bin/rm -f %t/nixos-deploy/idle"
          ];
          ExecStart = lib.escapeShellArgs [
            "${pkgs.swayidle}/bin/swayidle"
            "timeout"
            "900"
            "${pkgs.coreutils}/bin/touch %t/nixos-deploy/idle"
            "resume"
            "${pkgs.coreutils}/bin/rm -f %t/nixos-deploy/idle"
          ];
          Restart = "on-failure";
        };
      };
    };

    systemd.user.paths.nixos-deploy = lib.mkIf onCiHost {
      description = "Trigger nixos-deploy on the CI host once nixos-ci finishes building main";
      unitConfig.ConditionUser = user;
      wantedBy = ["paths.target"];
      pathConfig = {
        PathChanged = "/var/lib/nixos-ci/main-ready";
        Unit = "nixos-deploy.service";
      };
    };

    systemd.user.timers.nixos-deploy = {
      unitConfig.ConditionUser = user;
      wantedBy = ["timers.target"];
      timerConfig = {
        OnBootSec = "2min";
        OnUnitActiveSec = "5min";
      };
    };
  };
}

# hetzner-backup: nightly, encrypted, off-site backups of ZFS snapshots (zpool/safe/home) to a Hetzner Storage Box
# over SFTP (port 23) using restic.
#
# - Why restic on a ZFS snapshot: Hetzner Storage Box speaks SFTP/Borg/Restic (not native `zfs recv`), while sanoid
#   already takes atomic ZFS snapshots of zpool/safe/home. Reading the latest `/home/.zfs/snapshot/autosnap_*` gives a
#   crash-consistent point-in-time view (no torn SQLite databases) plus client-side encryption, deduplication,
#   single-file restore, and cache/build exclusions.
# - Stable parent matching without root or bind mounts: restic runs from inside the snapshot directory (`cd "$snap" &&
#   restic backup --group-by host,tags --ignore-inode .`). Relative `.` stores clean `/`-rooted paths inside the
#   snapshot; `--ignore-inode` handles ZFS's per-snapshot `st_dev` change without re-reading unchanged files;
#   `--group-by host,tags` keeps parent lookup and `forget --prune` grouped across changing snapshot directory names.
# - Config & secrets live in ~/.config/hetzner-backup (mode 0700, never in the Nix store):
#     config.env         HETZNER_USER, HETZNER_HOST, HETZNER_PORT (23), HETZNER_PATH (restic)
#     id_ed25519(.pub)   dedicated backup SSH key
#     known_hosts        pinned Storage Box SSH host key
#     restic-password    repository encryption password (mode 0600 — keep an offline copy!)
#     excludes           optional extra exclude lines (leading `/` anchors to the user's home root)
# - Unconfigured hosts stay quiet: until `hetzner-backup init <uXXXXXX>` is run, the timers exit 0 without alerting.
#
#   hetzner-backup init <uXXXXXX> [PATH]   generate SSH key + password, write config.env, init repo if SSH works
#   hetzner-backup install-key             push id_ed25519.pub to the Storage Box (port 23) and init the repo
#   hetzner-backup status                  config, latest ZFS snapshot, restic snapshots, timers
#   hetzner-backup run                     back up latest ZFS snapshot, prune, check metadata (weekly 1% data check)
#   hetzner-backup dry-run                 preview what `run` would back up (or print snapshot + excludes if uninit)
#   hetzner-backup check                   alert if the newest backup is over 48 hours old
#   hetzner-backup restic ARGS...          run restic with this repository, password and SFTP args
#   hetzner-backup log [-f]                the units' journal
#
# Restore (onto this host or any Linux machine with restic + ssh):
#   hetzner-backup restic snapshots
#   hetzner-backup restic restore latest --target /tmp/restore --include /Documents/foo
#   Without this host: copy `restic-password` and set
#     RESTIC_REPOSITORY="sftp://<user>@<user>.your-storagebox.de:23/restic"
#     restic restore latest --target /tmp/restore
_: {
  config,
  lib,
  pkgs,
  ...
}: let
  user = "zyansheep";
  hostName = config.networking.hostName;
  dither = config.dither-approvals or null;

  # Default exclusions. Lines starting with `/` are anchored to the ZFS snapshot's user home root at runtime;
  # other lines are passed straight to restic as glob patterns. `--exclude-caches` also skips any directory with a
  # valid `CACHEDIR.TAG` file (including Cargo `target/` directories).
  defaultExcludes = pkgs.writeText "hetzner-backup-excludes" ''
    # Caches and trash
    /.cache
    /.local/share/Trash

    # Service caches / rebuildable runtime pools (not primary user data)
    /.local/share/dither-chat/media-cache
    /.local/share/dither-chat/backups
    /.local/share/dither-chat/traces
    /.local/share/dither-lab
    /.local/share/dither-deploy
    /.local/share/jev
    /.local/share/containers
    /.local/share/flatpak
    /.local/share/Steam
    /.local/share/baloo
    /.local/share/pnpm
    /.local/share/uv

    # Toolchain & package caches (credentials stay outside these paths)
    /.cargo/registry
    /.cargo/git
    /.rustup
    /.npm
    /.bun/install/cache
    /.gradle/caches
    /.gradle/wrapper
    /.gradle/daemon
    /go/pkg/mod
    /.elan/toolchains
    /.m2/repository
    /.pytensor

    # Project-local build & dependency trees
    **/node_modules
    **/.venv
    **/venv
    **/__pycache__
    **/.pytest_cache
    **/.mypy_cache
    **/.ruff_cache
    **/.gradle
    **/.next
    **/.turbo
    **/.parcel-cache
    **/.vite
    **/.svelte-kit
    **/.nuxt

    # Browser & Electron HTTP/GPU caches inside profiles
    **/Cache
    **/Code Cache
    **/GPUCache
    **/DawnGraphiteCache
    **/DawnWebGPUCache
    **/Service Worker/CacheStorage
  '';

  cli = pkgs.writeShellApplication {
    name = "hetzner-backup";
    runtimeInputs =
      (with pkgs; [
        coreutils
        gnugrep
        jq
        libnotify
        openssh
        restic
        systemd
        util-linux
      ])
      ++ lib.optional (dither != null) dither.package;
    text = ''
      cfg_dir=''${HETZNER_BACKUP_CONFIG_DIR:-$HOME/.config/hetzner-backup}
      runtime=''${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/hetzner-backup
      cfg_file=$cfg_dir/config.env
      key_file=$cfg_dir/id_ed25519
      known_hosts=$cfg_dir/known_hosts
      pw_file=$cfg_dir/restic-password
      user_excludes=$cfg_dir/excludes
      default_excludes=${defaultExcludes}
      snap_root=''${HETZNER_BACKUP_SNAP_ROOT:-/home/.zfs/snapshot}
      user_name=''${USER:-${user}}
      host_name=${hostName}
      max_age_hours=48

      export RESTIC_PASSWORD_FILE=$pw_file
      if [ -d "/media/scratch/$user_name/cache" ]; then
        export RESTIC_CACHE_DIR="/media/scratch/$user_name/cache/restic-hetzner"
      else
        export RESTIC_CACHE_DIR="''${XDG_CACHE_HOME:-$HOME/.cache}/restic-hetzner"
      fi
      export RESTIC_PROGRESS_FPS=0.016

      say() { echo "hetzner-backup: $*" >&2; }

      notify() {
        local urgency=$1 title=$2 body=$3
        local body_file
        body_file=$(mktemp)
        printf '%s\n' "$body" >"$body_file"
        if command -v dither-ask >/dev/null 2>&1; then
          if dither-ask alert --title "$title" --body-file "$body_file" --urgency "$urgency" >/dev/null 2>&1; then
            rm -f "$body_file"
            return 0
          fi
        fi
        rm -f "$body_file"
        logger -t hetzner-backup "$title: $body" || true
        notify-send --urgency critical --app-name "hetzner backup" "$title" "$body" 2>/dev/null || true
      }

      is_configured() {
        [ -s "$cfg_file" ]
      }

      load_config() {
        if ! is_configured; then
          say "not configured yet ($cfg_file missing); run: hetzner-backup init <uXXXXXX>"
          return 1
        fi
        # shellcheck disable=SC1090
        source "$cfg_file"
        : "''${HETZNER_USER:?HETZNER_USER missing in $cfg_file}"
        : "''${HETZNER_HOST:=''${HETZNER_USER}.your-storagebox.de}"
        : "''${HETZNER_PORT:=23}"
        : "''${HETZNER_PATH:=restic}"
        export RESTIC_REPOSITORY="sftp://''${HETZNER_USER}@''${HETZNER_HOST}:''${HETZNER_PORT}/''${HETZNER_PATH}"
      }

      run_restic() {
        load_config || return 1
        [ -s "$pw_file" ] || { say "$pw_file is missing; restore it from your offline copy"; return 1; }
        [ -s "$key_file" ] || { say "$key_file is missing; run hetzner-backup init"; return 1; }
        local sftp_args
        sftp_args="-i $key_file -o UserKnownHostsFile=$known_hosts -o StrictHostKeyChecking=yes -o BatchMode=yes -o ConnectTimeout=30 -o ServerAliveInterval=30 -o ServerAliveCountMax=6"
        restic -o "sftp.args=$sftp_args" "$@"
      }

      latest_snapshot_dir() {
        [ -d "$snap_root" ] || { say "$snap_root does not exist (is ZFS mounted?)"; return 1; }
        local latest=""
        local entry
        while IFS= read -r entry; do
          latest=$entry
        done < <(
          find "$snap_root" -mindepth 1 -maxdepth 1 -type d -name 'autosnap_*' -printf '%f\n' 2>/dev/null | sort
        )
        if [ -z "$latest" ]; then
          say "no autosnap_* ZFS snapshots found under $snap_root"
          return 1
        fi
        local target="$snap_root/$latest/$user_name"
        [ -d "$target" ] || { say "snapshot directory $target is missing"; return 1; }
        printf '%s\n' "$target"
      }

      render_excludes() {
        local snap_dir=$1 out_file=$2
        : >"$out_file"
        local src line
        for src in "$default_excludes" "$user_excludes"; do
          [ -f "$src" ] || continue
          while IFS= read -r line || [ -n "$line" ]; do
            case "$line" in
              ""|\#*) continue ;;
              /*) printf '%s%s\n' "$snap_dir" "$line" >>"$out_file" ;;
              *) printf '%s\n' "$line" >>"$out_file" ;;
            esac
          done <"$src"
        done
      }

      init_repo_if_needed() {
        if run_restic snapshots --latest 1 >/dev/null 2>&1; then
          say "restic repository already initialized at $RESTIC_REPOSITORY"
          return 0
        fi
        say "initializing restic repository at $RESTIC_REPOSITORY"
        run_restic init
      }

      cmd_init() {
        local sb_user=''${1:-}
        local sb_path=''${2:-restic}
        if [ -z "$sb_user" ]; then
          echo "usage: hetzner-backup init <uXXXXXX> [repo-path]" >&2
          exit 2
        fi
        local sb_host="''${sb_user}.your-storagebox.de"
        umask 077
        mkdir -p "$cfg_dir"
        chmod 700 "$cfg_dir"

        if [ ! -f "$key_file" ]; then
          ssh-keygen -t ed25519 -N "" -C "hetzner-backup@$host_name" -f "$key_file" >/dev/null
          say "generated dedicated SSH key: $key_file"
        fi
        if [ ! -s "$pw_file" ]; then
          head -c 32 /dev/urandom | base64 -w0 >"$pw_file.tmp"
          mv "$pw_file.tmp" "$pw_file"
          say "generated restic password in $pw_file — save an offline copy!"
        fi

        cat >"$cfg_file.tmp" <<EOF
      HETZNER_USER=$sb_user
      HETZNER_HOST=$sb_host
      HETZNER_PORT=23
      HETZNER_PATH=$sb_path
      EOF
        mv "$cfg_file.tmp" "$cfg_file"

        say "scanning SSH host key for $sb_host:23"
        if ssh-keyscan -p 23 -t ed25519,rsa "$sb_host" >"$known_hosts.tmp" 2>/dev/null && [ -s "$known_hosts.tmp" ]; then
          mv "$known_hosts.tmp" "$known_hosts"
        else
          rm -f "$known_hosts.tmp"
          say "warning: could not reach $sb_host:23 yet; re-run hetzner-backup init $sb_user once the Storage Box is active"
        fi

        echo ""
        echo "Public key ($key_file.pub):"
        cat "$key_file.pub"
        echo ""
        echo "Next step: add this SSH key in Hetzner Console (Storage Box -> SSH support + External reachability), OR run:"
        echo "  hetzner-backup install-key"
        echo ""

        if [ -s "$known_hosts" ] && ssh -i "$key_file" -p 23 -o UserKnownHostsFile="$known_hosts" -o StrictHostKeyChecking=yes -o BatchMode=yes -o ConnectTimeout=10 "$sb_user@$sb_host" "ls" >/dev/null 2>&1; then
          init_repo_if_needed
        else
          say "SSH key not accepted yet; once added, run 'hetzner-backup install-key' or 'hetzner-backup run'"
        fi
      }

      cmd_install_key() {
        load_config || exit 1
        [ -s "$key_file.pub" ] || { say "$key_file.pub missing; run hetzner-backup init first"; exit 1; }
        if [ ! -s "$known_hosts" ]; then
          ssh-keyscan -p "$HETZNER_PORT" -t ed25519,rsa "$HETZNER_HOST" >"$known_hosts"
        fi
        say "uploading $key_file.pub to $HETZNER_USER@$HETZNER_HOST:$HETZNER_PORT (enter your Storage Box password when prompted)"
        ssh -p "$HETZNER_PORT" -o UserKnownHostsFile="$known_hosts" -o StrictHostKeyChecking=yes \
          "$HETZNER_USER@$HETZNER_HOST" install-ssh-key <"$key_file.pub"
        init_repo_if_needed
      }

      cmd_run() {
        if ! is_configured; then
          say "not configured yet ($cfg_file missing); skipping scheduled run"
          exit 0
        fi
        load_config
        mkdir -p "$runtime"
        chmod 700 "$runtime"
        exec 9>"$runtime/lock"
        flock -n 9 || { say "another run holds $runtime/lock"; exit 1; }

        local snap_dir excl_file
        snap_dir=$(latest_snapshot_dir)
        excl_file=$(mktemp "$runtime/excludes.XXXXXX")
        # shellcheck disable=SC2064
        trap "rm -f $(printf '%q' "$excl_file")" EXIT
        render_excludes "$snap_dir" "$excl_file"

        init_repo_if_needed

        say "backing up $snap_dir to $RESTIC_REPOSITORY"
        (
          cd "$snap_dir"
          run_restic backup \
            --host "$host_name" \
            --tag zfs-home \
            --group-by host,tags \
            --ignore-inode \
            --one-file-system \
            --exclude-caches \
            --exclude-file "$excl_file" \
            .
        )

        run_restic forget \
          --host "$host_name" \
          --tag zfs-home \
          --group-by host,tags \
          --prune \
          --keep-daily 14 \
          --keep-weekly 8 \
          --keep-monthly 12 \
          --keep-yearly 2

        if [ "$(date +%u)" = "7" ]; then
          run_restic check --read-data-subset=1%
        else
          run_restic check
        fi
        say "done"
      }

      cmd_dry_run() {
        local snap_dir excl_file
        snap_dir=$(latest_snapshot_dir)
        mkdir -p "$runtime"
        excl_file=$(mktemp "$runtime/excludes.XXXXXX")
        # shellcheck disable=SC2064
        trap "rm -f $(printf '%q' "$excl_file")" EXIT
        render_excludes "$snap_dir" "$excl_file"

        if ! is_configured; then
          echo "Latest ZFS snapshot: $snap_dir"
          echo "Not configured yet ($cfg_file missing). Rendered excludes ($excl_file):"
          cat "$excl_file"
          return 0
        fi
        (
          cd "$snap_dir"
          run_restic backup \
            --dry-run \
            --host "$host_name" \
            --tag zfs-home \
            --group-by host,tags \
            --ignore-inode \
            --one-file-system \
            --exclude-caches \
            --exclude-file "$excl_file" \
            .
        )
      }

      newest_age_hours() {
        local t
        t=$(run_restic snapshots --host "$host_name" --tag zfs-home --latest 1 --json | jq -r 'max_by(.time) | .time // empty')
        [ -n "$t" ] || { echo none; return; }
        echo $(( ($(date +%s) - $(date -d "$t" +%s)) / 3600 ))
      }

      cmd_check() {
        if ! is_configured; then
          say "not configured yet; skipping freshness check"
          exit 0
        fi
        local age
        if ! age=$(newest_age_hours); then
          notify high "$host_name: Hetzner backup repo unreadable" \
            "restic snapshots failed on $host_name. Run: hetzner-backup status"
          exit 1
        fi
        if [ "$age" = none ] || [ "$age" -ge "$max_age_hours" ]; then
          notify high "$host_name: Hetzner backup is stale" \
            "Newest ZFS home backup on $host_name is ''${age} hours old (limit $max_age_hours). Check: hetzner-backup status / hetzner-backup log"
          exit 1
        fi
        say "newest backup is $age hours old"
      }

      cmd_alert_failed() {
        notify high "$host_name: Hetzner backup failed" \
          "$(journalctl --user --no-pager -o cat -n 25 -u hetzner-backup.service 2>/dev/null || echo 'no journal')"
      }

      cmd_status() {
        echo "host: $host_name"
        echo "latest ZFS snapshot: $(latest_snapshot_dir 2>/dev/null || echo 'none')"
        if ! is_configured; then
          echo "configured: no ($cfg_file missing — run: hetzner-backup init <uXXXXXX>)"
        else
          load_config
          echo "repository: $RESTIC_REPOSITORY"
          run_restic snapshots --host "$host_name" --tag zfs-home --compact || true
          echo "newest: $(newest_age_hours 2>/dev/null || echo '?') hours old"
        fi
        systemctl --user list-timers --no-pager --all hetzner-backup.timer hetzner-backup-check.timer 2>/dev/null || true
      }

      case ''${1:-status} in
        init)
          shift
          cmd_init "$@"
          ;;
        install-key) cmd_install_key ;;
        run) cmd_run ;;
        dry-run) cmd_dry_run ;;
        check) cmd_check ;;
        alert-failed) cmd_alert_failed ;;
        status) cmd_status ;;
        restic)
          shift
          run_restic "$@"
          ;;
        log)
          shift
          journalctl --user --no-pager -n 200 -u hetzner-backup.service -u hetzner-backup-check.service -u hetzner-backup-failed.service "$@"
          ;;
        *)
          echo "usage: hetzner-backup [init <uXXXXXX> [PATH]|install-key|status|run|dry-run|check|restic ARGS...|log [-f]]" >&2
          exit 2
          ;;
      esac
    '';
  };

  oneshot = description: args: {
    inherit description;
    unitConfig.ConditionUser = user;
    # A switch must not restart (and so kill) a backup upload in progress.
    restartIfChanged = false;
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${lib.getExe cli} ${args}";
      Nice = 10;
      IOSchedulingClass = "idle";
    };
  };

  timer = calendar: {
    unitConfig.ConditionUser = user;
    wantedBy = ["timers.target"];
    timerConfig = {
      OnCalendar = calendar;
      Persistent = true;
      RandomizedDelaySec = "15min";
    };
  };
in {
  environment.systemPackages = [cli];

  systemd.user.services = {
    hetzner-backup =
      lib.recursiveUpdate (oneshot "Back up latest ZFS home snapshot to Hetzner Storage Box via restic" "run")
      {
        onFailure = ["hetzner-backup-failed.service"];
        serviceConfig.TimeoutStartSec = "12h";
      };
    hetzner-backup-failed = oneshot "Alert that the Hetzner ZFS backup failed" "alert-failed";
    hetzner-backup-check = oneshot "Alert when the newest Hetzner ZFS backup is over 2 days old" "check";
  };

  systemd.user.timers = {
    # 04:15 local: after sanoid's midnight snapshot and sguru-backup (03:30).
    hetzner-backup = timer "*-*-* 04:15:00";
    hetzner-backup-check = timer "*-*-* 12:30:00";
  };
}

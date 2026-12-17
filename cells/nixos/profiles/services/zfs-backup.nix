# zfs-backup: nightly, encrypted, off-site backups of ZFS snapshots (home and SQLite) using restic.
#
# - Backend-agnostic: point ~/.config/zfs-backup/config.env at any restic repository (SFTP, S3, B2, R2, rclone,
#   or another SSH/Storage Box target) and switch providers anytime without changing NixOS config or CLI commands.
# - Atomic ZFS snapshots: reads the latest `/home/.zfs/snapshot/autosnap_*/<user>` taken by sanoid so live SQLite
#   databases are captured at a single consistent point in time.
# - Stable parent matching without root or bind mounts: restic runs from inside the snapshot directory (`cd "$snap" &&
#   restic backup --group-by host,tags --ignore-inode .`). Relative `.` stores clean `/`-rooted paths inside the
#   snapshot; `--ignore-inode` handles ZFS's per-snapshot `st_dev` change without re-reading unchanged files;
#   `--group-by host,tags` keeps parent lookup and `forget --prune` grouped across changing snapshot directory names.
# - Config & secrets live in ~/.config/zfs-backup (mode 0700, never in the Nix store):
#     config.env         RESTIC_REPOSITORY plus any backend vars (SFTP_*, AWS_*, B2_*, etc.)
#     restic-password    repository encryption password (mode 0600 — keep an offline copy!)
#     id_ed25519(.pub)   dedicated SSH key (used automatically for sftp: repositories)
#     known_hosts        pinned SSH host key (for sftp: repositories)
#     excludes           optional extra exclude lines (leading `/` anchors to the user's home root)
# - Unconfigured hosts stay quiet: until `zfs-backup init` or `zfs-backup init-sftp` is run, timers exit 0 silently.
#
#   zfs-backup init-sftp <user>@<host>[:port] [path]   configure an SFTP repo, SSH key, host key, and password
#   zfs-backup init <restic-repo-url>                  configure any non-SFTP restic backend (s3:, b2:, rclone:, ...)
#   zfs-backup install-key                             push id_ed25519.pub to the configured SFTP host & init repo
#   zfs-backup status                                  config, latest ZFS snapshot, restic snapshots, timers
#   zfs-backup run                                     back up latest ZFS snapshot, prune, check (weekly 1% data check)
#   zfs-backup dry-run                                 preview what `run` would back up (or print excludes if uninit)
#   zfs-backup check                                   alert if the newest backup is over 48 hours old
#   zfs-backup restic ARGS...                          run restic with this repository, password and transport args
#   zfs-backup log [-f]                                the units' journal
#
# Restore (onto this host or any Linux machine with restic):
#   zfs-backup restic snapshots
#   zfs-backup restic restore latest --tag zfs-home --target /tmp/restore --include /Documents/foo
#   Without this host: copy `restic-password`, export `RESTIC_REPOSITORY` from `config.env`, and run `restic restore`.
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
  defaultExcludes = pkgs.writeText "zfs-backup-excludes" ''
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
    name = "zfs-backup";
    runtimeInputs =
      (with pkgs; [
        coreutils
        findutils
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
      cfg_dir=''${ZFS_BACKUP_CONFIG_DIR:-$HOME/.config/zfs-backup}
      runtime=''${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/zfs-backup
      cfg_file=$cfg_dir/config.env
      key_file=$cfg_dir/id_ed25519
      known_hosts=$cfg_dir/known_hosts
      pw_file=$cfg_dir/restic-password
      user_excludes=$cfg_dir/excludes
      default_excludes=${defaultExcludes}
      snap_root=''${ZFS_BACKUP_SNAP_ROOT:-/home/.zfs/snapshot}
      sql_root=''${ZFS_BACKUP_SQLITE_SNAP_ROOT:-/media/sqlite/.zfs/snapshot}
      user_name=''${USER:-${user}}
      host_name=${hostName}
      max_age_hours=48

      export RESTIC_PASSWORD_FILE=$pw_file
      if [ -d "/media/scratch/$user_name/cache" ]; then
        export RESTIC_CACHE_DIR="/media/scratch/$user_name/cache/restic-zfs-backup"
      else
        export RESTIC_CACHE_DIR="''${XDG_CACHE_HOME:-$HOME/.cache}/restic-zfs-backup"
      fi
      export RESTIC_PROGRESS_FPS=0.016

      say() { echo "zfs-backup: $*" >&2; }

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
        logger -t zfs-backup "$title: $body" || true
        notify-send --urgency critical --app-name "zfs backup" "$title" "$body" 2>/dev/null || true
      }

      is_configured() {
        [ -s "$cfg_file" ]
      }

      load_config() {
        if ! is_configured; then
          say "not configured yet ($cfg_file missing); run: zfs-backup init-sftp <user>@<host>[:port] [path]  or  zfs-backup init <repo-url>"
          return 1
        fi
        set -a
        # shellcheck disable=SC1090
        source "$cfg_file"
        set +a
        : "''${RESTIC_REPOSITORY:?RESTIC_REPOSITORY missing in $cfg_file}"
      }

      run_restic() {
        load_config || return 1
        [ -s "$pw_file" ] || { say "$pw_file is missing; restore it from your offline copy"; return 1; }
        if [[ "$RESTIC_REPOSITORY" == sftp:* ]]; then
          local sftp_args=''${RESTIC_SFTP_ARGS:-}
          if [ -z "$sftp_args" ]; then
            [ -s "$key_file" ] || { say "$key_file is missing; run zfs-backup init-sftp"; return 1; }
            sftp_args="-i $key_file -o UserKnownHostsFile=$known_hosts -o StrictHostKeyChecking=yes -o BatchMode=yes -o ConnectTimeout=30 -o ServerAliveInterval=30 -o ServerAliveCountMax=6"
          fi
          restic -o "sftp.args=$sftp_args" "$@"
        else
          restic "$@"
        fi
      }

      latest_snapshot_dir() {
        local snap_root=$1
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

      ensure_password() {
        umask 077
        mkdir -p "$cfg_dir"
        chmod 700 "$cfg_dir"
        if [ ! -s "$pw_file" ]; then
          head -c 32 /dev/urandom | base64 -w0 >"$pw_file.tmp"
          mv "$pw_file.tmp" "$pw_file"
          say "generated restic password in $pw_file — save an offline copy!"
        fi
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
        local repo=''${1:-}
        if [ -z "$repo" ]; then
          echo "usage: zfs-backup init <restic-repo-url>" >&2
          echo "       zfs-backup init-sftp <user>@<host>[:port] [path]" >&2
          exit 2
        fi
        ensure_password
        cat >"$cfg_file.tmp" <<EOF
      RESTIC_REPOSITORY=$repo
      # Add any backend credentials below (e.g. AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / B2_ACCOUNT_ID / B2_ACCOUNT_KEY).
      EOF
        mv "$cfg_file.tmp" "$cfg_file"
        say "wrote $cfg_file"
        if init_repo_if_needed; then
          say "ready"
        else
          say "add backend credentials to $cfg_file, then run 'zfs-backup restic init' or 'zfs-backup run'"
        fi
      }

      cmd_init_sftp() {
        local spec=''${1:-}
        local repo_path=''${2:-restic}
        if [ -z "$spec" ] || [[ "$spec" != *@* ]]; then
          echo "usage: zfs-backup init-sftp <user>@<host>[:port] [path]" >&2
          echo "  e.g. zfs-backup init-sftp u123456@u123456.your-storagebox.de:23 restic" >&2
          exit 2
        fi
        local sftp_user=''${spec%%@*}
        local hostport=''${spec#*@}
        local sftp_host=$hostport
        local sftp_port=22
        if [[ "$hostport" == *:* ]]; then
          sftp_host=''${hostport%:*}
          sftp_port=''${hostport##*:}
        fi
        repo_path=''${repo_path#/}

        ensure_password
        if [ ! -f "$key_file" ]; then
          ssh-keygen -t ed25519 -N "" -C "zfs-backup@$host_name" -f "$key_file" >/dev/null
          say "generated dedicated SSH key: $key_file"
        fi

        cat >"$cfg_file.tmp" <<EOF
      SFTP_USER=$sftp_user
      SFTP_HOST=$sftp_host
      SFTP_PORT=$sftp_port
      SFTP_PATH=$repo_path
      RESTIC_REPOSITORY=sftp://''${sftp_user}@''${sftp_host}:''${sftp_port}/''${repo_path}
      EOF
        mv "$cfg_file.tmp" "$cfg_file"

        say "scanning SSH host key for $sftp_host:$sftp_port"
        if ssh-keyscan -p "$sftp_port" -t ed25519,rsa "$sftp_host" >"$known_hosts.tmp" 2>/dev/null && [ -s "$known_hosts.tmp" ]; then
          mv "$known_hosts.tmp" "$known_hosts"
        else
          rm -f "$known_hosts.tmp"
          say "warning: could not reach $sftp_host:$sftp_port yet; re-run init-sftp once the target is reachable"
        fi

        echo ""
        echo "Public key ($key_file.pub):"
        cat "$key_file.pub"
        echo ""
        echo "Next step: add this SSH key on your remote host, OR run:"
        echo "  zfs-backup install-key"
        echo ""

        if [ -s "$known_hosts" ] && ssh -i "$key_file" -p "$sftp_port" -o UserKnownHostsFile="$known_hosts" -o StrictHostKeyChecking=yes -o BatchMode=yes -o ConnectTimeout=10 "$sftp_user@$sftp_host" "ls" >/dev/null 2>&1; then
          init_repo_if_needed
        else
          say "SSH key not accepted yet; once installed, run 'zfs-backup install-key' or 'zfs-backup run'"
        fi
      }

      cmd_install_key() {
        load_config || exit 1
        : "''${SFTP_USER:?SFTP_USER missing in $cfg_file (configured for non-SFTP backend?)}"
        : "''${SFTP_HOST:?SFTP_HOST missing in $cfg_file}"
        local sftp_port=''${SFTP_PORT:-22}
        [ -s "$key_file.pub" ] || { say "$key_file.pub missing; run zfs-backup init-sftp first"; exit 1; }
        if [ ! -s "$known_hosts" ]; then
          ssh-keyscan -p "$sftp_port" -t ed25519,rsa "$SFTP_HOST" >"$known_hosts"
        fi
        say "uploading $key_file.pub to $SFTP_USER@$SFTP_HOST:$sftp_port"
        if [ -n "''${SFTP_KEY_INSTALL_CMD:-}" ]; then
          ssh -p "$sftp_port" -o UserKnownHostsFile="$known_hosts" -o StrictHostKeyChecking=yes \
            "$SFTP_USER@$SFTP_HOST" "$SFTP_KEY_INSTALL_CMD" <"$key_file.pub"
        elif [[ "$SFTP_HOST" == *.your-storagebox.de ]]; then
          ssh -p "$sftp_port" -o UserKnownHostsFile="$known_hosts" -o StrictHostKeyChecking=yes \
            "$SFTP_USER@$SFTP_HOST" install-ssh-key <"$key_file.pub"
        else
          ssh-copy-id -i "$key_file.pub" -p "$sftp_port" -o UserKnownHostsFile="$known_hosts" -o StrictHostKeyChecking=yes \
            "$SFTP_USER@$SFTP_HOST"
        fi
        init_repo_if_needed
      }

      # On rollout, Sanoid may not have run yet. Never excuse a missing
      # mount, a populated store or a missing snapshot after the first one.
      sqlite_pending() {
        local dir=/media/sqlite/$user_name
        [ "$sql_root" = /media/sqlite/.zfs/snapshot ] && [ -d "$sql_root" ] && [ -d "$dir" ] &&
          [ -z "$(find "$dir" -mindepth 1 -print -quit)" ] &&
          [ -z "$(find "$sql_root" -mindepth 1 -name 'autosnap_*' -print -quit)" ]
      }

      backup_snapshot() {
        local tag=$1 snap_dir=$2
        shift 2
        local -a filters=()
        if [ "$tag" = zfs-home ]; then
          render_excludes "$snap_dir" "$excl_file"
          filters=(--exclude-caches --exclude-file "$excl_file")
        fi
        say "backing up $snap_dir as $tag"
        (
          cd "$snap_dir"
          run_restic backup "$@" --host "$host_name" --tag "$tag" \
            --group-by host,tags --ignore-inode --one-file-system "''${filters[@]}" .
        )
      }

      cmd_run() {
        local mode=$1 home_dir sqlite_dir excl_file tag
        if [ "$mode" = run ] && ! is_configured; then
          say "not configured yet ($cfg_file missing); skipping scheduled run"
          exit 0
        fi
        mkdir -p "$runtime"
        chmod 700 "$runtime"
        exec 9>"$runtime/lock"
        flock -n 9 || { say "another run holds $runtime/lock"; exit 1; }
        home_dir=$(latest_snapshot_dir "$snap_root")
        excl_file=$(mktemp "$runtime/excludes.XXXXXX")
        # shellcheck disable=SC2064
        trap "rm -f $(printf '%q' "$excl_file")" EXIT

        if ! is_configured; then
          echo "Home snapshot: $home_dir"
          echo "SQLite snapshot: $(latest_snapshot_dir "$sql_root" || echo none)"
          render_excludes "$home_dir" "$excl_file"
          cat "$excl_file"
          return 0
        fi
        load_config
        local -a flags=()
        if [ "$mode" = dry-run ]; then
          flags=(--dry-run)
        else
          init_repo_if_needed
        fi
        # Keep home protected even if the other dataset is unavailable.
        backup_snapshot zfs-home "$home_dir" "''${flags[@]}"
        if sqlite_pending; then
          say "empty SQLite dataset awaiting its first snapshot"
        else
          sqlite_dir="$sql_root/$(basename "$(dirname "$home_dir")")/$user_name"
          [ -d "$sqlite_dir" ] || { say "missing matching SQLite snapshot: $sqlite_dir"; exit 1; }
          backup_snapshot zfs-sqlite "$sqlite_dir" "''${flags[@]}"
        fi
        if [ "$mode" = dry-run ]; then return 0; fi
        for tag in zfs-home zfs-sqlite; do
          run_restic forget --host "$host_name" --tag "$tag" --group-by host,tags \
            --keep-daily 14 --keep-weekly 8 --keep-monthly 12 --keep-yearly 2
        done
        run_restic prune

        if [ "$(date +%u)" = "7" ]; then
          run_restic check --read-data-subset=1%
        else
          run_restic check
        fi
        say "done"
      }

      newest_age_hours() {
        local tag=$1 t
        t=$(run_restic snapshots --host "$host_name" --tag "$tag" --latest 1 --json | jq -r 'max_by(.time) | .time // empty') || return 1
        [ -n "$t" ] || { echo none; return; }
        echo $(( ($(date +%s) - $(date -d "$t" +%s)) / 3600 ))
      }

      cmd_check() {
        if ! is_configured; then
          say "not configured yet; skipping freshness check"
          exit 0
        fi
        local age tag
        for tag in zfs-home zfs-sqlite; do
          if [ "$tag" = zfs-sqlite ] && sqlite_pending; then continue; fi
          if ! age=$(newest_age_hours "$tag"); then
            notify high "$host_name: ZFS backup repo unreadable" \
              "restic snapshots failed for $tag. Run: zfs-backup status"
            exit 1
          fi
          if [ "$age" = none ] || [ "$age" -ge "$max_age_hours" ]; then
            notify high "$host_name: ZFS backup is stale" \
              "Newest $tag backup is ''${age} hours old (limit $max_age_hours). Check: zfs-backup status / zfs-backup log"
            exit 1
          fi
          say "newest $tag backup is $age hours old"
        done
      }

      cmd_alert_failed() {
        notify high "$host_name: ZFS backup failed" \
          "$(journalctl --user --no-pager -o cat -n 25 -u zfs-backup.service 2>/dev/null || echo 'no journal')"
      }

      cmd_status() {
        echo "host: $host_name"
        echo "latest home snapshot: $(latest_snapshot_dir "$snap_root" 2>/dev/null || echo none)"
        echo "latest SQLite snapshot: $(latest_snapshot_dir "$sql_root" 2>/dev/null || echo none)"
        if ! is_configured; then
          echo "configured: no ($cfg_file missing — run: zfs-backup init-sftp <user>@<host>[:port] [path])"
        else
          load_config
          echo "repository: $RESTIC_REPOSITORY"
          local tag
          for tag in zfs-home zfs-sqlite; do
            run_restic snapshots --host "$host_name" --tag "$tag" --compact || true
            echo "newest $tag: $(newest_age_hours "$tag" 2>/dev/null || echo '?') hours old"
          done
        fi
        systemctl --user list-timers --no-pager --all zfs-backup.timer zfs-backup-check.timer 2>/dev/null || true
      }

      case ''${1:-status} in
        init)
          shift
          cmd_init "$@"
          ;;
        init-sftp)
          shift
          cmd_init_sftp "$@"
          ;;
        install-key) cmd_install_key ;;
        run|dry-run) cmd_run "$1" ;;
        check) cmd_check ;;
        alert-failed) cmd_alert_failed ;;
        status) cmd_status ;;
        restic)
          shift
          run_restic "$@"
          ;;
        log)
          shift
          journalctl --user --no-pager -n 200 -u zfs-backup.service -u zfs-backup-check.service -u zfs-backup-failed.service "$@"
          ;;
        *)
          echo "usage: zfs-backup [init <repo-url>|init-sftp <user>@<host>[:port] [path]|install-key|status|run|dry-run|check|restic ARGS...|log [-f]]" >&2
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
  imports = [(import ./zfs-sqlite.nix {inherit user;})];
  environment.systemPackages = [cli];

  systemd.user.services = {
    zfs-backup =
      lib.recursiveUpdate (oneshot "Back up home and SQLite snapshots to off-site restic repo" "run")
      {
        onFailure = ["zfs-backup-failed.service"];
        serviceConfig.TimeoutStartSec = "12h";
      };
    zfs-backup-failed = oneshot "Alert that the off-site ZFS backup failed" "alert-failed";
    zfs-backup-check = oneshot "Alert when the newest off-site ZFS backup is over 2 days old" "check";
  };

  systemd.user.timers = {
    # 04:15 local: after sanoid's midnight snapshot and sguru-backup (03:30).
    zfs-backup = timer "*-*-* 04:15:00";
    zfs-backup-check = timer "*-*-* 12:30:00";
  };
}

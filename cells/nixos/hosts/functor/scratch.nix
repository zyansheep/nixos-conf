# /media/scratch: zpool/local/scratch, a dataset with no snapshots (sanoid snapshots only zpool/safe), for data that
# churns and can be rebuilt. Under zpool/safe/home, every file that is deleted or rewritten stays in the snapshots
# for 12 days (and in a yearly one for 4 years), so churn there costs space long after the file is gone: on
# 2026-11-25 the home snapshots held 215 GB, half of it copies of a chat database written and deleted every day.
#
# Two layers keep caches off zpool/safe/home automatically:
# 1. Session environment variables route XDG caches, Cargo target/build outputs, Rustup, Go module/build caches,
#    npm/bun/uv/pip/Gradle/Playwright/HuggingFace/Torch/ccache straight onto /media/scratch/zyansheep.
#    (CARGO_HOME stays at ~/.cargo because ~/.cargo/credentials.toml lives there; registry/git are offloaded.)
# 2. `scratch-offload` (daily user timer + CLI) finds safe, idle (>=15m), >=10 MiB cache/build dirs (anything with
#    CACHEDIR.TAG, Cargo target/, .gradle, .mypy_cache, .ruff_cache, .pytest_cache, .turbo, .vite, .next/cache, and
#    known home-level package caches), moves them onto /media/scratch/zyansheep/offload, symlinks them back, and
#    garbage-collects orphans once a source project/worktree is deleted.
#    `node_modules`, `.venv`, and live service caches (e.g. dither-chat/media-cache) are intentionally NOT
#    auto-symlinked (realpath breaks workspace/venv resolution); `scratch-offload report` lists them and
#    `hetzner-backup` excludes them from off-site backups.
#
# zfs-scratch-dataset makes the dataset the first time, before the mount: without it, the mount failed on the switch
# and nixos-deploy rolled the switch back. nofail, so a boot never waits on it.
{
  config,
  pkgs,
  ...
}: let
  user = "zyansheep";
  scratchBase = "/media/scratch/${user}";

  scratchOffload = pkgs.writeShellApplication {
    name = "scratch-offload";
    runtimeInputs = [pkgs.python3];
    text = ''
      exec ${pkgs.python3}/bin/python3 ${./scratch-offload.py} "$@"
    '';
  };
in {
  fileSystems."/media/scratch" = {
    device = "zpool/local/scratch";
    fsType = "zfs";
    options = ["nofail" "x-systemd.requires=zfs-scratch-dataset.service"];
  };

  systemd.services.zfs-scratch-dataset = {
    description = "Make zpool/local/scratch (no snapshots) if it is missing";
    after = ["zfs-import.target"];
    before = ["media-scratch.mount"];
    unitConfig.DefaultDependencies = false;
    path = [config.boot.zfs.package];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      zfs list -H -o name zpool/local/scratch >/dev/null 2>&1 || zfs create -o mountpoint=legacy zpool/local/scratch
    '';
  };

  # The user's folder, made once the dataset is mounted (a tmpfiles rule could run first and land under the mount).
  systemd.services.scratch-user-dir = {
    description = "Give zyansheep a folder on /media/scratch";
    after = ["media-scratch.mount"];
    requires = ["media-scratch.mount"];
    wantedBy = ["media-scratch.mount"];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = "/run/current-system/sw/bin/install -d -m 700 -o ${user} -g users ${scratchBase} ${scratchBase}/cache ${scratchBase}/offload";
    };
  };

  # Route rebuildable caches and build outputs straight to the unsnapshotted scratch dataset.
  environment.sessionVariables = {
    XDG_CACHE_HOME = "${scratchBase}/cache";
    CARGO_TARGET_DIR = "${scratchBase}/cargo-target";
    RUSTUP_HOME = "${scratchBase}/rustup";
    GOMODCACHE = "${scratchBase}/go/pkg/mod";
    GOCACHE = "${scratchBase}/cache/go-build";
    NPM_CONFIG_CACHE = "${scratchBase}/cache/npm";
    BUN_INSTALL_CACHE_DIR = "${scratchBase}/cache/bun";
    UV_CACHE_DIR = "${scratchBase}/cache/uv";
    PIP_CACHE_DIR = "${scratchBase}/cache/pip";
    GRADLE_USER_HOME = "${scratchBase}/gradle";
    PLAYWRIGHT_BROWSERS_PATH = "${scratchBase}/cache/ms-playwright";
    HF_HOME = "${scratchBase}/cache/huggingface";
    TORCH_HOME = "${scratchBase}/cache/torch";
    CCACHE_DIR = "${scratchBase}/cache/ccache";
  };

  environment.systemPackages = [scratchOffload];

  systemd.user.services.scratch-offload = {
    description = "Offload idle cache and build directories from $HOME onto /media/scratch";
    unitConfig.ConditionUser = user;
    restartIfChanged = false;
    environment.SCRATCH_OFFLOAD_DIR = scratchBase;
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${scratchOffload}/bin/scratch-offload run";
      Nice = 15;
      IOSchedulingClass = "idle";
    };
  };

  systemd.user.timers.scratch-offload = {
    description = "Daily offload of idle cache/build directories onto /media/scratch";
    unitConfig.ConditionUser = user;
    wantedBy = ["timers.target"];
    timerConfig = {
      OnCalendar = "*-*-* 03:00:00";
      Persistent = true;
      RandomizedDelaySec = "15min";
    };
  };
}

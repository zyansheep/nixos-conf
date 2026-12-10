{
  inputs,
  suites,
  profiles,
  ...
}: {
  imports = with profiles; [
    suites.base
    ./hardware-configuration.nix
    ./z3code.nix # Z3 Code's server (t3code.service), kept current by z3-autoupdate
    ./scratch.nix # /media/scratch: an unsnapshotted dataset for ~/.cache and other churn

    # graphics.plasma
    graphics.drivers.amd
    graphics.sway
    fs.zfs

    core.minimal
    core.common
    core.tools
    core.communications
    core.rebuild # passwordless `sudo rebuild` / `nrb`

    gaming.common
    gaming.steam

    development.common
    development.rust
    development.tools
    # development.android
    # development.shell.zsh

    services.printing
    services.ssh
    services.tailscale
    services.tailnet-guard # traffic for the tailnet addresses only from tailscale0, not the LAN
    services.syncthing
    services.containers
    services.zfs-snapshots
    services.binary-cache # harmonia on :5000 (tailnet), remote builds for isomorph
    services.nixos-ci # builds each branch head for the cache, the gate deploys go by; `nixos-ci status`
    services.nixos-deploy # switches to main's newest commit nixos-ci built, when idle; `nixos-deploy status`
    services.update-manager # the updates widget's agent (isomorph reports in here)
    services.tailnet-https # HTTPS for tailnet services: *.tn.zyancraft.net
    services.haveno # Haveno (Reto) Monero exchange daemon, moved from sguru
    services.z3-autoupdate # pins each new Z3 Code release on main; restarts Z3 Code once no thread runs
    services.input-bump # moves followed flake inputs (japanese-weave) to their newest commit; `input-bump status`
    services.dither-approvals # dither-ask, the approval keys; the review watcher and merge bot for nixos-conf
    services.load-watch # host pressure watchdog (memory/swap, I/O, CPU, thermals -> dither-chat alerts)
    services.demo-reaper # reap expired transient demo hubs (>24h) and idle dither-lab extractors (>2h)
    services.cliproxyapi # CLIProxyAPI on 127.0.0.1:8317: pooled Claude subscriptions for Claude Code
    services.sguru-backup # nightly restic backups of sguru's Vaultwarden and headscale, pulled over ssh
    services.zfs-backup # nightly encrypted restic backups of ZFS home snapshots to off-site storage
    services.public-demos # static demo HTTP server on 127.0.0.1:8495 + Cloudflare Tunnel
    services.dither-chat-public # hardened Caddy edge on 127.0.0.1:8465 + Cloudflare Tunnel for chat.zyancraft.net
  ];

  # A deploy fails (and is switched back) if one of these was running before it and isn't after.
  nixos-deploy.checkUnits = ["t3code.service" "dither-chat.service" "dither-accounts.service" "japanese-weave-collector.service"];

  # review/<name> branches of nixos-conf are merged by the bot once the user approves on their phone or laptop.
  dither-approvals.review.enable = true;

  # Japanese Weave: a merge to its main is bumped here once its checks pass, then deployed like any commit.
  input-bump.inputs = [
    {
      name = "japanese-weave";
      url = "https://github.com/zyansheep/japanese-weave.git";
    }
  ];
  # The collector: the one home of the word state and the gloss log, on the tailnet (cells/home/profiles/japanese-weave.nix
  # has the client side). The unit files `fw collector install` wrote by hand are taken over.
  home-manager.users.zyansheep = {
    services.japanese-weave.collector = {
      enable = true;
      listen = "100.64.0.4:7853";
    };
    xdg.configFile = {
      "systemd/user/japanese-weave-collector.service".force = true;
      "systemd/user/default.target.wants/japanese-weave-collector.service".force = true;
    };
  };

  # Bootloader & memory tuning
  boot = {
    zfs = {extraPools = ["zpool"];};
    loader.systemd-boot.enable = true;
    # Cap ZFS ARC at 8 GiB (uncapped ARC grew past 13 GiB and fought burst workloads / Chromium sandboxes).
    kernelParams = ["zfs.zfs_arc_max=8589934592"];
    kernel.sysctl = {
      # zram0 (zstd in RAM, no disk swap): read single pages on swap-in instead of 8-page spinning-disk
      # clusters, disable watermark boosting (prevents premature reclaim spikes), and let the kernel
      # compress cold anonymous pages into zram before evicting hot file cache.
      "vm.page-cluster" = 0;
      "vm.watermark_boost_factor" = 0;
      "vm.watermark_scale_factor" = 125;
      "vm.swappiness" = 100;
    };
  };

  # Also apply zfs_arc_max live on nixos-rebuild switch so it takes effect without waiting for a reboot.
  systemd.tmpfiles.rules = [
    "w /sys/module/zfs/parameters/zfs_arc_max - - - - 8589934592"
  ];

  # Keep atime=off on zpool so reads don't generate extra metadata writes on a busy ZFS pool.
  systemd.services.zfs-atime-off = {
    description = "Ensure atime=off on zpool";
    after = ["zfs.target"];
    wantedBy = ["multi-user.target"];
    serviceConfig.Type = "oneshot";
    script = ''
      cur=$(/run/booted-system/sw/bin/zfs get -H -o value atime zpool 2>/dev/null || true)
      if [ "$cur" != "off" ]; then
        /run/booted-system/sw/bin/zfs set atime=off zpool
      fi
    '';
  };

  # Weekly Nix store garbage collection (keeps two weeks of generations; nixos-ci pins its own roots).
  nix.gc = {
    automatic = true;
    dates = "weekly";
    options = "--delete-older-than 14d";
  };

  # Hostname
  networking.hostId = "95196fe2";
  networking.firewall.enable = false;

  networking.networkmanager.wifi.backend = "wpa_supplicant";

  services.flatpak.enable = true;

  # No swap otherwise (the disk is all ZFS, and swap on a zvol can deadlock). zram gives idle browser pages
  # somewhere to go, and earlyoom only kills once memory AND swap are both under 10%, so ZFS's ARC (counted
  # as used, not available) no longer sets it off on its own.
  zramSwap.enable = true;

  # Enable virtualization
  virtualisation.libvirtd.enable = true;

  system.stateVersion = "23.05"; # Did you read the comment?
}

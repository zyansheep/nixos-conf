{
  inputs,
  suites,
  profiles,
  pkgs,
  ...
}: {
  imports = with profiles; [
    suites.base

    ./hardware-configuration.nix
    ./network-timezone.nix
    ./power-conf.nix

    inputs.nixos-hardware.nixosModules.framework-13-7040-amd
    inputs.lanzaboote.nixosModules.lanzaboote
    inputs.impermanence.nixosModules.impermanence

    development.common
    development.tools
    development.rust
    development.r-lang
    # development.shell.starship
    development.android

    core.minimal
    core.common
    core.tools
    core.rebuild
    core.power-lab # root helper for power experiments (see profile)
    # core.laptop-tlp
    # core.hacking-tools
    core.communications
    gaming.common
    gaming.steam

    #graphics.plasma
    graphics.niri
    graphics.drivers.amd # enable graphics drivers for AMD cpu
    fs.zfs

    services.printing
    services.syncthing
    services.containers
    services.immich
    services.tailscale
    services.update-manager # the updates widget (Waybar custom/updates) and its agent
    services.nixos-deploy # switches to main's newest commit nixos-ci built, when idle (on AC, away, no runs or builds)
    services.z3-autoupdate # restarts Z3 Code after nixos-deploy switches
    services.dither-approvals # dither-ask and the approval keys; the fingerprint reader as an approver device
    services."hampshire-vpn"
    services.protonvpn
    services.zfs-snapshots
    services.zfs-backup # nightly encrypted restic backups of ZFS home snapshots to off-site storage
    services.functor-cache # functor as binary cache + remote builder
    # services.ssh
  ];

  # firmware conf
  hardware = {
    enableAllFirmware = true;
    bluetooth = {
      enable = true;
      powerOnBoot = false;
    };
    # Early KMS unnecessarily slows boot
    # amdgpu.loadInInitrd = false;
    # pulseaudio.enable = false; # use pipewire
    # sensor.iio.enable = false;
  };
  zramSwap.enable = true;

  # One owner for physical connections, DHCP and VPN routing. Retain iwd as
  # the Wi-Fi authenticator: NM mirrors its existing KnownNetwork profiles.
  networking.networkmanager = {
    enable = true;
    wifi.backend = "iwd";
    wifi.macAddress = "stable-ssid";
    dns = "systemd-resolved";
    # These two tunnels have their own services. Proton's tunnel and dummy
    # kill-switch devices must remain managed by NetworkManager.
    unmanaged = ["interface-name:tailscale0" "interface-name:ppp*"];
    # INFO records NM's iwd decisions ("new IWD device state", assumed and
    # deactivated connections). Kept while iwd sometimes sticks in
    # "disconnecting" after resume; see iwd-dbus-trace below.
    logLevel = "INFO";
  };
  networking.useDHCP = false;
  networking.dhcpcd.enable = false;
  networking.wireless.iwd.settings.General = {
    EnableNetworkConfiguration = false;
    # NM's iwd backend delegates MAC changes to iwd. Its per-network
    # randomization and explicit address overrides require this setting.
    AddressRandomization = "network";
  };
  # A mesh steering request marks the current AP busy, so even a weaker
  # neighbor can outrank it. Keep normal roaming and failed-connection backoff.
  networking.wireless.iwd.settings.Blacklist.InitialAccessPointBusyTimeout = 0;
  # Who asks iwd for what: after some resumes iwd sticks in "disconnecting"
  # (2026-11-09, 11-16, 11-23) and its own log only says that it started. The
  # method calls to it (Connect, Disconnect, Scan, Powered), with their
  # senders, name the caller next time. Low volume: NetworkManager and
  # nm-sidebar mostly read cached properties.
  systemd.services.iwd-dbus-trace = {
    description = "Log D-Bus method calls to iwd";
    wantedBy = ["multi-user.target"];
    after = ["dbus.service"];
    serviceConfig = {
      ExecStart = "${pkgs.dbus}/bin/dbus-monitor --system \"type='method_call',destination='net.connman.iwd'\"";
      Restart = "always";
    };
  };
  services.resolved.enable = true;
  programs.nm-applet.enable = false; # nm-sidebar opens from Waybar / Alt+Shift+W

  # Bootloader
  boot = {
    zfs = {
      extraPools = ["zpool"];
      # Don't force `-f` on root-pool import (ZFS best practice). Safe here:
      # networking.hostId is stable + enforced, so clean and crash reboots still
      # import via hostid match; only a genuine mismatch blocks boot. Recovery
      # if ever needed: boot once with the `zfs_force=1` kernel param.
      forceImportRoot = false;
    };
    loader.efi.canTouchEfiVariables = true;
    lanzaboote = {
      enable = true;
      pkiBundle = "/persist/etc/secureboot";
    };
  };

  # Root Rollback via "Erase my Darlings" https://grahamc.com/blog/erase-your-darlings/
  environment.persistence."/persist" = {
    directories = [
      "/var/log" # for journalctl
      "/var/lib/bluetooth"
      "/var/lib/fprint"
      "/var/lib/flatpak" # system-wide apps and runtimes must survive root rollback
      "/var/lib/nixos"
      "/var/lib/systemd/coredump"
      "/var/lib/iwd"
      "/var/lib/NetworkManager"
      "/var/lib/network-timezone" # last known time zone for offline boots
      # LVFS metadata + pending.db. Without this, every reboot wipes the
      # firmware catalog, so `fwupdmgr update` reports "No updatable devices"
      # unless you `refresh` first in the same boot — and a staged capsule
      # loses its pending record, so the result is never reported back.
      "/var/lib/fwupd"
      "/var/lib/tailscale" # tailscaled state — machine/node keys, login-server, peer cache. Without this, reboot = re-register.
      "/etc/openfortivpn" # VPN configs (host/cert details kept out of the public flake)
      "/etc/NetworkManager/system-connections" # saved Wi-Fi, wired and VPN profiles
      "/var/lib/waydroid" # persist Waydroid data
      "/var/lib/immich" # immich media + state
      "/var/lib/postgresql" # immich database
      "/var/lib/redis-immich" # immich redis
      {
        directory = "/var/lib/vnstat";
        user = "vnstatd";
        group = "vnstatd";
      } # Wi-Fi usage history (nm-sidebar Traffic graph)
      {
        directory = "/var/lib/desk-signer";
        user = "desk-signer";
        group = "desk-signer";
        mode = "0700";
      } # laptop approver keys and pairing state (desk-signer refuses world-readable dirs)
    ];
    files = ["/etc/machine-id"];
  };
  zfsConfig.enableSystemdRollback = true;
  environment.etc = {"shadow".source = "/persist/etc/shadow";};
  boot.kernelParams = [
    "zfs.zfs_arc_max=4294967296" # Set Adaptive Replacement Cache size to max 4gb. (machine-specific)
    # Disable ASPM (https://github.com/NixOS/nixos-hardware/issues/1348 — the
    # same s2idle crash/reboot symptom we're chasing) WITHOUT using
    # `pcie_aspm=off`. That flag makes the kernel skip the ACPI _OSC
    # negotiation entirely ("not requesting OS control"), so the OS never owns
    # the root complex and AER stays masked on the internal ports — including
    # 00:02.4, where the NVMe lives. `policy=performance` still takes _OSC
    # control but disables L0s/L1, and is arguably a stronger disable: `off`
    # only means "leave ASPM however the BIOS set it".
    "pcie_aspm.policy=performance"
    # Kept for the USB4 ports, but note this can NEVER expose AER on the
    # internal hierarchy (NVMe/wifi/GPU): the firmware answers _OSC with
    # "platform does not support [AER]", so the OS is never granted it.
    "pcie_ports=native"

    # Disable the NVMe Host Memory Buffer (drive DMA into system RAM).
    # Prime suspect for the [0x08000800] data fabric sync floods that kill this
    # machine at `PM: suspend entry (s2idle)`: on suspend the host tears down
    # that memory while the drive may still DMA into it, and a write to a
    # now-invalid address is exactly an uncorrected fabric error. Fits the
    # evidence — it only ever dies entering s2idle, never in normal use — and
    # HMB firmware bugs on WD drives are what the Framework thread pinned these
    # crashes on. The SN850X has its own DRAM, so losing HMB should cost
    # nothing measurable.
    # https://community.frame.work/t/fw13-amd-ai-300-hx-370-48-data-fabric-sync-flood-crashes-in-2-months-comprehensive-data/80338
    "nvme.max_host_mem_size_mb=0"
    # HMB=0 did not stop the deaths (19 of ~260 suspends Aug 7 – Sep 25, split
    # between [0x08000800] and silent power loss). Next lever: disable NVMe
    # APST so the drive never autonomously drops into deep power states around
    # the s2idle transition.
    "nvme_core.default_ps_max_latency_us=0"
    # https://community.frame.work/t/12th-gen-not-sending-xf86monbrightnessup-down/20605/11
    # "module_blacklist=hid_sensor_hub" # Q: What is the difference between this and boot.blacklistedKernelModules?
    # "rtc_cmos.use_acpi_alarm=1" # Fix system wake-up after 5 minutes sleep for suspend-them-hibernate (I don't hibernate, is this causing my issue?)
    # "usbcore.autosuspend=20"
  ];
  boot.extraModprobeConfig = ''
    options cfg80211 ieee80211_regdom="US" # configure regulatory domain
  '';

  services.earlyoom.enable =
    false; # ZFS does not mark pages as cache and thus will trigger earlyoom even when plenty of memory available.

  networking.hostId = "14df389e";
  networking.firewall.enable = false;

  # groups
  users.users.zyansheep.extraGroups = ["uucp" "waydroid" "networkmanager"];

  documentation.info.enable = false;

  # Services
  services.blueman.enable = true;
  services.fwupd.enable = true; # firmware update
  services.vnstat.enable = true; # per-day Wi-Fi usage for nm-sidebar's Traffic section
  services.fprintd.enable = true; # fingerprint
  programs.firefox.enable = false; # core.common's default; Floorp (home packages) instead
  services.flatpak.enable = true; # enable flatpak

  # Waydroid configuration
  virtualisation.waydroid.enable = true;

  home-manager.users.zyansheep.programs.command-not-found.enable = true;
  # Z3 Code (desktop app + `t3` CLI), from cells/common/packages so they build on the system's nixpkgs.
  home-manager.users.zyansheep.home.packages = [pkgs.z3code pkgs.t3-cli];
  # z3-autoupdate relaunches the desktop app after a switch, if it was running.
  z3-autoupdate.desktopApp = true;
  # A deploy fails (and is switched back) if one of these was running before it and isn't after.
  nixos-deploy.checkUnits = ["wayland-wm@niri.service" "waybar.service" "vicinae.service" "swaync.service" "pipewire.service" "display-panel.service" "wl-gammarelay.service"];
  # Answers approvals from the page with a finger on the reader (pair once: sudo desk-signer-pair LINK).
  dither-approvals.deskSigner.enable = true;

  # The emoji picker edits the kaomoji in ~/nixos-conf and reads them from there (cells/home/profiles/emoji.nix).
  nixos-deploy.liveFiles = ["cells/home/profiles/_files/kaomoji.txt"];

  # This value determines the NixOS release from which the default
  # settings for stateful data, like file locations and database versions
  # on your system were taken. It's perfectly fine and recommended to leave
  # this value at the release version of the first install of this system.
  # Before changing this value read the documentation for this option
  # (e.g. man configuration.nix or on https://nixos.org/nixos/options.html).
  system.stateVersion = "24.05"; # Did you read the comment?
}

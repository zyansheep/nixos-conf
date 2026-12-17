{
  lib,
  pkgs,
  ...
}: let
  # Only accept installed IANA names, both from the network and from disk.
  validate = ''
    valid_zone() {
      [[ $1 =~ ^[A-Z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)+$ && -f /etc/zoneinfo/$1 ]]
    }
  '';
in {
  # Let timedated manage /etc/localtime instead of the shared fixed zone.
  time.timeZone = lib.mkForce null;

  # Root rolls back at boot. /persist is already mounted during activation,
  # before the state directory is available at its normal path.
  system.activationScripts.restoreTimeZone = {
    deps = ["etc"];
    text = ''
      if [[ ! -e /etc/localtime ]]; then
        (
          ${validate}
          cache=/persist/var/lib/network-timezone/zone
          if [[ ! -f $cache ]] || ! read -r zone < "$cache" || ! valid_zone "$zone"; then
            zone=America/New_York
          fi
          ln -sfnT "/etc/zoneinfo/$zone" /etc/localtime
        )
      fi
    '';
  };

  networking.networkmanager.dispatcherScripts = [
    {
      source = pkgs.writeShellScript "refresh-network-timezone" ''
        case "$2:''${CONNECTIVITY_STATE:-}" in
          up:*|vpn-down:*|connectivity-change:FULL)
            ${pkgs.systemd}/bin/systemctl --no-block start network-timezone.service
            ;;
        esac
      '';
    }
  ];

  systemd.timers.network-timezone = {
    wantedBy = ["timers.target"];
    timerConfig = {
      OnBootSec = "1min";
      OnUnitActiveSec = "1h";
    };
  };

  systemd.services.network-timezone = {
    description = "Set the time zone from the network's public IP address";
    after = ["NetworkManager.service"];
    path = [pkgs.curl pkgs.iproute2 pkgs.systemd];
    serviceConfig = {
      Type = "oneshot";
      RuntimeDirectory = "network-timezone";
      StateDirectory = "network-timezone";
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      NoNewPrivileges = true;
    };
    script = ''
      ${validate}
      # Check the actual source address of this request. A VPN exit node can
      # be in another time zone, and an idle tunnel needn't block updates.
      if ! address=$(curl -fsS --max-time 10 --max-filesize 128 \
        -o "$RUNTIME_DIRECTORY/zone" -w '%{local_ip}' https://ipinfo.io/timezone); then
        echo "Time zone lookup unavailable, keeping current zone"
        exit 0
      fi
      read -r _ interface _ < <(ip -o address show to "$address") || exit 0
      if [[ ! -e /sys/class/net/$interface/device ]]; then
        echo "Ignoring time zone from a virtual interface"
        exit 0
      fi
      zone=$(<"$RUNTIME_DIRECTORY/zone")
      if ! valid_zone "$zone"; then
        echo "Ignoring invalid time zone response"
        exit 0
      fi
      if [[ ! /etc/localtime -ef /etc/zoneinfo/$zone ]]; then
        timedatectl set-timezone "$zone"
      fi
      if [[ ! -f $STATE_DIRECTORY/zone || $(<"$STATE_DIRECTORY/zone") != "$zone" ]]; then
        printf '%s\n' "$zone" > "$STATE_DIRECTORY/zone.tmp"
        mv -fT "$STATE_DIRECTORY/zone.tmp" "$STATE_DIRECTORY/zone"
      fi
    '';
  };
}

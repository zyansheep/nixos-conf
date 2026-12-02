# demo-reaper: automatic cleanup for transient `systemd-run` demo hubs and idle `dither-lab` extractors.
#
# - Runs on a 15-minute user timer (zero resident memory between ticks).
# - Stops transient `*-demo.service` units older than 24h once they have no established clients
#   (units with `DEMO_REAPER_KEEP=1` in their environment are skipped).
# - Disables enabled extractors in `dither-lab-accounts.service` after 2h with no external/browser
#   clients, keeping the lab hub lightweight without touching live `dither-accounts`.
#
#   demo-reaper status [--json]
#   demo-reaper run [--dry-run]
#   demo-reaper self-test
_: {
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.demo-reaper;
  user = "zyansheep";
  home = "/home/${user}";

  demoReaper = pkgs.writeShellApplication {
    name = "demo-reaper";
    runtimeInputs = [
      pkgs.python3
      pkgs.iproute2
      pkgs.systemd
    ];
    text = ''
      exec ${pkgs.python3}/bin/python3 ${./demo-reaper.py} "$@"
    '';
  };
in {
  options.demo-reaper = {
    maxAgeSeconds = lib.mkOption {
      type = lib.types.int;
      default = 24 * 3600;
      description = "Maximum lifetime (seconds) for a transient *-demo.service before reaping when idle.";
    };
    idleGraceSeconds = lib.mkOption {
      type = lib.types.int;
      default = 3600;
      description = "Grace period (seconds) after last established client connection before reaping a demo.";
    };
    labIdleSeconds = lib.mkOption {
      type = lib.types.int;
      default = 2 * 3600;
      description = "Idle time (seconds) without external/browser clients before disabling dither-lab extractors.";
    };
  };

  config = {
    environment.systemPackages = [demoReaper];

    systemd.user.services.demo-reaper = {
      description = "Reap expired transient demo hubs and idle dither-lab extractors";
      unitConfig.ConditionUser = user;
      environment = {
        DEMO_REAPER_MAX_AGE = toString cfg.maxAgeSeconds;
        DEMO_REAPER_IDLE_GRACE = toString cfg.idleGraceSeconds;
        DEMO_REAPER_LAB_IDLE = toString cfg.labIdleSeconds;
        DEMO_REAPER_LAB_DATA = "${home}/.local/share/dither-lab/accounts";
      };
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${demoReaper}/bin/demo-reaper run";
      };
    };

    systemd.user.timers.demo-reaper = {
      description = "Periodically reap expired transient demo hubs and idle dither-lab extractors";
      wantedBy = ["timers.target"];
      unitConfig.ConditionUser = user;
      timerConfig = {
        OnBootSec = "15m";
        OnUnitActiveSec = "15m";
        Persistent = true;
      };
    };
  };
}

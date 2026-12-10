# load-watch: lightweight host pressure watchdog that alerts dither-chat when this machine is
# actually struggling (swap thrashing, I/O stalls, runaway CPU contention, high temps, journal
# log floods, or stale greetd glibc after a NixOS switch) rather than firing on healthy parallel
# builds or ZFS ARC cache usage.
#
# - Reads /proc and /sys directly every 20s (zero subprocesses in steady state).
# - ZFS-aware: counts reclaimable ARC (size - c_min) toward effective available memory.
# - Tiered urgency: `normal` for warning thresholds, `high` for critical (immediate push in
#   dither-chat), and `low` when pressure clears for 3 minutes.
# - Posts directly to `$DITHER_ASK_URL/api/approvals` (with `http://127.0.0.1:8460` fallback on
#   the hub host) using the host's dither-ask token (dither-approvals.nix), avoiding Bun startup
#   overhead during swap thrashing.
#
#   load-watch status [--json]              current snapshot, top culprits, and threshold state
#   load-watch test-alert [--urgency low]   send a test notice to dither-chat
#   load-watch self-test                    run built-in unit tests
_: {
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.load-watch;
  user = "zyansheep";
  home = "/home/${user}";
  dither = config.dither-approvals or null;

  loadWatch = pkgs.writeShellApplication {
    name = "load-watch";
    runtimeInputs = [
      pkgs.python3
      pkgs.libnotify
      pkgs.systemd
    ];
    text = ''
      exec ${pkgs.python3}/bin/python3 ${./load-watch.py} "$@"
    '';
  };
in {
  options.load-watch = {
    url = lib.mkOption {
      type = lib.types.str;
      default =
        if dither != null
        then dither.url
        else "https://chat.tn.zyancraft.net";
      description = "dither-chat hub URL where alerts are posted.";
    };
    fallbackUrl = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = "http://127.0.0.1:8460";
      description = "Local hub URL tried if the primary URL fails (useful when running on the hub host).";
    };
    tokenFile = lib.mkOption {
      type = lib.types.str;
      default =
        if dither != null
        then dither.tokenFile
        else "${home}/.config/dither-ask/token";
      description = "dither-ask asker token file (must allow kind `alert`).";
    };
    intervalSeconds = lib.mkOption {
      type = lib.types.int;
      default = 20;
      description = "Seconds between /proc samples.";
    };
    sustainedSamples = lib.mkOption {
      type = lib.types.int;
      default = 3;
      description = "Consecutive bad samples required before alerting (3 * 20s = 60s).";
    };
    cooldownSeconds = lib.mkOption {
      type = lib.types.int;
      default = 900;
      description = "Minimum seconds between repeat alerts for the same severity/cause/culprit.";
    };
    recoverySamples = lib.mkOption {
      type = lib.types.int;
      default = 9;
      description = "Consecutive healthy samples before sending a low-urgency recovery notice (9 * 20s = 3m).";
    };
    notifyRecovery = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Send a low-urgency notice once sustained pressure clears.";
    };
  };

  config = {
    environment.systemPackages = [loadWatch];

    systemd.user.services.load-watch = {
      description = "Host load, memory/swap, I/O and thermal watchdog (alerts dither-chat)";
      wantedBy = ["default.target"];
      after = ["network-online.target"];
      wants = ["network-online.target"];
      unitConfig.ConditionUser = user;
      environment =
        {
          DITHER_ASK_URL = cfg.url;
          DITHER_ASK_TOKEN_FILE = cfg.tokenFile;
          LOAD_WATCH_INTERVAL = toString cfg.intervalSeconds;
          LOAD_WATCH_SUSTAINED = toString cfg.sustainedSamples;
          LOAD_WATCH_COOLDOWN = toString cfg.cooldownSeconds;
          LOAD_WATCH_RECOVERY_SAMPLES = toString cfg.recoverySamples;
        }
        // lib.optionalAttrs (cfg.fallbackUrl != null) {
          LOAD_WATCH_FALLBACK_URL = cfg.fallbackUrl;
        };
      serviceConfig = {
        ExecStart = "${loadWatch}/bin/load-watch run${lib.optionalString (!cfg.notifyRecovery) " --no-recovery"}";
        Restart = "always";
        RestartSec = 10;
      };
    };
  };
}

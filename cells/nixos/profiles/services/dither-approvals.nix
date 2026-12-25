# dither-approvals: ask the user from a service and get back an answer their phone (or this laptop's fingerprint
# reader) signed. The contract is dither-chat's docs/approvals.md; the hub is dither-chat on functor
# (https://chat.tn.zyancraft.net), the devices are paired in dither-accounts (Approvers on its page).
#
# - `dither-ask` (the dither-chat flake input) on PATH, with DITHER_ASK_URL, DITHER_ASK_TOKEN_FILE and DITHER_ASK_KEYS
#   in every session. The token (~/.config/dither-ask/token, 0600, not in the store) names this host as the asker; it
#   is made on functor with `bun packages/hub/src/cli.ts asker add <host> --kinds alert,deploy,rebuild --out F` in the
#   deployed hub's directory. A token can only ask: the answers that matter are signed by a device.
# - /etc/dither-approvals/keys: the devices whose signatures count (dither-approvals.keys). A pushed commit can't add a
#   device to a running host: the file comes from the system that runs. Add a line from `dither-ask keys` only after
#   comparing its fingerprint with the one the device itself shows.
# - nixos-deploy (alerts and questions after a failed deploy or a blocking local build) asks through it.
# - dither-approvals.review.enable (functor): the review watcher and merge bot for nixos-conf. Agents push
#   `review/<name>`; once nixos-ci built it, the user gets a merge request, and Approve makes a merge commit carrying
#   the signed approval, signed by the bot's key (~/.local/share/dither-review/bot_ed25519, in git-allowed-signers).
#   `dither-ask review status <name> --repo nixos-conf` says what became of a branch.
# - dither-approvals.deskSigner.enable (isomorph): the laptop as an approver device (dither-accounts apps/desk-signer),
#   its own system user, signing only after fprintd matches the user's finger. Pair it once:
#   `sudo desk-signer-pair '<dither-approver://pair?...>'` (the link from Approvers -> Pair a phone), then
#   `sudo systemctl start desk-signer`, then add its approval key to dither-approvals.keys.
#   Also installs `bw` (bitwarden-cli), the immutable `bitwarden-login` bundle (dither-accounts docs/bitwarden.md),
#   and `bitwarden-login-session` (a local interactive unlock prompt for `bitwarden-login --serve` that never stores
#   any master password or reusable session).
{
  inputs,
  common,
}: {
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.dither-approvals;
  user = "zyansheep";
  home = "/home/${user}";
  dither-ask = inputs.dither-chat.packages.${pkgs.stdenv.hostPlatform.system}.dither-ask;
  keysFile = pkgs.writeText "dither-approvals-keys" ''
    # device-id  kind  approval-key (SPKI, base64)  fingerprint  name
    ${lib.concatStringsSep "\n" cfg.keys}
  '';

  # apps/desk-signer and the one workspace package it imports, laid out so bun resolves @dither-accounts/approval
  # without an install (it has no npm dependencies).
  deskSigner = pkgs.runCommand "desk-signer" {nativeBuildInputs = [pkgs.makeWrapper];} ''
    mkdir -p $out/lib/desk-signer/node_modules/@dither-accounts $out/bin
    cp -r ${inputs.dither-accounts}/apps/desk-signer/. $out/lib/desk-signer/
    cp -r ${inputs.dither-accounts}/packages/approval $out/lib/desk-signer/node_modules/@dither-accounts/approval
    makeWrapper ${pkgs.bun}/bin/bun $out/bin/desk-signer --add-flags $out/lib/desk-signer/src/main.ts \
      --prefix PATH : ${lib.makeBinPath [pkgs.fprintd]}
  '';
  signerState = "/var/lib/desk-signer";
  deskSignerPair = pkgs.writeShellScriptBin "desk-signer-pair" ''
    [ "$(id -u)" = 0 ] || { echo "run it with sudo: sudo desk-signer-pair '<pairing link>' [--name NAME]" >&2; exit 2; }
    name=(--name ${config.networking.hostName})
    for a in "$@"; do [ "$a" = --name ] && name=(); done
    exec ${pkgs.util-linux}/bin/runuser -u desk-signer -- env DESK_SIGNER_STATE=${signerState} HOME=${signerState} \
      ${deskSigner}/bin/desk-signer pair "$@" "''${name[@]}"
  '';

  # Owner-run Bitwarden fill helper (dither-accounts docs/bitwarden.md): bundled with `bun build --target=bun`
  # into /nix/store so apps/agents cannot tamper with it, and wrapped with `bw` on PATH.
  bitwardenLogin = pkgs.runCommand "bitwarden-login" {nativeBuildInputs = [pkgs.makeWrapper pkgs.bun];} ''
    work=$(mktemp -d)
    mkdir -p "$work/scripts" "$work/packages" "$work/node_modules/@dither-accounts" "$out/lib/bitwarden-login" "$out/bin"
    cp ${inputs.dither-accounts}/scripts/bitwarden-login.ts "$work/scripts/bitwarden-login.ts"
    cp -r ${inputs.dither-accounts}/packages/approval "$work/packages/approval"
    ln -s "$work/packages/approval" "$work/node_modules/@dither-accounts/approval"
    HOME="$work" bun build "$work/scripts/bitwarden-login.ts" --target=bun \
      --outfile "$out/lib/bitwarden-login/bitwarden-login.mjs"
    makeWrapper ${pkgs.bun}/bin/bun "$out/bin/bitwarden-login" \
      --add-flags "$out/lib/bitwarden-login/bitwarden-login.mjs" \
      --prefix PATH : ${lib.makeBinPath [pkgs.bitwarden-cli]}
  '';

  # Interactive local unlock prompt for `bitwarden-login --serve`: runs only after `bitwarden-login` verifies
  # a signed approval, prompts locally (zenity password dialog on Wayland/X11, or /dev/tty fallback), and pipes
  # the master password directly into `bw unlock --raw --nointeraction --passwordfile /dev/stdin`.
  # Never writes or stores any password or reusable session.
  bitwardenLoginSession = pkgs.writeShellScriptBin "bitwarden-login-session" ''
    set -euo pipefail
    set +x
    unset BW_SESSION
    pw=""
    trap 'pw=""; unset pw' EXIT
    if [ -n "''${WAYLAND_DISPLAY:-}''${DISPLAY:-}" ]; then
      pw="$(${pkgs.zenity}/bin/zenity --password --title="Bitwarden unlock" </dev/null 2>/dev/null)" || exit 1
    elif [ -r /dev/tty ] && [ -w /dev/tty ]; then
      IFS= read -r -s -p "Bitwarden master password: " pw </dev/tty || exit 1
      printf '\n' >/dev/tty
    else
      exit 1
    fi
    [ -n "$pw" ] || exit 1
    rc=0
    printf '%s\n' "$pw" | ${pkgs.bitwarden-cli}/bin/bw unlock --raw --nointeraction --passwordfile /dev/stdin || rc=$?
    pw=""
    unset pw
    exit "$rc"
  '';

  reviewConfig = pkgs.writeText "dither-review.json" (builtins.toJSON {
    hub = cfg.url;
    tokenFile = "${home}/.config/dither-review/token";
    keys = "/etc/dither-approvals/keys";
    botKey = "${home}/.local/share/dither-review/bot_ed25519";
    botName = "dither review bot";
    botEmail = "zyansheep@protonmail.com"; # GitHub verifies a signature only for one of the account's emails
    repos = [
      {
        name = "nixos-conf";
        remote = "https://github.com/zyansheep/nixos-conf.git";
        target = "main";
        # "<host> ok <path>" / "<host> FAILED" per host once nixos-ci built the commit; nothing (not yet) before.
        ci = {
          kind = "command";
          command = ["/run/current-system/sw/bin/nixos-ci" "results" "{rev}"];
        };
      }
    ];
  });
in {
  options.dither-approvals = {
    url = lib.mkOption {
      type = lib.types.str;
      default = "https://chat.tn.zyancraft.net";
      description = "dither-chat's hub, where approvals are asked.";
    };
    tokenFile = lib.mkOption {
      type = lib.types.str;
      default = "${home}/.config/dither-ask/token";
      description = "This host's asker token (not in the store).";
    };
    keys = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      description = "Lines of /etc/dither-approvals/keys (as `dither-ask keys` prints them): the devices whose signed answers count.";
    };
    package = lib.mkOption {
      type = lib.types.package;
      default = dither-ask;
      readOnly = true;
    };
    review.enable = lib.mkEnableOption "the review watcher and merge bot for nixos-conf";
    deskSigner.enable = lib.mkEnableOption "this machine's fingerprint reader as an approver device";
  };

  config = lib.mkMerge [
    {
      # From `dither-ask keys` on 2026-11-20; the fingerprint is the one the app shows for this manager.
      dither-approvals.keys = [
        "dev_YuS4etBYW8HSbgMF phone MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEtD5mOhI7K/a0Plue7psE7OxUHTlDbB3wTYD4EzOdxEXuP7dsfafbqQWJRdKZQdlN/yMFmX2k959pa3NqPy687Q== 5e:ce:6b:1d:d8:9b:1e:44 Pixel 8a"
      ];

      environment.systemPackages = [dither-ask];
      environment.etc."dither-approvals/keys".source = keysFile;
      environment.sessionVariables = {
        DITHER_ASK_URL = cfg.url;
        DITHER_ASK_TOKEN_FILE = cfg.tokenFile;
        DITHER_ASK_KEYS = "/etc/dither-approvals/keys";
      };
    }

    (lib.mkIf cfg.review.enable {
      systemd.user.services.dither-review = {
        description = "dither review watcher: asks to merge nixos-conf's review/* branches once nixos-ci built them";
        wantedBy = ["default.target"];
        after = ["network-online.target"];
        wants = ["network-online.target"];
        unitConfig.ConditionUser = user;
        # git pushes with the user's credential helper (gh).
        path = [dither-ask pkgs.git pkgs.openssh pkgs.gh];
        serviceConfig = {
          ExecStart = "${dither-ask}/bin/dither-ask review watch --config ${reviewConfig}";
          Restart = "always";
          RestartSec = 60;
        };
      };

      # Wake nixos-ci-poll right after dither-review updates main (on merge) or fetches a new/updated
      # review/* branch, instead of waiting up to 5 minutes for nixos-ci-poll.timer. Runs as zyansheep
      # (in wheel, permitted by nixos-ci's polkit rule).
      systemd.user.services.dither-review-trigger-ci = {
        description = "Trigger nixos-ci-poll when dither-review updates nixos-conf refs";
        unitConfig = {
          ConditionUser = user;
          ConditionPathExists = "/var/lib/nixos-ci";
        };
        serviceConfig = {
          Type = "oneshot";
          ExecStart = "${pkgs.systemd}/bin/systemctl start --no-block nixos-ci-poll.service";
        };
      };

      systemd.user.paths.dither-review-trigger-ci = {
        description = "Watch dither-review's nixos-conf mirror to trigger nixos-ci promptly";
        unitConfig = {
          ConditionUser = user;
          ConditionPathExists = "/var/lib/nixos-ci";
        };
        wantedBy = ["paths.target"];
        pathConfig = {
          PathChanged = [
            "${home}/.local/share/dither-review/repos/nixos-conf.git/refs/heads/main"
            "${home}/.local/share/dither-review/repos/nixos-conf.git/refs/heads/review"
          ];
          Unit = "dither-review-trigger-ci.service";
        };
      };
    })

    (lib.mkIf cfg.deskSigner.enable {
      services.fprintd.enable = true;
      users.users.desk-signer = {
        isSystemUser = true;
        group = "desk-signer";
        home = signerState;
      };
      users.groups.desk-signer = {};
      systemd.tmpfiles.rules = ["d ${signerState} 0700 desk-signer desk-signer -"];
      environment.systemPackages = [
        deskSignerPair
        pkgs.bitwarden-cli
        bitwardenLogin
        bitwardenLoginSession
      ];

      # fprintd asks polkit before it verifies another user's finger; only the signer may, and only these two actions.
      security.polkit.extraConfig = ''
        polkit.addRule(function (action, subject) {
          if (subject.user == "desk-signer" &&
              (action.id == "net.reactivated.fprint.device.verify" ||
               action.id == "net.reactivated.fprint.device.setusername"))
            return polkit.Result.YES;
        });
      '';

      systemd.services.desk-signer = {
        description = "desk-signer: this laptop's fingerprint reader as a dither-accounts approver device";
        wantedBy = ["multi-user.target"];
        after = ["network-online.target"];
        wants = ["network-online.target"];
        # Until it is paired (desk-signer-pair), there is nothing to run.
        unitConfig.ConditionPathExists = "${signerState}/device.json";
        environment = {
          DESK_SIGNER_STATE = signerState;
          DESK_SIGNER_USER = user;
          HOME = signerState;
        };
        serviceConfig = {
          User = "desk-signer";
          Group = "desk-signer";
          ExecStart = "${deskSigner}/bin/desk-signer run";
          StateDirectory = "desk-signer";
          StateDirectoryMode = "0700";
          Restart = "on-failure";
          RestartSec = 5;
          RestartPreventExitStatus = 2; # not paired: don't loop
          ProtectHome = true;
          PrivateTmp = true;
          NoNewPrivileges = true;
          ProtectSystem = "strict";
        };
      };
    })
  ];
}

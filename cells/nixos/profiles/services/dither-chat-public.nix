# Hardened public HTTP edge + Cloudflare Tunnel for dither-chat (chat.zyancraft.net).
#
# - Separate sandboxed Caddy instance on 127.0.0.1:8465 so public traffic never
#   shares a process or config with services.caddy (tailnet-https.nix).
# - Blocks internal/tailnet-only routes (/adapter, /ca.crt, /trust) with 404.
# - Proxies to the hub on 100.64.0.4:8460 (not loopback) as defense-in-depth
#   against /adapter, while pinning X-Forwarded-For to CF-Connecting-IP so the
#   hub's per-IP login backoff sees real client addresses and X-Forwarded-Proto
#   to https so session cookies stay Secure.
# - cloudflared-dither-chat exposes 127.0.0.1:8465 through a token-authenticated
#   Cloudflare Tunnel once ~/.config/cloudflared/dither-chat.token exists.
_: {pkgs, ...}: let
  caddyfileRaw = pkgs.writeText "dither-chat-public.Caddyfile.raw" ''
    {
    	admin off
    	auto_https off
    	persist_config off
    }

    http://:8465 {
    	bind 127.0.0.1

    	header {
    		X-Robots-Tag "noindex, nofollow"
    		X-Content-Type-Options "nosniff"
    		Referrer-Policy "no-referrer"
    	}

    	@blocked path /adapter /adapter/* /ca.crt /trust /trust/*
    	handle @blocked {
    		respond 404
    	}

    	handle {
    		reverse_proxy 100.64.0.4:8460 {
    			header_up X-Forwarded-For {http.request.header.CF-Connecting-IP}
    			header_up X-Forwarded-Proto https
    		}
    	}
    }
  '';

  caddyfile =
    pkgs.runCommand "dither-chat-public.Caddyfile"
    {
      nativeBuildInputs = [pkgs.caddy];
    }
    ''
      cp ${caddyfileRaw} "$out"
      HOME="$TMPDIR" XDG_DATA_HOME="$TMPDIR/data" XDG_CONFIG_HOME="$TMPDIR/config" \
        caddy validate --adapter caddyfile --config "$out"
    '';

  cloudflaredStart = pkgs.writeShellScript "cloudflared-dither-chat-start" ''
    set -eu
    token="$(${pkgs.coreutils}/bin/tr -d '\r\n' < "$CREDENTIALS_DIRECTORY/tunnel-token")"
    if [ -z "$token" ]; then
      echo "cloudflared-dither-chat: empty tunnel token" >&2
      exit 1
    fi
    export TUNNEL_TOKEN="$token"
    exec ${pkgs.cloudflared}/bin/cloudflared tunnel --no-autoupdate run
  '';
in {
  systemd.tmpfiles.rules = [
    "d /home/zyansheep/.config/cloudflared 0700 zyansheep users -"
  ];

  systemd.services.dither-chat-public-http = {
    description = "Hardened public HTTP edge for dither-chat (127.0.0.1:8465 -> 100.64.0.4:8460)";
    after = ["local-fs.target" "network-online.target"];
    wants = ["network-online.target"];
    wantedBy = ["multi-user.target"];
    serviceConfig = {
      ExecStart = "${pkgs.caddy}/bin/caddy run --config ${caddyfile} --adapter caddyfile";
      DynamicUser = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      NoNewPrivileges = true;
      IPAddressDeny = "any";
      IPAddressAllow = ["localhost" "100.64.0.4/32"];
      MemoryMax = "256M";
      Restart = "always";
      RestartSec = 5;
    };
  };

  systemd.services.cloudflared-dither-chat = {
    description = "Cloudflare Tunnel for dither-chat (chat.zyancraft.net)";
    after = ["network-online.target" "dither-chat-public-http.service"];
    wants = ["network-online.target" "dither-chat-public-http.service"];
    wantedBy = ["multi-user.target"];
    unitConfig.ConditionPathExists = "/home/zyansheep/.config/cloudflared/dither-chat.token";
    serviceConfig = {
      ExecStart = "${cloudflaredStart}";
      DynamicUser = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      NoNewPrivileges = true;
      LoadCredential = [
        "tunnel-token:/home/zyansheep/.config/cloudflared/dither-chat.token"
      ];
      MemoryMax = "256M";
      Restart = "always";
      RestartSec = 5;
    };
  };

  # Start cloudflared-dither-chat automatically once the tunnel token is written,
  # without requiring a manual sudo systemctl start.
  systemd.paths.cloudflared-dither-chat = {
    description = "Watch for Cloudflare Tunnel token for dither-chat";
    wantedBy = ["multi-user.target"];
    pathConfig = {
      PathExists = "/home/zyansheep/.config/cloudflared/dither-chat.token";
      Unit = "cloudflared-dither-chat.service";
    };
  };
}

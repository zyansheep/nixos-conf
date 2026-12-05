# Public static demo server + Cloudflare Tunnel for shareable dither-chat demos.
#
# - Serves published static demo sites from ~/.local/share/dither-chat-demos/sites
#   (bind-mounted read-only at /srv/public-demos/sites inside public-demos-http's
#   sandbox) on 127.0.0.1:8495 only.
# - Separate Caddy instance from services.caddy (tailnet-https.nix) so public
#   traffic never shares a process or config with tailnet services.
# - cloudflared-public-demos exposes 127.0.0.1:8495 through a token-authenticated
#   Cloudflare Tunnel once ~/.config/cloudflared/public-demos.token exists.
_: {pkgs, ...}: let
  caddyfileRaw = pkgs.writeText "public-demos.Caddyfile.raw" ''
    {
    	admin off
    	auto_https off
    	persist_config off
    }

    (security_headers) {
    	header {
    		X-Robots-Tag "noindex, nofollow"
    		X-Content-Type-Options "nosniff"
    		Referrer-Policy "no-referrer"
    		Content-Security-Policy "default-src 'self' data: blob:; script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' data: blob:; connect-src 'self' data: blob:; worker-src 'self' blob:; frame-ancestors 'self'; base-uri 'self'"
    	}
    }

    http://:8495 {
    	bind 127.0.0.1
    	root * /srv/public-demos/sites

    	import security_headers

    	@bad_method not method GET HEAD
    	handle @bad_method {
    		header Allow "GET, HEAD"
    		respond 405
    	}

    	@root path /
    	handle @root {
    		respond 404
    	}

    	@hidden path_regexp (?i)(/\.|\.local\.md/?$)
    	handle @hidden {
    		respond 404
    	}

    	@assets path */assets/*
    	handle @assets {
    		header Cache-Control "public, max-age=31536000, immutable"
    		file_server
    	}

    	@media path */demo-data/media/*
    	handle @media {
    		header Cache-Control "public, max-age=86400"
    		file_server
    	}

    	handle {
    		header Cache-Control "public, max-age=60, must-revalidate"
    		file_server
    	}

    	handle_errors {
    		header -Cache-Control
    		import security_headers
    		respond "" {err.status_code}
    	}
    }
  '';

  caddyfile =
    pkgs.runCommand "public-demos.Caddyfile"
    {
      nativeBuildInputs = [pkgs.caddy];
    }
    ''
      cp ${caddyfileRaw} "$out"
      HOME="$TMPDIR" XDG_DATA_HOME="$TMPDIR/data" XDG_CONFIG_HOME="$TMPDIR/config" \
        caddy validate --adapter caddyfile --config "$out"
    '';

  cloudflaredStart = pkgs.writeShellScript "cloudflared-public-demos-start" ''
    set -eu
    token="$(${pkgs.coreutils}/bin/tr -d '\r\n' < "$CREDENTIALS_DIRECTORY/tunnel-token")"
    if [ -z "$token" ]; then
      echo "cloudflared-public-demos: empty tunnel token" >&2
      exit 1
    fi
    export TUNNEL_TOKEN="$token"
    exec ${pkgs.cloudflared}/bin/cloudflared tunnel --no-autoupdate run
  '';
in {
  systemd.tmpfiles.rules = [
    "d /home/zyansheep/.local/share/dither-chat-demos 0750 zyansheep users -"
    "d /home/zyansheep/.local/share/dither-chat-demos/sites 0755 zyansheep users -"
    "d /home/zyansheep/.local/share/dither-chat-demos/meta 0750 zyansheep users -"
    "d /home/zyansheep/.local/share/dither-chat-demos/staging 0750 zyansheep users -"
    "d /home/zyansheep/.config/cloudflared 0700 zyansheep users -"
    "d /srv/public-demos 0755 root root -"
    "d /srv/public-demos/sites 0755 root root -"
  ];

  systemd.services.public-demos-http = {
    description = "Static HTTP server for public dither-chat demos (127.0.0.1:8495)";
    after = ["local-fs.target" "network.target"];
    wantedBy = ["multi-user.target"];
    serviceConfig = {
      ExecStart = "${pkgs.caddy}/bin/caddy run --config ${caddyfile} --adapter caddyfile";
      DynamicUser = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      NoNewPrivileges = true;
      BindReadOnlyPaths = [
        "/home/zyansheep/.local/share/dither-chat-demos/sites:/srv/public-demos/sites"
      ];
      IPAddressDeny = "any";
      IPAddressAllow = ["localhost"];
      MemoryMax = "128M";
      CPUQuota = "50%";
      Restart = "always";
      RestartSec = 5;
    };
  };

  systemd.services.cloudflared-public-demos = {
    description = "Cloudflare Tunnel for public dither-chat demos";
    after = ["network-online.target" "public-demos-http.service"];
    wants = ["network-online.target" "public-demos-http.service"];
    wantedBy = ["multi-user.target"];
    unitConfig.ConditionPathExists = "/home/zyansheep/.config/cloudflared/public-demos.token";
    serviceConfig = {
      ExecStart = "${cloudflaredStart}";
      DynamicUser = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      NoNewPrivileges = true;
      LoadCredential = [
        "tunnel-token:/home/zyansheep/.config/cloudflared/public-demos.token"
      ];
      MemoryMax = "256M";
      Restart = "always";
      RestartSec = 5;
    };
  };

  # Start cloudflared-public-demos automatically once the tunnel token is written,
  # without requiring a manual sudo systemctl start.
  systemd.paths.cloudflared-public-demos = {
    description = "Watch for Cloudflare Tunnel token for public dither-chat demos";
    wantedBy = ["multi-user.target"];
    pathConfig = {
      PathExists = "/home/zyansheep/.config/cloudflared/public-demos.token";
      Unit = "cloudflared-public-demos.service";
    };
  };
}

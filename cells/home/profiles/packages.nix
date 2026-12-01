{inputs, ...}: {pkgs, ...}: {
  home.packages = with pkgs; [
    # Browsers
    brave
    chromium
    ((floorp-bin.override {
      # drainhound's browser bridge: per-process site labels for the CPU hover list.
      extraPrefsFiles = [ (pkgs.writeText "firefox-bridge.js"
        (builtins.readFile "${inputs.drainhound}/contrib/firefox-bridge.js")) ];
    }).overrideAttrs (old: {
      postBuild = (old.postBuild or "") + ''
        # Only the packaged AutoConfig script gets browser privileges. No debugger port.
        for config in "$out"/lib/floorp*/defaults/pref/autoconfig.js; do
          cp "$config" "$TMPDIR/floorp-autoconfig.js"
          chmod u+w "$TMPDIR/floorp-autoconfig.js"
          echo 'pref("general.config.sandbox_enabled", false);' >> "$TMPDIR/floorp-autoconfig.js"
          rm "$config"
          cp "$TMPDIR/floorp-autoconfig.js" "$config"
        done
      '';
    }))
    tor-browser

    # Communication
    element-desktop
    slack
    telegram-desktop
    thelounge
    vesktop

    # Media
    audacity
    blender
    digikam
    inkscape
    krita
    lmms
    musescore
    nomacs
    obs-studio
    pinta
    vital

    # Office / Documents
    anki
    calibre
    libreoffice-qt
    notesnook
    obsidian
    zotero

    # PDF / Text
    pandoc
    pdftk
    poppler-utils
    python313Packages.pdftotext
    tectonic
    tesseract
    texlab
    texliveFull
    texstudio
    tinymist
    typst
    typstyle

    # Dev tools
    bun
    claude-code
    code-cursor
    devenv
    duckdb
    gh
    google-cloud-sdk
    micromamba
    nasm
    nixfmt
    nix-search-cli
    ollama
    pijul
    qwen-code
    ripgrep-all
    sccache
    serpl
    sqlite
    svelte-language-server
    tmuxai
    uv

    # Gaming
    gamescope
    protontricks
    r2modman
    wine

    # System / Utilities
    activitywatch
    afetch
    bashmount
    btop
    colorized-logs
    cpulimit
    flyctl
    fontpreview
    iw
    jre
    localsend
    # opendrop  # removed from nixpkgs 2026-08 (unmaintained upstream); localsend covers this
    openfortivpn
    qrencode # `qrencode -o - "text" | swayimg -` shows a QR on screen
    osmctools
    parted
    pbzip2
    qbittorrent
    libsecret # secret-tool: niri unlocks the keyring with it before starting T3
    seahorse
    satty # clipboard screenshot annotator (Mod+Shift+C)
    sysbench
    termscp
    trash-cli
    udiskie
    wev
    wf-recorder
    wlsunset
    wtype

    # 3D Printing / CAD
    cura-appimage
    ipe

    # Video
    davinci-resolve
    losslesscut-bin

    # QGIS
    qgis

    # Sideloading
    sidequest
  ];

  # ActivityWatch storage backend as a proper user service so it can be
  # toggled from the waybar/eww services dropdown. Replaces the niri
  # spawn-at-startup entry.
  systemd.user.services.aw-server = {
    Unit = {
      Description = "ActivityWatch storage backend";
      After = [ "graphical-session.target" ];
      PartOf = [ "graphical-session.target" ];
    };
    Install.WantedBy = [ "graphical-session.target" ];
    Service = {
      ExecStart = "${pkgs.activitywatch}/bin/aw-server";
      Restart = "on-failure";
      RestartSec = 5;
    };
  };
}

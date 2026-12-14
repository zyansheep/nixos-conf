{
  description = "Zyan's Nix Config";

  nixConfig.extra-experimental-features = "nix-command flakes";
  nixConfig.extra-substituters = "https://nrdxp.cachix.org https://nix-community.cachix.org";
  nixConfig.extra-trusted-public-keys = "nrdxp.cachix.org-1:Fc5PSqY2Jm1TrWfm88l6cvGWwz3s93c6IOifQWnhNW4= nix-community.cachix.org-1:mB9FSh9qf2dCimDSUo8Zy7bkq5CX+/rkCWyvRCYg3Fs=";

  inputs = {
    # Include git submodules (cells/common/vendor) in the flake source.
    self.submodules = true;

    # Flake framework
    flake-parts.url = "github:hercules-ci/flake-parts";
    haumea.url = "github:nix-community/haumea";

    # Nixpkgs
    nixpkgs.url = "github:nixos/nixpkgs/nixos-26.05"; # Required by flake-parts
    # Upstream nixos-unstable, not numtide/nixpkgs-unfree: its channel sync stopped on 2026-10-11 and left this
    # system six weeks behind on security fixes. Every `import latest` here sets allowUnfree itself, and its cache
    # was never a substituter, so the wrapper added nothing.
    latest.url = "github:nixos/nixpkgs/nixos-unstable";
    stable.follows = "nixpkgs";
    # Zotero 10.0.4 fails to build on unstable (its build script can't patch
    # Firefox's ActorManagerParent); keep 10.0.0 from here until it's fixed.
    nixpkgs-zotero.url = "github:nixos/nixpkgs/34ab99075ac4f7e40cf037eef32cb1c360bb85e9";

    # Home Manager
    home.url = "github:nix-community/home-manager/release-26.05";
    home.inputs.nixpkgs.follows = "stable";

    home-unstable.url = "github:nix-community/home-manager";
    home-unstable.inputs.nixpkgs.follows = "latest";

    # Hardware
    nixos-hardware.url = "github:nixos/nixos-hardware";

    # Tools
    lanzaboote.url = "github:nix-community/lanzaboote/v1.1.0";
    lanzaboote.inputs.nixpkgs.follows = "stable";

    impermanence.url = "github:nix-community/impermanence";

    # Battery use, time left and power experiments (the collector, panel and
    # experiments that used to live in cells/common/patches/system-monitor).
    drainhound.url = "github:zyansheep/drainhound";
    drainhound.inputs.nixpkgs.follows = "latest";

    # The emoji/kaomoji picker (Mod+;) and its kaomoji editor; the kaomoji
    # themselves stay here (cells/home/profiles/_files/kaomoji.txt).
    kaomoji-picker.url = "github:zyansheep/kaomoji-picker";
    kaomoji-picker.inputs.nixpkgs.follows = "latest";

    # Japanese Weave's Claude Code plugin, native host and collector (cells/home/profiles/japanese-weave.nix);
    # input-bump on functor moves it to main's newest commit once its checks pass.
    japanese-weave.url = "github:zyansheep/japanese-weave";
    japanese-weave.inputs.nixpkgs.follows = "latest";

    # Approvals (profiles/services/dither-approvals.nix): dither-ask from dither-chat, and dither-accounts' desk
    # signer (a plain source tree: it has no flake).
    dither-chat.url = "github:libdither/dither-chat";
    dither-chat.inputs.nixpkgs.follows = "latest";
    dither-accounts.url = "github:libdither/dither-accounts";
    dither-accounts.flake = false;

    # Update status, CI builds and upstream merges across the machines, in a
    # Waybar widget (profiles/services/update-manager.nix).
    update-manager.url = "github:zyansheep/UpdateManager";
    update-manager.inputs.nixpkgs.follows = "latest";

    nixos-generators.url = "github:nix-community/nixos-generators";
    nixos-generators.inputs.nixpkgs.follows = "stable";
  };

  outputs = inputs @ {
    self,
    flake-parts,
    haumea,
    nixpkgs,
    stable,
    latest,
    home,
    home-unstable,
    ...
  }:
    flake-parts.lib.mkFlake {inherit inputs;} ({...}: let
      # ============================================================
      # Library functions for loading profiles
      # ============================================================
      lib = import ./lib.nix {inherit haumea;};

      # ============================================================
      # Overlays
      # ============================================================
      mkOverlays = system: let
        latestPkgs = import latest {
          inherit system;
          config.allowUnfree = true;
        };
      in {
        common-packages = final: prev:
          lib.importPackages {
            nixpkgs = latestPkgs;
            packages = ./cells/common/packages;
          };
        latest-overrides = final: prev: {
          inherit
            (latestPkgs)
            firefox
            vscodium
            alejandra
            nil
            nix
            nix-index
            ;
          inherit (import inputs.nixpkgs-zotero {inherit system;}) zotero;
          # Vesktop 1.7.2 from upstream nixos-unstable while `latest` stays pinned
          # at 26.11 (1.6.9). Drop once `latest` reaches >= 1.7.2.
          vesktop =
            if latestPkgs.lib.versionOlder latestPkgs.vesktop.version "1.7.2"
            then
              latestPkgs.vesktop.overrideAttrs (finalAttrs: prevAttrs: {
                version = "1.7.2";
                src = latestPkgs.fetchFromGitHub {
                  owner = "Vencord";
                  repo = "Vesktop";
                  rev = "v${finalAttrs.version}";
                  hash = "sha256-BvUcoCNUj+O5Qs3V2V4hvZJI6RwcxfmwmPFNYNQXX4U=";
                };
                pnpmDeps = latestPkgs.fetchPnpmDeps {
                  inherit (finalAttrs) pname version src patches;
                  pnpm = latestPkgs.pnpm_12;
                  fetcherVersion = 5;
                  hash = "sha256-sPc/crZsQM2CNmCiwnxWKLDNMk/Vnsaao97NrUnwdow=";
                };
                buildInputs =
                  prevAttrs.buildInputs
                  ++ latestPkgs.lib.optionals latestPkgs.stdenv.hostPlatform.isLinux [
                    latestPkgs.libx11
                    latestPkgs.libxrandr
                    latestPkgs.libxt
                    latestPkgs.libxtst
                  ];
              })
            else latestPkgs.vesktop;
        };
      };

      # ============================================================
      # Load profiles using haumea
      # ============================================================
      loadProfiles = {
        src,
        extraInputs ? {},
      }:
        haumea.lib.load {
          inherit src;
          inputs = {inherit inputs;} // extraInputs;
          transformer = haumea.lib.transformers.liftDefault;
        };

      # Common profiles (shared across NixOS and potentially Darwin)
      commonProfiles = loadProfiles {
        src = ./cells/common/profiles;
      };

      # NixOS profiles
      nixosProfiles = loadProfiles {
        src = ./cells/nixos/profiles;
        extraInputs = {common = commonProfiles;};
      };

      # Home Manager profiles
      homeProfiles = loadProfiles {
        src = ./cells/home/profiles;
        extraInputs = {common = commonProfiles;};
      };

      # ============================================================
      # User profiles (Home Manager suites)
      # ============================================================
      userProfiles = {
        minimal = {...}: {
          imports = with homeProfiles; [
            shell.direnv
            git
            dev.codium
            shell.zsh
            shell.nvim
            home-manager-base
            packages
            kimi
            emoji
            japanese-weave
            jisho
            fancy-text
            dotfiles
          ];
        };
      };

      # ============================================================
      # User definitions (NixOS modules that set up users + home-manager)
      # ============================================================
      users = {
        zyansheep = {pkgs, ...}: {
          home-manager.users.zyansheep = {
            imports = [userProfiles.minimal];
            home.stateVersion = "22.11";
          };
          programs.zsh.enable = true;
          users.users.zyansheep = {
            isNormalUser = true;
            shell = pkgs.zsh;
            extraGroups = ["wheel"];
          };
        };
        root = {
          config,
          lib,
          ...
        }: {
          users.users.root = {
            uid = 0;
            # Hash lives in ./secrets/root-password-hash (gitignored, synced
            # between machines by syncthing — see secrets/README.md). Use
            # mkDefault so installation CD profiles can override with empty
            # password. Falls back to a locked account ("!") when the file is
            # absent (e.g. a fresh GitHub checkout).
            # NOTE: initialHashedPassword only takes effect at account
            # creation — rotating on an existing machine is imperative
            # (see secrets/README.md).
            initialHashedPassword = let
              hashFile = ./secrets/root-password-hash;
            in
              lib.mkDefault (
                if builtins.pathExists hashFile
                then builtins.replaceStrings ["\n"] [""] (builtins.readFile hashFile)
                else "!"
              );
          };
        };
      };

      # ============================================================
      # Suites (bundles of profiles)
      # ============================================================
      suites = {
        base = {...}: {
          imports = [
            commonProfiles.core
            users.zyansheep
            users.root
          ];
        };
      };

      # ============================================================
      # All profiles available to hosts
      # ============================================================
      allProfiles =
        nixosProfiles
        // {
          common = commonProfiles;
          users = users;
        };

      # ============================================================
      # Host builder function
      # ============================================================
      mkHost = {
        name,
        system,
        nixpkgs ? latest,
        homeManager ? home-unstable,
        extraModules ? [],
      }: let
        overlays = mkOverlays system;
        pkgs = import nixpkgs {
          inherit system;
          config.allowUnfree = true;
          # SideQuest still ships on EOL Electron 29 (1.4.1 too); only used for
          # Quest sideloading. Drop once nixpkgs moves it to a supported Electron.
          config.permittedInsecurePackages = ["sidequest-1.4.1"];
          overlays = [overlays.common-packages overlays.latest-overrides];
        };
      in
        nixpkgs.lib.nixosSystem {
          inherit system;
          specialArgs = {
            inherit inputs;
            profiles = allProfiles;
            inherit suites;
          };
          modules =
            [
              homeManager.nixosModules.home-manager
              {
                nixpkgs.pkgs = pkgs;
                networking.hostName = name;
                # `nixos-version --configuration-revision`: update-manager reads it to
                # tell which commit a machine runs, also for builds nixos-ci didn't make.
                system.configurationRevision = self.rev or self.dirtyRev or null;
                home-manager.useGlobalPkgs = true;
                home-manager.useUserPackages = true;
              }
              ./cells/nixos/hosts/${name}
            ]
            ++ extraModules;
        };
    in {
      systems = ["x86_64-linux" "aarch64-linux"];

      flake = {
        # ============================================================
        # Standalone Home Manager (rebuild with: home-manager switch --flake ~/nixos-conf)
        # ============================================================
        homeConfigurations = let
          system = "x86_64-linux";
          overlays = mkOverlays system;
          pkgs = import latest {
            inherit system;
            config.allowUnfree = true;
            overlays = [overlays.common-packages overlays.latest-overrides];
          };
        in {
          zyansheep = home-unstable.lib.homeManagerConfiguration {
            inherit pkgs;
            modules = [
              userProfiles.minimal
              {
                home = {
                  username = "zyansheep";
                  homeDirectory = "/home/zyansheep";
                  stateVersion = "22.11";
                };
              }
            ];
          };
        };

        # ============================================================
        # NixOS Configurations
        # ============================================================
        nixosConfigurations = {
          isomorph = mkHost {
            name = "isomorph";
            system = "x86_64-linux";
            nixpkgs = latest;
            homeManager = home-unstable;
          };

          functor = mkHost {
            name = "functor";
            system = "x86_64-linux";
            nixpkgs = latest;
            homeManager = home-unstable;
          };

          hpserver = mkHost {
            name = "hpserver";
            system = "x86_64-linux";
            nixpkgs = latest;
            homeManager = home-unstable;
          };

          dev-admin = mkHost {
            name = "dev-admin";
            system = "x86_64-linux";
            nixpkgs = stable;
            homeManager = home;
          };

          usb = mkHost {
            name = "usb";
            system = "x86_64-linux";
            nixpkgs = stable;
            homeManager = home;
          };
        };
      };

      perSystem = {
        pkgs,
        system,
        ...
      }: let
        overlays = mkOverlays system;
        latestPkgs = import latest {
          inherit system;
          config.allowUnfree = true;
        };
      in {
        # Development shell
        devShells.default = pkgs.mkShell {
          name = "nixos-config";
          packages = with pkgs; [
            latestPkgs.nix
            alejandra
            nil
            home.packages.${system}.home-manager
            inputs.nixos-generators.packages.${system}.nixos-generate
          ];
        };

        # Expose custom packages
        packages = lib.importPackages {
          nixpkgs = latestPkgs;
          packages = ./cells/common/packages;
        };
      };
    });
}

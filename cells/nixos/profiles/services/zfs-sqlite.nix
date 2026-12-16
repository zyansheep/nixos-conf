# Imported alongside the home backup profile. The parent is already covered by
# recursive Sanoid snapshots. Restic reads the two snapshots separately.
{user}: {
  config,
  pkgs,
  ...
}: let
  dataset = "${builtins.dirOf config.fileSystems."/home".device}/sqlite";
  mount = "/media/sqlite";
  cli = pkgs.writeShellApplication {
    name = "sqlite-storage";
    runtimeInputs = [pkgs.util-linux];
    text = ''
      exec ${pkgs.python3}/bin/python3 -I ${./sqlite-storage.py} "${dataset}" "${mount}/${user}" "$@"
    '';
  };
in {
  environment.systemPackages = [cli];

  fileSystems.${mount} = {
    device = dataset;
    fsType = "zfs";
    options = ["nofail" "x-systemd.requires=zfs-sqlite-dataset.service"];
  };

  systemd.services.zfs-sqlite-dataset = {
    description = "Provision storage for SQLite databases";
    after = ["zfs-import.target"];
    before = ["media-sqlite.mount"];
    unitConfig.DefaultDependencies = false;
    path = [config.boot.zfs.package];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      set -eu
      if ! zfs list -H -o name ${dataset} >/dev/null 2>&1; then
        zfs create -o mountpoint=legacy -o recordsize=16K ${dataset}
      fi
      # Never silently change an existing dataset or claim old files were resized.
      test "$(zfs get -H -o value mountpoint ${dataset})" = legacy
      test "$(zfs get -Hp -o value recordsize ${dataset})" = 16384
    '';
  };

  systemd.services.zfs-sqlite-user-dir = {
    description = "Create a private directory on the mounted SQLite dataset";
    after = ["media-sqlite.mount"];
    requires = ["media-sqlite.mount"];
    wantedBy = ["media-sqlite.mount" "multi-user.target"];
    before = ["systemd-user-sessions.service"];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStartPre = "${pkgs.util-linux}/bin/findmnt -rn -M ${mount} -S ${dataset} -t zfs";
      ExecStart = "${pkgs.coreutils}/bin/install -d -m 0700 -o ${user} -g users ${mount}/${user}";
    };
  };
}

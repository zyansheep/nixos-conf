"""Move a stopped application's data directory, keeping SQLite and its journals together."""

import argparse
import ctypes
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile


def require(condition, message):
    if not condition:
        raise ValueError(message)


def offline(root):
    # Advisory only. The operator must stop the service, including any automatic restarts.
    prefix = str(root) + "/"
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            for fd in (proc / "fd").iterdir():
                try:
                    target = os.readlink(fd)
                except FileNotFoundError:
                    continue
                require(not target.startswith(prefix), f"open file under {root} (PID {proc.name})")
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue


def scan(root):
    device = root.stat().st_dev
    files = {}
    databases = []
    for path in [root, *root.rglob("*")]:
        st = path.lstat()
        require(st.st_dev == device and not path.is_mount(), f"nested mount: {path}")
        require(st.st_uid == os.getuid(), f"another owner: {path}")
        rel = path.relative_to(root)
        files[rel] = (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        if stat.S_ISDIR(st.st_mode):
            continue
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1, f"link or special file: {path}")
        if path.name.endswith(("-wal", "-journal", "-shm")):
            require(st.st_size == 0, f"SQLite sidecar present, cleanly close the application first: {path}")
        with path.open("rb") as f:
            if f.read(16) == b"SQLite format 3\0":
                databases.append(rel)
    require(databases, "no SQLite database found")
    return files, databases


def copy_file(source, target):
    # Force fresh records, even when both datasets support block cloning.
    with open(source, "rb") as src, open(target, "xb") as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
        dst.flush()
        shutil.copystat(source, target)
        os.fsync(dst.fileno())


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def exchange(a, b):
    # Both names are on the original filesystem. Never leave a gap at the service path.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(a), -100, os.fsencode(b), 2):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def migrate(home, store, source):
    source = Path(os.path.abspath(source))
    require(source.is_dir() and source.resolve() == source, "use a real directory without symlinks")
    require(source != home and source.is_relative_to(home), "choose a directory below your home")
    require(not source.is_relative_to(home / ".t3"), "T3 data cannot be migrated here")
    require(not store.is_relative_to(source) and not source.is_relative_to(store), "overlapping storage")
    destination = store / source.relative_to(home)
    backup = source.with_name(source.name + ".pre-sqlite")
    require(not os.path.lexists(backup) and not os.path.lexists(destination), "destination or backup already exists")
    require(destination.resolve() == destination, "destination path contains a symlink")
    offline(source)
    before, databases = scan(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    require(destination.parent.stat().st_dev == store.stat().st_dev, "wrong target filesystem")
    with tempfile.TemporaryDirectory(dir=destination.parent) as stage:
        copy = Path(stage) / "data"
        shutil.copytree(source, copy, symlinks=True, copy_function=copy_file)
        for rel in databases:
            db = sqlite3.connect((copy / rel).as_uri() + "?mode=ro&immutable=1", uri=True)
            try:
                require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], f"invalid database: {rel}")
            finally:
                db.close()
        offline(source)
        require(scan(source)[0] == before, "source changed while copying")
        copy.rename(destination)
        sync_directory(destination.parent)
    backup.symlink_to(destination, target_is_directory=True)
    try:
        exchange(source, backup)
    except OSError:
        backup.unlink()
        raise
    sync_directory(source.parent)
    print(f"{source} -> {destination}\nOriginal retained at {backup}")


if __name__ == "__main__":
    dataset, store = sys.argv[1], Path(sys.argv[2])
    parser = argparse.ArgumentParser(prog="sqlite-storage", description=__doc__)
    parser.add_argument("command", choices=["migrate"])
    parser.add_argument("directory", type=Path, help="offline directory under your home")
    args = parser.parse_args(sys.argv[3:])
    try:
        os.umask(0o077)
        subprocess.run(["findmnt", "-rn", "-M", str(store.parent), "-S", dataset, "-t", "zfs"],
                       check=True, stdout=subprocess.DEVNULL)
        require(store.is_dir() and store.stat().st_uid == os.getuid(), "missing private storage directory")
        migrate(Path.home().resolve(), store, args.directory)
    except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as error:
        parser.error(str(error))

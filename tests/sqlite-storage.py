"""Run with python tests/sqlite-storage.py [path-to-built-zfs-backup]."""
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import unittest

migrate = runpy.run_path(str(Path(__file__).parents[1] / "cells/nixos/profiles/services/sqlite-storage.py"))["migrate"]
backup = sys.argv.pop(1) if len(sys.argv) > 1 else None


class Storage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.home = self.base / "home"
        self.store = self.base / "storage"
        self.source = self.home / "app data"
        self.source.mkdir(parents=True)
        self.store.mkdir()
        self.file = self.source / "example.sqlite"
        db = sqlite3.connect(self.file)
        db.executescript("CREATE TABLE items(id INTEGER); INSERT INTO items VALUES(1);")
        db.close()

    def test_cutover_keeps_original(self):
        migrate(self.home, self.store, self.source)
        self.assertTrue(self.source.is_symlink())
        self.assertEqual(self.source.resolve(), self.store / self.source.name)
        db = sqlite3.connect(self.file)
        db.executescript("INSERT INTO items VALUES(2)")
        db.close()
        old = sqlite3.connect(self.home / "app data.pre-sqlite/example.sqlite")
        self.assertEqual(old.execute("SELECT * FROM items").fetchall(), [(1,)])
        old.close()
        with self.assertRaises(ValueError):
            migrate(self.home, self.store, self.source)

    def test_refuse_open_or_unsafe(self):
        with self.file.open("rb"):
            with self.assertRaisesRegex(ValueError, "open file"):
                migrate(self.home, self.store, self.source)
        wal = self.source / "example.sqlite-wal"
        wal.write_bytes(b"pending")
        with self.assertRaisesRegex(ValueError, "sidecar"):
            migrate(self.home, self.store, self.source)
        wal.unlink()
        (self.source / "link").symlink_to(self.file)
        with self.assertRaisesRegex(ValueError, "link or special file"):
            migrate(self.home, self.store, self.source)
        self.assertFalse(self.source.is_symlink())
        self.assertEqual(list(self.store.iterdir()), [])

    def test_bad_database_cannot_replace_source(self):
        self.file.write_bytes(b"SQLite format 3\0" + bytes(128))
        with self.assertRaises(sqlite3.DatabaseError):
            migrate(self.home, self.store, self.source)
        self.assertFalse(self.source.is_symlink())
        self.assertEqual(list(self.store.iterdir()), [])


class Backup(Storage):
    def test_separate_restores(self):
        cfg = self.base / "config"
        cfg.mkdir()
        (cfg / "config.env").write_text(f"RESTIC_REPOSITORY={self.base}/repo\n")
        (cfg / "restic-password").write_text("local-test-only")
        env = dict(HOME=str(self.base), USER="sample", XDG_RUNTIME_DIR=str(self.base),
                   ZFS_BACKUP_CONFIG_DIR=str(cfg), ZFS_BACKUP_SNAP_ROOT=str(self.home),
                   ZFS_BACKUP_SQLITE_SNAP_ROOT=str(self.store), PATH=os.environ["PATH"])
        def run(*args, ok=True):
            result = subprocess.run([backup, *args], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout)
            return result.stdout

        home = self.home / "autosnap_01/sample"
        sql = self.store / "autosnap_01/sample"
        home.mkdir(parents=True)
        sql.mkdir(parents=True)
        (home / "ordinary").write_text("example")
        (sql / "example.sqlite").write_bytes(self.file.read_bytes())
        run("run")
        run("check")
        run("dry-run")
        for tag in ("zfs-home", "zfs-sqlite"):
            run("restic", "restore", "latest", "--tag", tag, "--target", str(self.base / tag))
        self.assertEqual((self.base / "zfs-home/ordinary").read_text(), "example")
        self.assertEqual((self.base / "zfs-sqlite/example.sqlite").read_bytes(), self.file.read_bytes())
        self.assertFalse((self.base / "zfs-home/example.sqlite").exists())
        self.assertFalse((self.base / "zfs-sqlite/ordinary").exists())
        sql.rename(self.store / "away")
        run("run", ok=False)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Storage)
    if backup:
        suite.addTest(Backup("test_separate_restores"))
    sys.exit(not unittest.TextTestRunner().run(suite).wasSuccessful())

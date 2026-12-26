import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import backup
from test_backup import Mirror


class Remote(Mirror):
    def get(self, rel, size):
        return (self.root / rel).read_bytes()


@unittest.skipUnless(shutil.which("restic"), "requires restic")
class DirectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "documents"
        self.source.mkdir()
        self.folder = self.root / "state" / "ssh"
        self.folder.mkdir(parents=True)
        self.store = Remote(self.root / "cloud")
        self.store.fail = False
        self.cfg = dict(mode="direct", sources=[str(self.source)], local_reserve_gib=0)
        self.enterContext(patch.dict(os.environ, RESTIC_PASSWORD=secrets.token_hex(24)))
        self.enterContext(patch.object(backup, "backend", return_value=self.store))

    def run_job(self, action="snapshot"):
        backup.work(self.folder, self.cfg, action)
        return backup.report(self.folder)["confirmed"]

    def test_incremental_restore_without_state(self):
        f = self.source / "notes.txt"
        (self.source / "same.bin").write_bytes(os.urandom(3 * 1024**2))
        ids = []
        for i in range(3):
            if i == 2:
                f.unlink()
            else:
                f.write_text(str(i))
            row = self.run_job()
            ids.append(row["id"])
            self.assertEqual(self.store.calls[-1], "snapshots/" + row["id"])
            if i:
                self.assertLess(row["bytes"], 1024**2)
        self.run_job("sync")
        self.run_job("check")
        self.assertFalse((self.folder / "repo").exists())
        self.assertFalse((self.folder / "upload.partial").exists())
        with self.assertRaises(backup.Problem):
            backup.work(self.folder, dict(self.cfg, mode="mirror"), "snapshot")
        # Windows scanners may briefly hold files after Restic exits.
        for original, destination in ((self.folder, "unused"), (self.source, "offline")):
            for attempt in range(8):
                try:
                    original.rename(self.root / destination)
                    break
                except PermissionError:
                    if attempt == 7:
                        raise
                    time.sleep(.1 * (attempt + 1))
            self.assertFalse(original.exists())
        for i, sid in enumerate(ids):
            dst = self.root / str(i)
            subprocess.run(["restic", "--no-cache", "-r", self.store.root, "restore",
                            sid, "--verify", "--target", dst], check=True, capture_output=True)
            files = list(dst.rglob("notes.txt"))
            self.assertEqual([x.read_text() for x in files], [str(i)] if i < 2 else [])

    def test_database_limit_and_missing_cloud(self):
        db = self.source / "app.db"
        connection = sqlite3.connect(db)
        connection.execute("CREATE TABLE sample (v)")
        connection.close()
        self.cfg.update(sqlite=[str(db)], sqlite_limit_gib=0)
        with self.assertRaisesRegex(backup.Problem, "sqlite_staging_limit"):
            self.run_job()
        self.assertIsNone(backup.report(self.folder)["cloud"])
        self.cfg["sqlite_limit_gib"] = 1
        self.run_job()
        self.store.root.rename(self.root / "unavailable")
        with self.assertRaisesRegex(backup.Problem, "remote_config_missing"):
            self.run_job()

    def test_queue_blocks_cutover(self):
        backup.save(self.folder / "queue" / "pending.json",
                    {"id": "f"*64, "time": 1, "files": {}})
        with self.assertRaisesRegex(backup.Problem, "finish_mirror_queue"):
            self.run_job()
        self.assertFalse(self.store.calls)


    def test_interrupted_publish_never_confirms(self):
        (self.source / "data.txt").write_text("one")
        first = self.run_job()
        (self.source / "data.txt").write_text("two changed")
        original = self.store.put

        def fail_snapshot(rel, path):
            if rel.startswith("snapshots/"):
                raise ConnectionError()
            original(rel, path)

        with patch.object(self.store, "put", side_effect=fail_snapshot):
            with self.assertRaises(ConnectionError):
                self.run_job()
        self.assertEqual(backup.report(self.folder)["confirmed"], first)
        self.assertFalse((self.folder / "upload.partial").exists())
        self.assertNotEqual(self.run_job()["id"], first["id"])

    def test_health_boundary(self):
        base = self.folder.parent
        backup.save(self.folder / "started.json", 1000)
        with patch("builtins.print"):
            for age in (86401, 172800, 172801):
                with patch("backup.time.time", return_value=1000+age):
                    self.assertEqual(backup.health(base, {"targets": {"ssh": self.cfg}}),
                                     age > 172800)

    def test_upgrade_keeps_existing_snapshot(self):
        sample = self.source / "history.txt"
        sample.write_text("before")
        first = backup.snapshot(self.folder, dict(self.cfg, mode="mirror"))
        backup.publish(self.folder, self.store)
        self.run_job("check")
        sample.write_text("after")
        second = self.run_job()["id"]
        self.assertNotEqual(first, second)
        self.assertTrue((self.store.root / "snapshots" / first).exists())
        self.assertFalse((self.folder / "repo" / "snapshots" / second).exists())
        self.assertEqual(backup.pending(self.folder), [])

    def test_two_targets_isolate_failure(self):
        bad = dict(self.cfg, sources=[str(self.root / "absent")])
        config = self.root / "settings.json"
        backup.save(config, dict(state_dir=str(self.folder.parent),
                                 targets=dict(baidu=bad, ssh=self.cfg)))
        (self.source / "file").write_text("ok")
        other = Remote(self.root / "other-cloud")
        other.fail = False
        with patch("sys.argv", ["backup.py", "--config", str(config), "snapshot"]), \
                patch.object(backup, "backend", side_effect=lambda f, _: (
                    self.store if f.name == "ssh" else other)):
            self.assertEqual(backup.main(), 1)
        self.assertTrue(backup.report(self.folder)["cloud"])
        self.assertFalse(backup.report(self.folder.parent / "baidu")["cloud"])

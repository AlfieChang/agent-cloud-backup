import datetime
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import backup as b


class Mirror:
    def __init__(self, root):
        self.root = root
        self.fail = True
        self.calls = []

    def put(self, rel, file):
        self.calls.append(rel)
        if self.fail and rel.startswith("data/"):
            self.fail = False
            raise ConnectionError()
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.read_bytes() != file.read_bytes():
            raise FileExistsError()
        shutil.copyfile(file, target)

    def inventory(self):
        return {f.relative_to(self.root).as_posix(): f.stat().st_size
                for f in self.root.rglob("*") if f.is_file()}


class Tests(unittest.TestCase):
    def test_due(self):
        now = datetime.datetime(2025, 2, 1, 12).timestamp()
        self.assertTrue(b.due(now-86400, now, 600))
        self.assertFalse(b.due(now-86400, now, 10))
        self.assertFalse(b.due(now-3600, now, 700))
        self.assertTrue(b.due(now-130000, now, 0))

    def test_invalid_roots(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            cfg = p / "cfg.json"
            b.save(cfg, {"state_dir": str(p / "state"),
                         "targets": {"ssh": {"sources": [str(p)]}}})
            with self.assertRaises(b.Problem):
                b.settings(cfg)

    @unittest.skipUnless(shutil.which("restic"), "install restic to run the integration test")
    def test_real_snapshots_retry_restore(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "RESTIC_PASSWORD": secrets.token_hex(32)}):
            root = Path(tmp)
            src = root / "notes"
            src.mkdir()
            (src / "hello.md").write_bytes(b"one")
            (src / ".env").write_bytes(b"exclude")
            (src / "sample.wav").write_bytes(b"media")
            src_db = src / "live.db"
            db = sqlite3.connect(src_db)
            db.execute("CREATE TABLE records (item TEXT)")
            db.commit()
            db.close()
            folder = root / "state" / "ssh"
            folder.mkdir(parents=True)
            cfg = {"sources": [str(src)], "profile": "core", "local_reserve_gib": 0,
                   "sqlite": [str(src_db)]}
            b.snapshot(folder, cfg)
            store = Mirror(root / "cloud")
            with self.assertRaises(ConnectionError):
                b.publish(folder, store)
            self.assertFalse(any(x.startswith("snapshots/") for x in store.calls))
            (src / "hello.md").write_bytes(b"second")
            sid = b.snapshot(folder, cfg)
            self.assertEqual(len(b.pending(folder)), 2)
            b.publish(folder, store)
            self.assertEqual(len(b.pending(folder)), 0)
            self.assertEqual(store.calls[-1], "snapshots/" + sid)
            pack = next((store.root / "data").glob("*/*"))
            pack.unlink()
            b.audit(folder, store)
            self.assertTrue(b.pending(folder))
            b.publish(folder, store)
            self.assertTrue(pack.exists())
            env = {k:v for k,v in os.environ.items() if not k.startswith("RESTIC_")}
            env["RESTIC_PASSWORD"] = os.environ["RESTIC_PASSWORD"]
            cmd = ["restic", "--no-cache", "-r", store.root]
            subprocess.run(cmd+["check", "--read-data"], check=True, env=env, stdout=subprocess.PIPE)
            dest = root / "recover"
            subprocess.run(cmd+["restore", sid, "--target", dest, "--verify"],
                           check=True, env=env, stdout=subprocess.PIPE)
            self.assertEqual(next(dest.rglob("hello.md")).read_bytes(), b"second")
            self.assertTrue(next(dest.rglob("consistent-0.sqlite")).exists())
            for name in [".env", "sample.wav", "live.db"]:
                self.assertFalse(list(dest.rglob(name)))

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_dpapi(self):
        from baidu import _dpapi
        data = os.urandom(32)
        self.assertEqual(_dpapi(_dpapi(data, True), False), data)

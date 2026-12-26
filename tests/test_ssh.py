"""Offline SSH contract tests. No credentials, external hosts or ssh executable."""

from pathlib import Path
import io
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from ssh_store import SSHStore, _REMOTE


class SSHTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.obj = self.home / "source"
        self.obj.write_bytes(b"payload\x00\n")
        self.cfg = dict(host="storage", folder="archive", reserve_gib=0)
        self.store = SSHStore(self.cfg, self.home)
        self.addCleanup(self.store.close)

    def test_validation_before_connecting(self):
        for name in ("../x", "-oX", "/x", "a b", "a;b", "a\\b", ".", "a\nb", ""):
            with self.assertRaises(ValueError):
                SSHStore(dict(self.cfg, host=name), self.home)
            with self.assertRaises(ValueError):
                SSHStore(dict(self.cfg, folder=name), self.home)
        for rel in ("x//y", "x/../y", "/etc", "bad\\path", "x/.hidden"):
            with self.assertRaises(ValueError):
                self.store.put(rel, self.obj)
        with self.assertRaises(ValueError):
            SSHStore(dict(self.cfg, reserve_gib=-1), self.home)
        self.assertIn("StrictHostKeyChecking=yes", self.store._command())
        compile(_REMOTE, "<remote>", "exec")

    def test_send_then_skip_and_inventory(self):
        p = Mock()
        p.stdin = io.BytesIO()
        p.stdout = io.BytesIO(b'"ready"\n"send"\n"ok"\n"ok"\n["pack",9]\n"done"\n')
        with patch("ssh_store.subprocess.Popen", return_value=p) as start:
            self.store.put("pack", self.obj)
            self.store.put("pack", self.obj)
            self.assertEqual(self.store.inventory(), {"pack": 9})
            self.assertEqual(p.stdin.getvalue().count(self.obj.read_bytes()), 1)
            self.assertEqual(start.call_count, 1)

    def test_binary_read(self):
        proc = Mock()
        proc.stdin = io.BytesIO()
        proc.stdout = io.BytesIO(b'"ready"\n"read"\nabc\x00\n')
        with patch("ssh_store.subprocess.Popen", return_value=proc):
            self.assertEqual(self.store.get("keys/test", 5), b"abc\x00\n")
        self.assertIn(b'"read": ["keys", "test"]', proc.stdin.getvalue())

    def test_missing_ack_is_an_error(self):
        p = Mock()
        p.stdin = io.BytesIO()
        p.stdout = io.BytesIO(b'"ready"\n"send"\n')
        with patch("ssh_store.subprocess.Popen", return_value=p):
            with self.assertRaises(ConnectionError):
                self.store.put("config", self.obj)
        self.assertIsNone(self.store.proc)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux peer required")
    def test_real_receiver_in_temporary_home(self):
        code = _REMOTE.replace('os.path.expanduser("~")', repr(str(self.home)))
        with patch.object(self.store, "_command", return_value=[sys.executable, "-I", "-u", "-c", code]):
            rel = "data/ab/object"
            target = self.home / "archive" / rel
            self.store.put(rel, self.obj)
            self.store.put(rel, self.obj)
            self.assertEqual(self.store.inventory(), {rel: 9})
            self.assertEqual(self.store.get(rel, 9), self.obj.read_bytes())
            self.obj.write_bytes(b"changed!!")
            with self.assertRaises(FileExistsError):
                self.store.put(rel, self.obj)
            self.assertEqual(target.read_bytes(), b"payload\x00\n")
            (self.home / "archive" / "escape").symlink_to(self.home)
            with self.assertRaises(OSError):
                self.store.put("escape/out", self.obj)
            self.assertFalse((self.home / "out").exists())
            self.store.reserve = 2**63
            with self.assertRaisesRegex(OSError, "reserve"):
                self.store.put("index/x", self.obj)
            self.assertFalse((self.home / "archive/index/x").exists())


if __name__ == "__main__":
    unittest.main()

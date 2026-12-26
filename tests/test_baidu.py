"""Offline contract tests. All network access and device login are mocked."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import baidu


class BackendTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = dict(app_name="Example", folder="测试备份", app_key_env="DUMMY_APP",
                        secret_key_env="DUMMY_SECRET")
        self.client = baidu.Baidu(self.cfg, self.root)
        self.file = self.root / "fixture"
        self.file.write_bytes(b"hello")
        self.tokens = dict(access_token="temporary", refresh_token="example", expires_in=3600)
        baidu._save(self.client.cache, self.tokens)
        http = patch("baidu._request")
        self.request = http.start()
        self.addCleanup(http.stop)

    def test_unsafe_paths(self):
        for value in ("../outside", "/abs", "aa//bb", "a\\b", "a/.", "bad:drive", "%2e%2e"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.client.put(value, self.file)
        self.request.assert_not_called()

    def test_multipart(self):
        def response(endpoint, query, form=None, **kwargs):
            if endpoint == baidu.UPLOAD:
                block = (b"hell", b"o")[query["partseq"]]
                self.assertIn(b"\r\n\r\n" + block + b"\r\n", kwargs["body"])
                return dict(md5=hashlib.md5(block, usedforsecurity=False).hexdigest())
            self.assertEqual(form["rtype"], 0)
            if query["method"] == "precreate":
                self.assertEqual(len(json.loads(form["block_list"])), 2)
                return dict(block_list=[0, 1], uploadid="example")
            return form

        self.request.side_effect = response
        with patch.object(baidu, "CHUNK", 4):
            self.client.put("data/aa/pack", self.file)
        self.assertEqual(sum(c.args[0] == baidu.UPLOAD for c in self.request.call_args_list), 2)

    def test_conflict(self):
        item = dict(path=self.client.base + "/config", size=5, fs_id=1, isdir=0)
        for remote in [b"hello", b"other"]:
            self.client.dirs.clear()
            self.request.side_effect = [baidu.BaiduError(-8), baidu.BaiduError(-8),
                                        dict(list=[item]), dict(list=[dict(
                                            dlink="https://d.pcs.baidu.com/test")]), remote]
            if remote == b"hello":
                self.client.put("config", self.file)
            else:
                with self.assertRaisesRegex(baidu.BaiduError, "conflict"):
                    self.client.put("config", self.file)

    def test_read_by_id(self):
        item = dict(path=self.client.base + "/config", size=5, fs_id=42, isdir=0)
        link = dict(list=[dict(dlink="https://d.pcs.baidu.com/test")])
        self.request.side_effect = [dict(list=[item]), link, b"hello", link, b"x"]
        self.client.inventory()
        self.assertEqual(self.client.get("config", 5), b"hello")
        with self.assertRaises(baidu.BaiduError):
            self.client.get("config", 5)

    def test_inventory(self):
        directory = self.client.base + "/data"
        self.request.side_effect = [dict(list=[dict(path=directory, isdir=1)]),
                                    dict(list=[dict(path=directory + "/pack", isdir=0, size=10)])]
        self.assertEqual(self.client.inventory(), {"data/pack": 10})

    @patch.dict(os.environ, DUMMY_APP="sample", DUMMY_SECRET="example")
    def test_device_and_refresh(self):
        self.request.side_effect = [
            dict(user_code="TEST", device_code="sample", expires_in=300),
            baidu.BaiduError("authorization_pending"), baidu.BaiduError("slow_down"),
            dict(self.tokens, expires_in=5), dict(self.tokens, access_token="renewed")]
        with patch("baidu.webbrowser.open"), patch("baidu.time.sleep"), patch("builtins.print"), \
                patch("getpass.getpass", side_effect=["sample", "example"]):
            baidu.authorize(self.cfg, self.root)
        self.assertEqual(self.client._token(), "renewed")
        self.assertEqual(self.client._token(), "renewed")
        if os.name == "nt":
            self.assertNotIn(b"renewed", self.client.cache.read_bytes())
        else:
            self.assertEqual(self.client.cache.stat().st_mode & 0o077, 0)


if __name__ == "__main__":
    unittest.main()

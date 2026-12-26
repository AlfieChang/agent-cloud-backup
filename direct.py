"""Single-writer REST adapter for append-only stores. Never deletes remote data."""
import contextlib
import hashlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
import secrets
import shutil
import threading
import time

import backup as b

MAX_OBJECT = 64 * 1024**2
CACHE = 128 * 1024**2
KEY = re.compile(rf"(data|keys|index|snapshots|locks)/({b.HEX})")
LISTS = {"data/", "keys/", "index/", "snapshots/", "locks/"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def relative(key):
    if key.startswith("data/"):
        return "data/" + key[5:7] + "/" + key[5:]
    return key


class Repository:
    def __init__(self, folder, store, floor):
        self.folder, self.store, self.floor = folder, store, floor
        self.io = threading.Lock()
        self.meta = threading.RLock()
        self.cache, self.locks = {}, {}
        self.sizes = {}
        self.pending = None
        self.writable = False
        self.count = self.total = self.cached = 0
        self.started = time.time()
        self.progress_at = 0
        self.inventory = store.inventory()
        for rel, size in self.inventory.items():
            key = "data/" + rel.split("/")[-1] if rel.startswith("data/") else rel
            if rel.startswith("locks/"):
                raise b.Problem("remote_lock_present")
            if key != "config" and not KEY.fullmatch(key):
                continue
            if relative(key) != rel or not 0 < size <= MAX_OBJECT:
                raise b.Problem("invalid_or_oversized_object")
            self.sizes[key] = size

    def progress(self, force=False):
        now = time.time()
        if force or now - self.progress_at > 45:
            b.save(self.folder / "progress.json", {
                "time": now, "objects": self.count, "bytes": self.total})
            self.progress_at = now

    def get(self, key):
        with self.io:
            if key in self.cache:
                return self.cache[key]
            size = self.sizes[key]
            data = self.store.get(relative(key), size)
            if len(data) != size or (key != "config" and digest(data) != key.split("/")[1]):
                raise b.Problem("remote_checksum_mismatch")
            while self.cached + size > CACHE:
                self.cached -= len(self.cache.pop(next(iter(self.cache))))
            self.cache[key] = data
            self.cached += size
            self.progress()
            return data

    def upload(self, key, data):
        if not 0 < len(data) <= MAX_OBJECT:
            raise b.Problem("object_size_limit")
        with self.io:
            if shutil.disk_usage(self.folder).free < self.floor + len(data):
                raise b.Problem("low_space")
            path = self.folder / "upload.partial"
            try:
                with path.open("xb") as stream:
                    stream.write(data)
                self.store.put(relative(key), path)
                if self.store.get(relative(key), len(data)) != data:
                    raise b.Problem("upload_readback_failed")
            finally:
                path.unlink(missing_ok=True)
            with self.meta:
                self.sizes[key] = len(data)
            self.count += 1
            self.total += len(data)
            self.progress(True)

    def prepare(self, action):
        folder = self.folder
        pin = folder / "direct-config.json"
        # A failed first upload must resume with the same key and config.
        seed = folder / "seed"
        if "config" not in self.sizes:
            if action != "snapshot" or pin.exists() or (folder / "repo").exists():
                raise b.Problem("remote_config_missing")
            if not (seed / "config").exists():
                if self.inventory or seed.exists():
                    raise b.Problem("nonempty_destination")
                b.rest(folder, "init", repo=seed)
            keys = list((seed / "keys").iterdir())
            if len(keys) != 1 or set(self.inventory) - {"keys/" + keys[0].name}:
                raise b.Problem("unexpected_seed")
            self.upload("keys/" + keys[0].name, keys[0].read_bytes())
            self.upload("config", (seed / "config").read_bytes())
        identity = digest(self.get("config"))
        if pin.exists():
            if identity != b.read(pin):
                raise b.Problem("destination_changed")
        else:
            if seed.exists() and digest((seed / "config").read_bytes()) != identity:
                raise b.Problem("seed_mismatch")
            local = folder / "repo"
            if local.exists():
                if b.sha(local / "config") != identity:
                    raise b.Problem("different_repository")
                for path in (local / "snapshots").iterdir():
                    if "snapshots/" + path.name not in self.sizes:
                        raise b.Problem("local_only_snapshot")
        last = b.read(folder / "direct.json", {})
        if last and "snapshots/" + last["id"] not in self.sizes:
            raise b.Problem("missing_last_snapshot")
        return identity

    def commit(self, sid):
        if not self.pending or self.pending[0] != "snapshots/" + sid:
            raise b.Problem("missing_snapshot")
        self.upload(*self.pending)
        b.save(self.folder / "direct.json", {"id": sid, "time": time.time(), "started": self.started,
                                            "objects": self.count, "bytes": self.total})


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # The path contains a per-process capability.

    def reply(self, code, data=b"", size=None, content_range=None, listing=False):
        self.send_response(code)
        self.send_header("Content-Length", str(len(data) if size is None else size))
        if listing:
            self.send_header("Content-Type", "application/vnd.x.restic.rest.v2")
        if content_range:
            self.send_header("Content-Range", content_range)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def handle_request(self):
        if not self.path.startswith(self.server.prefix):
            return self.reply(403)
        key = self.path[len(self.server.prefix):].split("?")[0]
        repo = self.server.repo
        try:
            if key in LISTS and self.command == "GET":
                with repo.meta:
                    rows = [{"name": k.split("/")[1], "size": n}
                            for k, n in repo.sizes.items() if k.startswith(key)]
                return self.reply(200, json.dumps(rows).encode(), listing=True)
            if key != "config" and not KEY.fullmatch(key):
                return self.reply(404)
            is_lock = key.startswith("locks/")
            if self.command == "DELETE":
                if not is_lock:
                    return self.reply(403)
                with repo.meta:
                    repo.locks.pop(key, None)
                    repo.sizes.pop(key, None)
                return self.reply(200)
            if self.command == "POST":
                if not is_lock and (not repo.writable or not key.startswith(
                        ("data/", "index/", "snapshots/"))):
                    return self.reply(403)
                length = int(self.headers.get("Content-Length", "-1"))
                if not 0 < length <= (65536 if is_lock else MAX_OBJECT):
                    return self.reply(413)
                data = self.rfile.read(length)
                if len(data) != length or digest(data) != key.split("/")[1]:
                    return self.reply(400)
                if is_lock:
                    with repo.meta:
                        repo.locks[key] = data
                        repo.sizes[key] = length
                elif key.startswith("snapshots/"):
                    repo.pending = key, data
                elif key in repo.sizes:
                    if repo.get(key) != data:
                        return self.reply(409)
                else:
                    repo.upload(key, data)
                return self.reply(200)
            with repo.meta:
                if key not in repo.sizes:
                    return self.reply(404)
                if self.command == "HEAD":
                    return self.reply(200, size=repo.sizes[key])
                data = repo.locks.get(key)
            if data is None:
                data = repo.get(key)
            if "Range" in self.headers:
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers["Range"])
                if not match:
                    return self.reply(416)
                start, end = int(match[1]), int(match[2] or len(data)-1)
                if not 0 <= start <= end < len(data):
                    return self.reply(416)
                return self.reply(206, data[start:end+1],
                                  content_range=f"bytes {start}-{end}/{len(data)}")
            return self.reply(200, data)
        except Exception:
            with contextlib.suppress(OSError):
                self.reply(500)

    do_HEAD = do_GET = do_POST = do_DELETE = handle_request


@contextlib.contextmanager
def endpoint(repo):
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = False
        server.repo = repo
        server.prefix = "/" + secrets.token_hex(32) + "/"
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield f"rest:http://127.0.0.1:{server.server_port}{server.prefix}"
        finally:
            server.shutdown()
            thread.join()


def run(folder, cfg, action):
    floor = int(float(cfg.get("local_reserve_gib", 5)) * b.GIB)
    if floor < 0 or shutil.disk_usage(folder).free < floor:
        raise b.Problem("low_space")
    if b.pending(folder):
        raise b.Problem("finish_mirror_queue_first")
    if action == "snapshot":
        # The caller owns both worker locks. Clean interrupted SQLite staging
        # only when it consists entirely of known generated files.
        for stale in folder.glob("metadata-direct-*"):
            if stale.is_symlink() or stale.resolve().parent != folder.resolve() or not stale.is_dir():
                continue
            for path in stale.iterdir():
                if path.is_file() and re.fullmatch(
                        r"restore-map\.json|consistent-\d+\.sqlite(?:-wal|-shm|-journal)?", path.name):
                    path.unlink()
            if not any(stale.iterdir()):
                stale.rmdir()
    (folder / "upload.partial").unlink(missing_ok=True)
    store = b.backend(folder, cfg)
    try:
        repo = Repository(folder, store, floor)
        identity = repo.prepare(action)
        with endpoint(repo) as url:
            pin = folder / "direct-config.json"
            if not pin.exists():
                b.rest(folder, "snapshots", "--json", repo=url)
                b.save(pin, identity)
            if action == "snapshot":
                repo.writable = True
                sid = b.snapshot(folder, cfg, remote=url)
                repo.commit(sid)
                print(folder.name, "confirmed", sid)
            elif action == "sync":
                last = b.read(folder / "direct.json")
                if last:
                    repo.get("snapshots/" + last["id"])
            elif action in ("check", "audit"):
                b.rest(folder, "check", *(["--read-data"] if action == "check" else []), repo=url)
                print(folder.name, "verified", action)
    finally:
        if hasattr(store, "close"):
            store.close()

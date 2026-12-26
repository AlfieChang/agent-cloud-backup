"""Baidu Netdisk device authorization and append-only encrypted object transport."""

import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser


OAUTH = "https://openapi.baidu.com/oauth/2.0/"
FILE = "https://pan.baidu.com/rest/2.0/xpan/file"
META = "https://pan.baidu.com/rest/2.0/xpan/multimedia"
UPLOAD = "https://d.pcs.baidu.com/rest/2.0/pcs/superfile2"
CHUNK = 4 * 1024 * 1024


class BaiduError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(f"Baidu API error ({code})")


def _part(name):
    if (not isinstance(name, str) or not re.fullmatch(r"[\w. -]{1,128}", name)
            or name != name.strip(" .")):
        raise ValueError("Invalid remote path component")
    return name


def _relative(path):
    return "/".join(_part(piece) for piece in path.split("/"))


def _credentials(cfg, cache=None, interactive=False):
    if os.name == "nt" and cache is not None:
        private = cache.with_suffix(".dat")
        if interactive:
            import getpass
            key = getpass.getpass("Baidu AppKey: ")
            secret = getpass.getpass("Baidu SecretKey: ")
            if not key or not secret:
                raise BaiduError("missing app credentials")
            return key, secret
        if private.exists():
            return json.loads(_dpapi(private.read_bytes(), False))
    try:
        key, secret = (os.environ[cfg[k]] for k in ("app_key_env", "secret_key_env"))
        if not key or not secret:
            raise KeyError()
        return key, secret
    except KeyError:
        raise BaiduError("missing app credentials") from None


def _dpapi(data, encrypt):
    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("ptr", ctypes.c_void_p)]

    buf = ctypes.create_string_buffer(data)
    src = Blob(len(data), ctypes.addressof(buf))
    dst = Blob()
    lib = ctypes.windll.crypt32
    crypt = lib.CryptProtectData if encrypt else lib.CryptUnprotectData
    if not crypt(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise BaiduError("DPAPI unavailable for this user")
    try:
        return ctypes.string_at(dst.ptr, dst.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.ptr))


def _cache(cfg, state):
    app = _part(cfg["app_name"])
    _part(cfg["folder"])
    suffix = hashlib.sha256(app.encode()).hexdigest()[:16]
    return Path(state) / f"baidu-{suffix}.token"


def _save(path, response, previous=None):
    if not response.get("access_token") or not (response.get("refresh_token") or previous):
        raise BaiduError("invalid token response")
    value = dict(access=response["access_token"], refresh=response.get("refresh_token") or previous,
                 expires=time.time() + int(response["expires_in"]))
    data = json.dumps(value).encode()
    if os.name == "nt":
        data = _dpapi(data, True)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="baidu-", suffix=".token")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return value


def _load(path):
    if path.is_symlink() or not path.is_file():
        raise BaiduError("authorization required")
    if os.name != "nt":
        info = path.stat()
        if stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.getuid():
            raise BaiduError("unsafe token permissions")
    raw = path.read_bytes()
    return json.loads(_dpapi(raw, False) if os.name == "nt" else raw)


def _trusted(url):
    parts = urllib.parse.urlsplit(url)
    return (parts.scheme == "https" and parts.hostname and
            parts.hostname.endswith((".baidu.com", ".baidupcs.com")))


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _trusted(newurl):
            raise BaiduError("unsafe redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _request(endpoint, query, form=None, body=None, content_type=None, limit=None):
    if not _trusted(endpoint):
        raise BaiduError("unsafe endpoint")
    try:
        url = endpoint + ("&" if "?" in endpoint else "?") + urllib.parse.urlencode(query)
        headers = {"User-Agent": "pan.baidu.com"}
        if content_type:
            headers["Content-Type"] = content_type
        if form is not None:
            body = urllib.parse.urlencode(form).encode()
        req = urllib.request.Request(url, body, headers)
        try:
            response = urllib.request.build_opener(_Redirect).open(req, timeout=120)
        except urllib.error.HTTPError as exc:
            if not endpoint.startswith(OAUTH):
                raise BaiduError(exc.code) from None
            response = exc
        with response:
            if limit is not None:
                return response.read(limit)
            result = json.load(response)
        if not isinstance(result, dict):
            raise ValueError()
        code = result.get("errno") or result.get("error_code") or result.get("error")
        if code:
            if not isinstance(code, int) and code not in ("authorization_pending", "slow_down"):
                code = "authorization rejected"
            raise BaiduError(code)
        return result
    except BaiduError:
        raise
    except Exception:
        raise BaiduError("network or response failure") from None


def authorize(cfg: dict, state: Path) -> None:
    """Interactive setup. Keep this terminal private until the code expires."""
    path = _cache(cfg, state)
    key, secret = _credentials(cfg, path, interactive=True)
    info = _request(OAUTH + "device/code", dict(response_type="device_code",
                                              client_id=key, scope="basic,netdisk"))
    print("Open https://openapi.baidu.com/device and enter this one-time code:",
          info["user_code"], flush=True)
    webbrowser.open("https://openapi.baidu.com/device")
    deadline = time.monotonic() + int(info["expires_in"])
    interval = max(5, int(info.get("interval", 5)))
    while time.monotonic() + interval < deadline:
        time.sleep(interval)
        try:
            token = _request(OAUTH + "token", {}, dict(grant_type="device_token",
                             code=info["device_code"], client_id=key, client_secret=secret))
        except BaiduError as exc:
            if exc.code == "slow_down":
                interval += 5
            elif exc.code != "authorization_pending":
                raise
            continue
        if os.name == "nt":
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(_dpapi(json.dumps([key, secret]).encode(), True))
            tmp.replace(path.with_suffix(".dat"))
        _save(path, token)
        return
    raise BaiduError("device code expired")


class Baidu:
    def __init__(self, cfg: dict, state: Path):
        self.cache = _cache(cfg, state)
        self.cfg = cfg
        self.base = f"/apps/{cfg['app_name']}/{cfg['folder']}"
        self.dirs = set()
        self.ids = {}

    def _token(self):
        entry = _load(self.cache)
        if time.time() + 600 >= entry["expires"]:
            key, secret = _credentials(self.cfg, self.cache)
            response = _request(OAUTH + "token", {}, dict(grant_type="refresh_token",
                                refresh_token=entry["refresh"], client_id=key, client_secret=secret))
            entry = _save(self.cache, response, entry["refresh"])
        return entry["access"]

    def _api(self, method, form=None, *, endpoint=FILE, **query):
        return _request(endpoint, dict(method=method, access_token=self._token(), **query), form)

    def _children(self, directory):
        start = 0
        while True:
            entries = self._api("list", dir=directory, start=start, limit=1000)["list"]
            yield from entries
            if len(entries) < 1000:
                return
            start += len(entries)

    def _mkdir(self, directory):
        if directory in self.dirs:
            return
        try:
            self._api("create", dict(path=directory, size=0, isdir=1, rtype=0))
        except BaiduError as exc:
            if exc.code != -8:
                raise
        self.dirs.add(directory)

    def inventory(self) -> dict[str, int]:
        result = {}
        stack = [self.base]
        while stack:
            directory = stack.pop()
            try:
                for obj in self._children(directory):
                    path = obj["path"]
                    if path.rpartition("/")[0] != directory:
                        raise BaiduError("unexpected parent path")
                    rel = _relative(path[len(self.base) + 1:])
                    if obj["isdir"]:
                        stack.append(path)
                    else:
                        result[rel] = int(obj["size"])
                        if "fs_id" in obj:
                            self.ids[rel] = obj["fs_id"]
            except BaiduError as exc:
                if not (directory == self.base and exc.code == -9):
                    raise
        return result

    def get(self, rel, size):
        target = self.base + "/" + _relative(rel)
        if rel not in self.ids:
            folder = target.rpartition("/")[0]
            item = next((x for x in self._children(folder) if x["path"] == target), None)
            if not item or item["isdir"] or int(item["size"]) != size:
                raise BaiduError("remote object unavailable")
            self.ids[rel] = item["fs_id"]
        return self._download(self.ids[rel], size)

    def _download(self, file_id, size):
        meta = self._api("filemetas", endpoint=META, fsids=json.dumps([file_id]), dlink=1)
        url = meta["list"][0]["dlink"]
        if url.startswith("http://"):
            url = "https://" + url[7:]
        data = _request(url, {"access_token": self._token()}, limit=size + 1)
        if len(data) != size:
            raise BaiduError("short read")
        return data

    def _verify_existing(self, target, data):
        folder = target.rpartition("/")[0]
        item = next((x for x in self._children(folder) if x["path"] == target), None)
        if not item or item["isdir"] or int(item["size"]) != len(data):
            raise BaiduError("remote conflict")
        remote = self._download(item["fs_id"], len(data))
        if remote != data:
            raise BaiduError("remote conflict")

    def put(self, rel: str, file: Path):
        rel = _relative(rel)
        target = self.base + "/" + rel
        data = Path(file).read_bytes()
        if not data:
            raise BaiduError("empty repository object")
        directory = self.base
        self._mkdir(directory)
        for part in rel.split("/")[:-1]:
            directory += "/" + part
            self._mkdir(directory)
        try:
            self._upload(target, data)
        except BaiduError as exc:
            if exc.code != -8:
                raise
            self._verify_existing(target, data)

    def _upload(self, target, data):
        # Baidu requires MD5 for the transport protocol. Existing objects are compared bytewise.
        hashes = [hashlib.md5(data[i:i+CHUNK], usedforsecurity=False).hexdigest()
                  for i in range(0, len(data), CHUNK)]
        form = dict(path=target, isdir=0, size=len(data), rtype=0,
                    block_list=json.dumps(hashes, separators=(",", ":")))
        pre = self._api("precreate", dict(form, autoinit=1))
        if pre.get("return_type") == 2:
            self._verify_existing(target, data)
            return
        uid = pre["uploadid"]
        for part in pre["block_list"]:
            i = int(part)
            if not 0 <= i < len(hashes):
                raise BaiduError("invalid block index")
            boundary = secrets.token_hex(20)
            body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                    'filename="pack"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()
            body += data[i*CHUNK:(i+1)*CHUNK] + f"\r\n--{boundary}--\r\n".encode()
            q = dict(method="upload", access_token=self._token(), type="tmpfile",
                     path=target, uploadid=uid, partseq=i)
            reply = _request(UPLOAD, q, body=body,
                             content_type="multipart/form-data; boundary=" + boundary)
            if reply.get("md5") != hashes[i]:
                raise BaiduError("block verification failed")
        obj = self._api("create", dict(form, uploadid=uid))
        if obj.get("path") != target or int(obj.get("size", -1)) != len(data):
            raise BaiduError("upload verification failed")

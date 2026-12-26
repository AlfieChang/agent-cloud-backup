"""Append-only transport for encrypted objects over a single OpenSSH connection.

The Linux peer needs Python 3.8+ and a filesystem with hard links. The SSH
alias, authentication and verified host key belong to the user's SSH setup.
No credentials are passed on the command line. One writer per store.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess


def _component(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[\w][\w.-]{0,159}", value):
        raise ValueError("Expected a single safe name")
    if len(value.encode("utf-8")) > 255 or value.endswith("."):
        raise ValueError("Invalid name length or suffix")
    return value


def _parts(path: str) -> list[str]:
    if not isinstance(path, str) or len(path) > 2048:
        raise ValueError("Invalid object path")
    return [_component(part) for part in path.split("/")]


# Every remote path is supplied over stdin as JSON. Only this fixed code
# goes through the remote shell. Open against pinned parent descriptors so
# even a concurrent directory-to-symlink swap cannot redirect an operation.
_REMOTE = r"""
import hashlib, json, os, re, secrets, stat, sys

inp = sys.stdin.buffer
directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
os.umask(0o077)

def reply(message):
    print(json.dumps(message), flush=True)

def child(parent, name):
    if not re.fullmatch(r"[\w][\w.-]{0,159}", name):
        raise ValueError()
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
        os.fsync(parent)
    except FileExistsError:
        pass
    return os.open(name, directory, dir_fd=parent)

def walk(parent, prefix):
    for name in os.listdir(parent):
        if name.startswith("."):
            continue
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            fd = os.open(name, directory, dir_fd=parent)
            try:
                walk(fd, prefix + name + "/")
            finally:
                os.close(fd)
        elif stat.S_ISREG(info.st_mode):
            reply([prefix + name, info.st_size])

def verify(parent, name, size, expected):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            return False
        digest = hashlib.sha256()
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
        return digest.hexdigest() == expected

def receive(parent, name, size, digest, reserve):
    if not re.fullmatch(r"[\w][\w.-]{0,159}", name):
        raise ValueError()
    try:
        matched = verify(parent, name, size, digest)
    except FileNotFoundError:
        pass
    else:
        return "ok" if matched else "conflict"
    space = os.fstatvfs(parent)
    if space.f_bavail * space.f_frsize < size + reserve:
        return "space"
    temp = ".partial-" + secrets.token_hex(16)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as out:
            reply("send")
            remaining = size
            while remaining:
                block = inp.read(min(remaining, 1024 * 1024))
                if not block:
                    raise EOFError()
                out.write(block)
                remaining -= len(block)
            out.flush()
            os.fsync(fd)
        if not verify(parent, temp, size, digest):
            return "checksum"
        try:
            os.link(temp, name, src_dir_fd=parent, dst_dir_fd=parent,
                    follow_symlinks=False)
        except FileExistsError:
            if not verify(parent, name, size, digest):
                return "conflict"
    finally:
        os.unlink(temp, dir_fd=parent)
        os.fsync(parent)
    return "ok"

def main():
    folder, reserve = json.loads(inp.readline())
    home = os.open(os.path.expanduser("~"), directory)
    root = child(home, folder)
    os.close(home)
    reply("ready")
    for raw in inp:
        request = json.loads(raw)
        if request == "list":
            walk(root, "")
            reply("done")
            continue
        if isinstance(request, dict) and "read" in request:
            parts = request["read"]
            parent = os.dup(root)
            try:
                for name in parts[:-1]:
                    if not re.fullmatch(r"[\w][\w.-]{0,159}", name):
                        raise ValueError()
                    nxt = os.open(name, directory, dir_fd=parent)
                    os.close(parent)
                    parent = nxt
                if not re.fullmatch(r"[\w][\w.-]{0,159}", parts[-1]):
                    raise ValueError()
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                with os.fdopen(fd, "rb") as source:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_size != request["size"]:
                        raise ValueError()
                    reply("read")
                    for block in iter(lambda: source.read(1024 * 1024), b""):
                        sys.stdout.buffer.write(block)
                    sys.stdout.buffer.flush()
            finally:
                os.close(parent)
            continue
        parts, size, digest = request
        parent = os.dup(root)
        try:
            for name in parts[:-1]:
                nxt = child(parent, name)
                os.close(parent)
                parent = nxt
            reply(receive(parent, parts[-1], size, digest, reserve))
        finally:
            os.close(parent)

try:
    main()
except Exception:
    reply("error")
    sys.exit(1)
"""


class SSHStore:
    def __init__(self, cfg: dict, state: Path):
        host = cfg["host"]
        if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", host):
            raise ValueError("Use a trusted local SSH config alias")
        self.host = host
        self.folder = _component(cfg["folder"])
        reserve = cfg.get("reserve_gib", 2)
        if type(reserve) is not int or reserve < 0:
            raise ValueError("reserve_gib must be a non-negative integer")
        self.reserve = reserve * 2**30
        self.proc = None

    def _command(self):
        return [
            "ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "UpdateHostKeys=no", "-o", "ClearAllForwardings=yes",
            "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
            self.host, "python3 -I -u -c " + shlex.quote(_REMOTE),
        ]

    def _line(self, obj):
        self.proc.stdin.write(json.dumps(obj).encode("ascii") + b"\n")
        self.proc.stdin.flush()

    def _response(self):
        line = self.proc.stdout.readline(32768)
        if not line:
            raise ConnectionError("SSH session ended before acknowledgement")
        try:
            return json.loads(line)
        except (ValueError, UnicodeError):
            raise ConnectionError("Invalid SSH response") from None

    def _start(self):
        if self.proc is None:
            self.proc = subprocess.Popen(
                self._command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._line([self.folder, self.reserve])
            if self._response() != "ready":
                raise ConnectionError("SSH repository unavailable")

    def put(self, rel: str, file: Path):
        parts = _parts(rel)
        with Path(file).open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            digest = hashlib.file_digest(source, "sha256").hexdigest()
            source.seek(0)
            try:
                self._start()
                self._line([parts, size, digest])
                status = self._response()
                if status == "send":
                    remaining = size
                    while remaining:
                        chunk = source.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise OSError("Object changed while being uploaded")
                        self.proc.stdin.write(chunk)
                        remaining -= len(chunk)
                    self.proc.stdin.flush()
                    status = self._response()
            except BaseException:
                self.close()
                raise
        if status == "conflict":
            raise FileExistsError("SSH object conflict")
        if status == "space":
            raise OSError("SSH disk reserve would be violated")
        if status != "ok":
            self.close()
            raise OSError("SSH object failed verification")

    def get(self, rel, size):
        parts = _parts(rel)
        try:
            self._start()
            self._line({"read": parts, "size": size})
            if self._response() != "read":
                raise OSError("SSH object unavailable")
            data = self.proc.stdout.read(size)
            if len(data) != size:
                raise OSError("SSH short read")
            return data
        except BaseException:
            self.close()
            raise

    def inventory(self) -> dict[str, int]:
        files = {}
        try:
            self._start()
            self._line("list")
            while True:
                row = self._response()
                if row == "done":
                    return files
                if (not isinstance(row, list) or len(row) != 2
                        or type(row[1]) is not int or row[1] < 0):
                    raise ConnectionError("Invalid SSH inventory")
                _parts(row[0])
                files[row[0]] = row[1]
        except BaseException:
            self.close()
            raise

    def close(self):
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        finally:
            proc.stdout.close()

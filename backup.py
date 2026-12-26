"""Encrypted snapshots with direct cloud storage or local mirrors."""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime as dt
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

if __name__ == "__main__":
    sys.modules["backup"] = sys.modules[__name__]

TARGETS = ("ssh", "baidu")
GIB = 1024**3
HEX = r"[a-f0-9]{64}"
OBJECT = re.compile(rf"config|(?:index|keys)/{HEX}|data/[a-f0-9]{{2}}/{HEX}")
DEFAULT_EXCLUDES = [
    ".git", ".ssh", ".aws", ".env*", ".npmrc", ".pypirc", "*.p12",
    "*.pfx", "*.pem", "*.key", "id_rsa*", "id_ed25519*", "*cookie*",
    "*credential*", "*secret*", "*token*", "auth.json", "config.toml",
    "node_modules", ".venv", "__pycache__", "Cache", "*.sqlite-wal",
    "*.sqlite-shm", "*.db-wal", "*.db-shm", "Login Data", "Local State",
]
MEDIA = "wav mp3 flac mp4 mkv webm jpg jpeg gif png m4a aac avi mov npy npz stream gcode iso zip rar 7z"
PROFILES = {"full": [], "core": ["*." + ext for ext in MEDIA.split()] +
            ["build", "dist", "target", "coverage", "*.exe", "*.dll"]}


class Problem(Exception):
    """Messages are safe for a terminal or a local status file."""


def read(path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False) as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    tmp = Path(stream.name)
    try:
        for attempt in range(8):
            try:
                tmp.replace(path)
                return
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(.1 * (attempt + 1))
    finally:
        tmp.unlink(missing_ok=True)


@contextlib.contextmanager
def lock(path):
    with path.open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Problem("worker_busy") from None
        yield


def resolve(value):
    p = Path(os.path.expandvars(value)).expanduser()
    if not p.is_absolute():
        raise Problem("absolute_path_required")
    return p.resolve()


def settings(path):
    cfg = read(path)
    if not isinstance(cfg, dict) or not cfg.get("targets"):
        raise Problem("no_targets")
    base = resolve(cfg["state_dir"])
    if base.is_relative_to(Path(__file__).resolve().parent):
        raise Problem("keep_state_outside_checkout")
    if set(cfg["targets"]) - set(TARGETS):
        raise Problem("unknown_target")
    for target in cfg["targets"].values():
        if target.get("mode", "mirror") not in ("mirror", "direct"):
            raise Problem("unknown_mode")
        if target.get("profile", "full") not in PROFILES:
            raise Problem("unknown_profile")
        if not isinstance(target.get("sources"), list) or not target["sources"]:
            raise Problem("no_sources")
        for src in target["sources"]:
            p = resolve(src)
            if base.is_relative_to(p) or p.is_relative_to(base) or path.resolve().is_relative_to(p):
                raise Problem("config_or_state_overlaps_source")
        for db in target.get("sqlite", []):
            if resolve(db).is_relative_to(base):
                raise Problem("database_inside_state")
    return cfg, base


def password(base):
    value = os.getenv("RESTIC_PASSWORD")
    if value:
        return value
    if os.name == "nt" and (base / "password.dat").exists():
        from baidu import _dpapi as protect
        return protect((base / "password.dat").read_bytes(), False).decode()
    raise Problem("set_RESTIC_PASSWORD_or_run_password_on_Windows")


def set_password(base):
    if os.name != "nt":
        raise Problem("use_RESTIC_PASSWORD_on_this_platform")
    from baidu import _dpapi as protect
    if any((base / n / item).exists() for n in TARGETS
           for item in ("repo/config", "seed/config", "direct-config.json")):
        raise Problem("repository_exists_use_original_password")
    secret = getpass.getpass("Backup password: ")
    if not secret or secret != getpass.getpass("Repeat password: "):
        raise Problem("empty_or_mismatched_password")
    with (base / "password.dat").open("xb") as out:
        out.write(protect(secret.encode(), True))


def rest(folder, *args, stream=False, minimum=0, repo=None):
    exe = shutil.which("restic")
    if not exe:
        raise Problem("restic_not_on_PATH")
    env = {k: v for k, v in os.environ.items() if not k.startswith("RESTIC_")}
    env["RESTIC_PASSWORD"] = password(folder.parent)
    options = []
    if isinstance(repo, str):
        options = ["--stuck-request-timeout", "30m", "-o", "rest.connections=2"]
    env.update(TMP=str(folder), TEMP=str(folder), TMPDIR=str(folder))
    cmd = [exe, "--no-cache", *options, "-r", repo or folder / "repo", *args]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=flags, env=env) as child:
        summary = None
        try:
            for line in child.stdout:
                if stream:
                    row = json.loads(line)
                    if row.get("message_type") == "summary":
                        summary = row
                    if shutil.disk_usage(folder).free < minimum:
                        raise Problem("low_space")
        except BaseException:
            child.terminate()
            raise
        code = child.wait()
    if code:
        raise Problem("restic_exit_" + str(code))
    return summary


def snapshot(folder, cfg, remote=None):
    floor = int(float(cfg.get("local_reserve_gib", 5)) * GIB)
    if floor < 0 or shutil.disk_usage(folder).free < floor:
        raise Problem("low_space")
    roots = [resolve(item) for item in cfg["sources"]]
    databases = [resolve(item) for item in cfg.get("sqlite", [])]
    if any(not item.exists() for item in roots + databases):
        raise Problem("missing_source")
    repo = folder / "repo"
    if not remote and not (repo / "config").is_file():
        if (folder / "queue").exists() or repo.exists():
            raise Problem("missing_repository_config")
        rest(folder, "init")
    start = time.time()
    args = ["backup", "--json", "--group-by", "host,tags", "--tag", folder.name]
    excludes = DEFAULT_EXCLUDES + PROFILES[cfg.get("profile", "full")] + cfg.get("exclude", [])
    for pattern in excludes:
        args.extend(["--iexclude", pattern])
    prefix = "metadata-direct-" if remote else "metadata-"
    with tempfile.TemporaryDirectory(prefix=prefix, dir=folder) as tmp:
        stage = Path(tmp)
        mapping = {}
        for i, db in enumerate(databases):
            name = f"consistent-{i}.sqlite"
            for suffix in ("", "-wal", "-shm", "-journal"):
                args.extend(["--exclude", "**/" + db.name + suffix])
            with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as src, \
                    contextlib.closing(sqlite3.connect(stage / name)) as dst:
                src.execute("BEGIN")
                src.execute("SELECT count(*) FROM sqlite_master").fetchone()
                cap = int(float(cfg.get("sqlite_limit_gib", 2)) * GIB) if remote else None
                used = sum(p.stat().st_size for p in stage.iterdir())
                page_size = src.execute("PRAGMA page_size").fetchone()[0]
                def guard(status, remaining, pages):
                    if ((cap is not None and used + pages * page_size > cap)
                            or shutil.disk_usage(folder).free < floor):
                        raise Problem("sqlite_staging_limit")
                guard(0, 0, src.execute("PRAGMA page_count").fetchone()[0])
                src.backup(dst, pages=256, progress=guard)
                src.rollback()
                if dst.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise Problem("sqlite_check_failed")
            mapping[name] = str(db)
        save(stage / "restore-map.json", {"sources": list(map(str, roots)), "sqlite": mapping})
        summary = rest(folder, *args, *roots, stage, stream=True, minimum=floor, repo=remote)
    sid = (summary or {}).get("snapshot_id", "")
    if not re.fullmatch(HEX, sid) or (not remote and not (repo / "snapshots" / sid).is_file()):
        raise Problem("no_complete_snapshot")
    if remote:
        return sid
    rest(folder, "check")
    files = {}
    for obj in repo.rglob("*"):
        key = obj.relative_to(repo).as_posix()
        if OBJECT.fullmatch(key) or key == "snapshots/" + sid:
            files[key] = obj.stat().st_size
    if "config" not in files or not all(any(k.startswith(d + "/") for k in files)
                                       for d in ("keys", "index", "data", "snapshots")):
        raise Problem("incomplete_manifest")
    save(folder / "queue" / (sid + ".json"), {"id": sid, "time": start, "files": files})
    return sid


def queue(folder):
    rows = [read(p) for p in (folder / "queue").glob("*.json")]
    return sorted(rows, key=lambda x: x["time"])


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def backend(folder, cfg):
    if folder.name == "ssh":
        from ssh_store import SSHStore
        return SSHStore(cfg, folder)
    from baidu import Baidu
    return Baidu(cfg, folder)


def receipt(folder, row):
    if not re.fullmatch(HEX, row["id"]):
        raise Problem("bad_snapshot_id")
    return folder / "sent" / row["id"]


def pending(folder):
    return [row for row in queue(folder) if not receipt(folder, row).exists()]


def publish(folder, store):
    ledger_path = folder / "ledger.json"
    ledger = read(ledger_path, {})
    failures = {}
    for row in pending(folder):
        snap = "snapshots/" + row["id"]
        items = row["files"]
        if snap not in items:
            raise Problem("missing_snapshot")
        complete = True
        for rel in sorted(items, key=lambda k: (k == snap, k)):
            if rel == snap and not complete:
                break
            if rel in failures:
                complete = False
                continue
            if rel != snap and not OBJECT.fullmatch(rel):
                raise Problem("invalid_manifest")
            path = folder / "repo" / rel
            if path.is_symlink() or not path.resolve().is_relative_to((folder / "repo").resolve()):
                raise Problem("unsafe_object")
            try:
                if path.stat().st_size != items[rel]:
                    raise Problem("local_size_mismatch")
                if rel.startswith("data/") and ledger.get(rel) == path.name:
                    continue
                digest = sha(path)
                if rel != "config" and path.name != digest:
                    raise Problem("local_hash_mismatch")
                if ledger.get(rel) == digest:
                    continue
                store.put(rel, path)
                ledger[rel] = digest
                save(ledger_path, ledger)
                save(folder / "progress.json", {"time": time.time(), "files": len(ledger)})
            except Exception as exc:
                complete = False
                failures[rel] = exc
                if len(failures) >= 5:
                    raise
        if complete:
            save(receipt(folder, row), {"published": time.time()})
    if failures:
        raise next(iter(failures.values()))


def audit(folder, store):
    existing = store.inventory()
    ledger = read(folder / "ledger.json", {})
    missing, conflicts, affected = set(), set(), []
    for row in queue(folder):
        ack = receipt(folder, row)
        if not ack.exists():
            continue
        bad = False
        for rel, size in row["files"].items():
            if rel not in existing:
                missing.add(rel)
                bad = True
            elif existing[rel] != size:
                conflicts.add(rel)
                bad = True
        if bad:
            affected.append(ack)
    for rel in missing | conflicts:
        ledger.pop(rel, None)
    save(folder / "ledger.json", ledger)
    for ack in affected:
        ack.unlink(missing_ok=True)
    if conflicts:
        raise Problem("remote_size_conflict")
    print(folder.name, "missing objects:", len(missing))


def idle():
    if os.name != "nt":
        return 0
    class LastInput(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("ticks", ctypes.c_uint32)]
    item = LastInput(8, 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(item)):
        return 0
    return ((ctypes.windll.kernel32.GetTickCount() - item.ticks) & 0xffffffff) / 1000


def due(last, now, seconds):
    moment = dt.datetime.fromtimestamp(now)
    cutoff = moment.replace(hour=2, minute=30, second=0, microsecond=0)
    if moment < cutoff:
        cutoff -= dt.timedelta(days=1)
    return last < cutoff.timestamp() and (
        150 <= moment.hour * 60 + moment.minute < 240 or seconds >= 600 or now - last >= 129600
    )


def report(folder):
    rows = queue(folder)
    sent = [row for row in rows if receipt(folder, row).exists()]
    result = {"target": folder.name, "queued": len(rows) - len(sent)}
    for name, group in (("local", rows), ("cloud", sent)):
        result[name] = group[-1]["time"] if group else None
    if (folder / "direct-config.json").exists():
        confirmed = read(folder / "direct.json", {})
        result.update(mode="direct", local=None, cloud=confirmed.get("time", result["cloud"]),
                      confirmed=confirmed)
    for name in ("snapshot", "sync", "audit"):
        result[name] = read(folder / (name + ".json"), {})
    return result


def health(base, cfg):
    now = time.time()
    alerts = []
    for name in cfg["targets"]:
        folder = base / name
        r = report(folder)
        print(json.dumps(r))
        for phase in ("snapshot", "sync", "audit"):
            if r[phase].get("failures", 0) >= 3:
                alerts.append(name + "." + phase + "_failed")
        start = read(folder / "started.json", now)
        if cfg["targets"][name].get("mode") == "direct":
            if now - (r["cloud"] or start) > 172800:
                alerts.append(name + ".late_snapshot")
            active = read(folder / "active.json", {})
            if active and now - max(active["time"], read(folder / "progress.json", {}).get("time", 0)) > 3600:
                alerts.append(name + ".stalled")
            continue
        if now - (r["local"] or start) > 172800:
            alerts.append(name + ".late_snapshot")
        if now - (r["cloud"] or start) > 172800:
            alerts.append(name + ".late_upload")
        progress = read(folder / "progress.json", {}).get("time", 0)
        if progress < now - 3600 and any(row["time"] < now - 3600 for row in pending(folder)):
            alerts.append(name + ".stalled")
    if alerts:
        print("alerts:", ", ".join(alerts))
        hook = cfg.get("alert_command")
        previous = read(base / "alert.json", {})
        if hook and (previous.get("alerts") != alerts or now - previous.get("time", 0) > 86400):
            if not isinstance(hook, list) or not Path(hook[0]).is_absolute():
                raise Problem("invalid_alert_command")
            allowed = {"SYSTEMROOT", "PATH", "TEMP", "TMP", "HOME", "USERPROFILE", "LANG"}
            env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
            subprocess.run(hook, input=json.dumps(alerts).encode(), timeout=30, check=True, env=env)
            save(base / "alert.json", {"time": now, "alerts": alerts})
    return bool(alerts)


def work(folder, cfg, action):
    phase = "snapshot" if action == "tick" else action
    state = folder / (phase + ".json")
    direct = cfg.get("mode") == "direct"
    with contextlib.ExitStack() as locks:
        if direct or phase == "snapshot":
            locks.enter_context(lock(folder / "snapshot.lock"))
        if direct or phase != "snapshot":
            locks.enter_context(lock(folder / "transfer.lock"))
        if not direct and (folder / "direct-config.json").exists():
            raise Problem("direct_repository_cannot_resume_mirroring")
        old = read(state, {})
        if action == "tick":
            last = max((r["time"] for r in queue(folder)), default=0)
            if direct:
                last = read(folder / "direct.json", {}).get("started", last)
            if not due(last, time.time(), idle()):
                return
        if direct and phase == "sync":
            last = read(folder / "direct.json", {}).get("time", 0)
            if not last or (old.get("success", 0) >= last and time.time() - old["success"] < 21600):
                return
        if not direct and phase == "sync" and not pending(folder):
            return
        if action in ("tick", "sync") and old.get("retry_at", 0) > time.time():
            return
        try:
            if direct:
                from direct import run
                if phase == "snapshot":
                    if any(not resolve(p).exists() for p in cfg["sources"] + cfg.get("sqlite", [])):
                        raise Problem("missing_source")
                    save(folder / "active.json", {"time": time.time()})
                try:
                    run(folder, cfg, phase)
                finally:
                    if phase == "snapshot":
                        (folder / "active.json").unlink(missing_ok=True)
            elif phase == "snapshot":
                print(folder.name, "snapshot", snapshot(folder, cfg))
            else:
                store = backend(folder, cfg)
                try:
                    (publish if phase == "sync" else audit)(folder, store)
                finally:
                    if hasattr(store, "close"):
                        store.close()
        except Exception as exc:
            failures = old.get("failures", 0) + 1
            save(state, {"failures": failures, "error": safe(exc),
                         "retry_at": time.time() + min(3600, 60 * 2**min(failures-1, 6))})
            raise
        save(state, {"failures": 0, "success": time.time()})


def safe(exc):
    return str(exc) if isinstance(exc, Problem) else type(exc).__name__


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("action", choices=["plan", "password", "auth", "snapshot", "tick",
                                           "sync", "audit", "status", "health", "check"])
    parser.add_argument("--target", choices=TARGETS)
    args = parser.parse_args()
    cfg, base = settings(args.config)
    if args.action == "plan":
        for name, target in cfg["targets"].items():
            backend(base / name, target)
            paths = target["sources"] + target.get("sqlite", [])
            missing = sum(not resolve(p).exists() for p in paths)
            print(name, target.get("profile", "full"), "paths:", len(paths), "missing:", missing)
            if missing:
                raise Problem("missing_source")
        return 0
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.action == "password":
        set_password(base)
        return 0
    for name in cfg["targets"]:
        f = base / name
        f.mkdir(mode=0o700, exist_ok=True)
        if not (f / "started.json").exists():
            save(f / "started.json", time.time())
        target = cfg["targets"][name]
        endpoint = {k: target.get(k) for k in ("folder", "host", "app_name")}
        binding = f / "destination.json"
        if not binding.exists():
            save(binding, endpoint)
        if read(binding) != endpoint:
            raise Problem("destination_changed_use_new_state_directory")
    if args.action == "auth":
        if "baidu" not in cfg["targets"]:
            raise Problem("baidu_not_configured")
        from baidu import authorize
        with lock(base / "baidu" / "transfer.lock"):
            authorize(cfg["targets"]["baidu"], base / "baidu")
        return 0
    if args.action == "health":
        return int(health(base, cfg))

    def execute(name):
        target = cfg["targets"][name]
        folder = base / name
        try:
            if args.action == "status":
                print(json.dumps(report(folder)))
            elif args.action == "check" and target.get("mode") != "direct":
                rest(folder, "check", "--read-data")
                print(name, "local repository verified")
            else:
                work(folder, target, args.action)
        except Exception as exc:
            print(name, safe(exc), file=sys.stderr)
            return 1
        return 0

    names = [name for name in cfg["targets"] if not args.target or name == args.target]
    if len(names) > 1 and args.action in ("tick", "snapshot"):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            return max(pool.map(execute, names))
    return max(map(execute, names), default=0)


if __name__ == "__main__":
    if os.name != "nt":
        os.umask(0o077)
    try:
        sys.exit(main())
    except Exception as error:
        print(safe(error), file=sys.stderr)
        sys.exit(1)

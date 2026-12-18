"""Signed Monad Tools inventory and advisory feed. Standalone, also used by the bot."""
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import tempfile
import time
import urllib.request

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFeU4OT74DYVBDfkjh/ZpBPNX+wHVxLcFYkGCBbQRGDP"
FEED = "https://raw.githubusercontent.com/BeeHiveTeam/monad-tools/refs/heads/main/tools-release.json"
MANIFEST = "tools-release.json"
WATCHDOG = "watchdog/monad-watchdog"
CHECK_INTERVAL = 3600
LIMIT = 65536
ERRORS = (OSError, ValueError, TypeError, LookupError, OverflowError, http.client.HTTPException,
          subprocess.SubprocessError, RecursionError)
COMPONENTS = {
    "cli": ("monad-tools", "ops/common.py", "ops/updates.py", "ops/self_update.py"),
    "gui": ("gui/",), "installer": ("validator-setup/", "ops/volumes.py", "ops/keystore.py"),
    "doctor": ("doctor/",), "upgrade": ("ops/upgrade.py", "ops/release.py"),
    "security": ("ops/observe.py",), "recovery": ("monad-tools", "gui/images.py"),
    "watchdog": (WATCHDOG,),
}
ROOT = Path(__file__).resolve().parents[1]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def version(value):
    require(isinstance(value, str) and re.fullmatch(
        r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}", value), "invalid version")
    return tuple(map(int, value.split(".")))


def bounded(path, limit=LIMIT):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        require(stat.S_ISREG(os.fstat(fd).st_mode), "regular file required")
        data = f.read(limit + 1)
        require(len(data) <= limit, "file too large")
        return data


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def verify_signature(data, signature, namespace):
    with tempfile.TemporaryDirectory() as tmp:
        allowed, sig = Path(tmp) / "allowed", Path(tmp) / "sig"
        allowed.write_text("BeeHiveTeam " + KEY + "\n")
        sig.write_bytes(signature)
        proc = subprocess.run(
            ["/usr/bin/ssh-keygen", "-Y", "verify", "-f", str(allowed), "-I", "BeeHiveTeam",
             "-n", namespace, "-s", str(sig)], input=data, capture_output=True, timeout=5)
        require(proc.returncode == 0, "BeeHiveTeam release signature rejected")


def verified(blob):
    require(len(blob) <= LIMIT, "oversized manifest")
    envelope = json.loads(blob)
    require(isinstance(envelope, dict) and set(envelope) == {"release", "signature"}
            and isinstance(envelope["signature"], str), "invalid release envelope")
    info = envelope["release"]
    verify_signature(canonical(info), envelope["signature"].encode(), "monad-tools-release")
    require(isinstance(info, dict) and info["project"] == "BeeHiveTeam/monad-tools"
            and info["format"] == 1, "wrong project or format")
    target = version(info["version"])
    require(info["priority"] in ("available", "recommended", "critical"), "invalid priority")
    if info.get("critical_before"):
        require(version(info["critical_before"]) <= target, "invalid advisory range")
    require(isinstance(info["monad"], list) and info["monad"], "compatibility data missing")
    for v in info["monad"]:
        version(v)
    for lang in ("en", "ru"):
        text = info["summary"][lang]
        require(isinstance(text, str) and 0 < len(text) <= 512 and text.isprintable(), "invalid summary")
    checksums = info.pop("checksums")
    require(isinstance(checksums, list) and "sha256" not in info, "invalid checksums")
    files = info["sha256"] = {}
    for entry in checksums:
        require(isinstance(entry, str), "invalid checksum record")
        digest, separator, name = entry.partition("  ")
        require(separator and name not in files, "missing or duplicate checksum")
        files[name] = digest
    require(isinstance(files, dict) and {"monad-tools", "VERSION", WATCHDOG, "ops/updates.py",
            "doctor/monad-doctor", "gui/panel.py", "gui/app.js",
            "validator-setup/monad-validator-setup"} <= set(files), "incomplete release")
    for path, digest in files.items():
        require(re.fullmatch(r"[a-zA-Z0-9_.-]+(/[a-zA-Z0-9_.-]+)*", path)
                and not {".", "..", ".git"}.intersection(path.split("/"))
                and re.fullmatch("[0-9a-f]{64}", digest), "invalid file record")
    require(files["VERSION"] == hashlib.sha256((info["version"] + "\n").encode()).hexdigest(),
            "version file mismatch")
    return info


def matches(path, digest):
    try:
        return hashlib.sha256(bounded(path, 4 * 1024 * 1024)).hexdigest() == digest
    except ERRORS:
        return False


def inventory(root, info, watchdog=Path("/usr/local/bin/monad-watchdog")):
    changed = []
    for name, expected in info["sha256"].items():
        file = root / name
        if any(p.is_symlink() for p in file.parents if p != root) or not matches(file, expected):
            changed.append(name)
    separate = "absent"
    try:
        watchdog.lstat()
        separate = "match" if matches(watchdog, info["sha256"][WATCHDOG]) else "different"
    except FileNotFoundError:
        pass
    except OSError:
        separate = "unknown"
    parts = {name: (None if any(path.startswith(prefixes) for path in changed) else info["version"])
             for name, prefixes in COMPONENTS.items()}
    return {"changed": changed, "watchdog": separate, "components": parts}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("unexpected redirect")


def download():
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with client.open(FEED, timeout=4) as response:
        require(response.status == 200 and response.geturl() == FEED, "invalid source")
        return response.read(LIMIT + 1)


def cache_dir():
    # Never use a caller-supplied HOME or an operator's cache when running as root.
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    return home / ".monad-tools"


def offline():
    return os.environ.get("MONAD_TOOLS_OFFLINE", "").lower() in ("1", "true", "yes", "on")


def latest(refresh=False, disabled=False):
    """Cache verified data for one hour. Keep failed attempts separate from successes."""
    base = cache_dir()
    if disabled or offline():
        return None, "offline", None
    base.mkdir(mode=0o700, exist_ok=True)
    st = base.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid()
            and not st.st_mode & 0o077, "unsafe cache directory")
    fd = os.open(base, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = base / "bot-feed.json"
        now = int(time.time())
        old, checked = None, None
        try:
            # Import the CLI's last signed version as a rollback floor on first use.
            # Never change its cache or inherit its daily refresh schedule.
            try:
                record = json.loads(bounded(path, LIMIT * 2))
            except FileNotFoundError:
                record = json.loads(bounded(base / "feed.json", LIMIT * 2))
                refresh = True
            require(isinstance(record, dict), "invalid cache")
            if isinstance(record.get("manifest"), str):
                old = verified(record["manifest"].encode())
            attempt = int(record["attempt"])
            valid = old is not None and record.get("ok") is True
            success = attempt if valid else record.get("success")
            if old and type(success) is int and 0 <= success <= attempt <= now:
                checked = success
            if not refresh and 0 <= now - attempt < CHECK_INTERVAL:
                return old, ("cache" if valid else "stale"), checked
        except ERRORS:
            pass
        current = None
        raw = record["manifest"] if old else None
        try:
            data = download()
            candidate = verified(data)
            require(not old or version(candidate["version"]) >= version(old["version"]),
                    "older signed feed")
            if old and old["version"] == candidate["version"]:
                require(old == candidate, "release was replaced")
            raw, current = data.decode("utf-8"), candidate
        except ERRORS:
            pass
        with tempfile.NamedTemporaryFile(dir=base, delete=False) as f:
            f.write(canonical({"attempt": now, "manifest": raw, "ok": current is not None,
                               "success": now if current else checked}))
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, path)
        return (current, "network", now) if current else (old, "stale", checked)
    finally:
        os.close(fd)


def compare(installed, target):
    if not target or not installed:
        return "unknown"
    ours, theirs = version(installed), version(target["version"])
    if ours >= theirs:
        return "current" if ours == theirs else "unknown"
    if target.get("critical_before") and ours < version(target["critical_before"]):
        return "critical"
    return target["priority"]


def report(root=ROOT, refresh=False, disabled=False):
    result = dict(installed=None, latest=None, status="unknown", source="unavailable",
                  checked=None, integrity="unknown", changed=[], watchdog="unknown")
    try:
        info = verified(bounded(root / MANIFEST))
        checks = inventory(root, info)
        result.update(checks, installed=info["version"],
                      integrity="modified" if checks["changed"] else "verified")
    except ERRORS:
        return result
    try:
        target, source, checked = latest(refresh, disabled)
        result.update(source=source, checked=checked)
        if target and (source != "stale" or compare(info["version"], target) == "critical"):
            if target["version"] == info["version"] and target != info:
                return result
            result.update(latest=target["version"], summary=target["summary"],
                          status=compare(info["version"], target))
    except ERRORS:
        pass
    return result


def diagnosis(r):
    if r.get("status") == "critical":
        return "WARN", "Critical Monad Tools update available. Review before maintenance."
    if r["integrity"] != "verified":
        return "WARN", "Cannot verify local Monad Tools files. Review the signed release."
    if r["watchdog"] in ("different", "unknown"):
        return "WARN", "Check the separate watchdog copy in /usr/local/bin before replacing it."
    if r["status"] == "unknown":
        return "SKIP", "Local checksums verified. Latest Monad Tools version unavailable."
    return ("PASS" if r["status"] == "current" else "WARN",
            "Monad Tools %s / %s (%s)" % (r["installed"], r["latest"], r["status"]))


if __name__ == "__main__":
    print(*diagnosis(report()))

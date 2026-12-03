"""Small files spotifly keeps next to the engine's config: account names,
the quota pause, and locks."""

import fcntl
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

from .core import SPOTIFLY_DIR, core

ACCOUNTS = SPOTIFLY_DIR / "accounts.json"
QUOTA = SPOTIFLY_DIR / "quota.json"


def write_atomic(path, data):
    """Like core.write_private, but a crash mid-write never leaves half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


# --- accounts ---

def profiles():
    return sorted(p.stem for p in (core.CONFIG_DIR / "tokens").glob("*.json"))


def is_logged_in(profile):
    return (core.CONFIG_DIR / "tokens" / f"{profile}.json").exists()


def account_name(profile):
    return core.load_json(ACCOUNTS, {}).get(profile, {}).get("name")


def remember_account(profile, me):
    accounts = core.load_json(ACCOUNTS, {})
    accounts[profile] = {"id": me["id"], "name": me.get("display_name") or me["id"]}
    write_atomic(ACCOUNTS, accounts)


def has_client_id():
    return bool(core.load_json(core.CONFIG_DIR / "config.json", {}).get("client_id"))


# --- quota pause ---

def paused_until():
    """When Spotify's quota resets, if it hasn't yet. Also honours the
    retry-after file spotify_migrate.py writes (seconds, relative to its mtime)."""
    candidates = [core.load_json(QUOTA, {}).get("until", 0)]
    script_file = core.CONFIG_DIR / "retry-after"
    try:
        candidates.append(script_file.stat().st_mtime + int(script_file.read_text().strip()))
    except (FileNotFoundError, ValueError):
        pass
    until = max(candidates)
    return until if until > time.time() else None


def record_pause(seconds):
    write_atomic(QUOTA, {"until": time.time() + seconds})


def clear_pause():
    QUOTA.unlink(missing_ok=True)


# --- locks ---

class Busy(Exception):
    pass


class Lock:
    """One spotifly process per export/state file; released when the process dies."""

    def __init__(self, path):
        key = hashlib.sha1(str(Path(path).resolve()).encode()).hexdigest()[:12]
        self.path = SPOTIFLY_DIR / "locks" / f"{Path(path).name}.{key}.lock"

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.f = open(self.path, "a+")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.f.seek(0)
            raise Busy(self.f.read().strip() or "another spotifly")
        self.f.truncate(0)
        self.f.write(f"pid {os.getpid()}")
        self.f.flush()
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def running_script(cmd, file):
    """PIDs of a spotify_migrate.py <cmd> run on this file; the script doesn't take spotifly's lock."""
    out = subprocess.run(["pgrep", "-fl", f"spotify_migrate.py {cmd}"], capture_output=True, text=True).stdout
    return [int(line.split()[0]) for line in out.splitlines() if Path(file).name in line]


def keep_awake():
    """Stops macOS idle sleep until this process exits (long runs and quota waits)."""
    try:
        subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        pass

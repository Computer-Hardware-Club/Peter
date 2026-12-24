#!/usr/bin/env python3
"""Keep the latest screen recording per team and leave open recordings alone."""

import fcntl
import os
from pathlib import Path
import re
import stat
import subprocess
import time


FILENAME = re.compile(r"[a-z][a-z0-9-]{0,23}-[0-9a-f]{8}-team-([1-4])"
                      r"(?:-[0-9a-f]{8})?(?:-r[0-9a-f]{12})?\.guac(?:\.([1-9][0-9]{0,4}))?")
GRACE_NS = 60 * 10**9


def remove_closed(entry, scanned):
    # Guacamole holds a POSIX write lock for the entire recording lifetime.
    fd = os.open(entry, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        locked = os.fstat(fd)
        if (os.path.samestat(scanned, locked) and scanned.st_mtime_ns == locked.st_mtime_ns
                and os.path.samestat(locked, entry.lstat())):
            entry.unlink()
    finally:
        os.close(fd)


def prune(directory, now):
    # Keep just the newest candidate per slot. Break ties by numeric suffix,
    # as in dashboard/mirror.py, even when a lower suffix has been reused.
    newest = {}
    for entry in directory.iterdir():
        match = FILENAME.fullmatch(entry.name)
        if not match:
            continue
        try:
            metadata = entry.lstat()
            if not stat.S_ISREG(metadata.st_mode):
                continue
            slot = match[1]
            candidate = (metadata.st_mtime_ns, int(match[2] or 0), entry, metadata)
            if slot not in newest:
                newest[slot] = candidate
                continue
            if candidate[:3] > newest[slot][:3]:
                candidate, newest[slot] = newest[slot], candidate
            updated, _, path, scanned = candidate
            if now - updated >= GRACE_NS:
                remove_closed(path, scanned)
        except FileNotFoundError:
            # Team removal can clear recordings while the timer runs.
            continue


if __name__ == "__main__":
    result = subprocess.run(["docker", "volume", "inspect", "--format", "{{.Mountpoint}}", "workshop_screens"],
                            capture_output=True, text=True, timeout=10, check=True)
    directory = Path(result.stdout.strip())
    if not directory.is_absolute() or directory == Path("/") or directory.is_symlink():
        raise SystemExit("Invalid workshop recording volume mountpoint.")
    prune(directory, time.time_ns())

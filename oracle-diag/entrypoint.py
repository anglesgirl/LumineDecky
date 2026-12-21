#!/usr/bin/env python3
"""Prepare the persistent volume as root, then exec the service without privilege."""
from __future__ import annotations

import os
import stat
import sys

APP_UID = 10001
APP_GID = 10001
DATA_DIR = "/data"


def main() -> None:
    os.umask(0o077)
    if os.geteuid() != 0:
        os.execv(sys.executable, [sys.executable, "/app/server.py"])

    os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
    # Repair prior volumes created by older images or provisioned as root.
    for root, dirs, files in os.walk(DATA_DIR, topdown=False, followlinks=False):
        for name in files + dirs:
            path = os.path.join(root, name)
            os.chown(path, APP_UID, APP_GID, follow_symlinks=False)
        os.chown(root, APP_UID, APP_GID, follow_symlinks=False)

    os.chmod(DATA_DIR, 0o700)
    os.setgroups([])
    os.setgid(APP_GID)
    os.setuid(APP_UID)
    os.execv(sys.executable, [sys.executable, "/app/server.py"])


if __name__ == "__main__":
    try:
        main()
    except OSError:
        # Fail closed without exposing filesystem paths or secret material.
        print("container volume initialization failed", flush=True)
        raise SystemExit(2)

#!/usr/bin/env python3
"""flock(1) stand-in for macOS (no util-linux): flock(2) an exclusive lock on <lockfile>, run <cmd...>, release.
Same kernel lock as util-linux `flock <file> <cmd>`, so the two interoperate. Usage: flock.py <lockfile> <cmd> [args...]"""
import fcntl, os, subprocess, sys
lock, cmd = sys.argv[1], sys.argv[2:]
os.makedirs(os.path.dirname(os.path.abspath(lock)), exist_ok=True)
with open(lock, 'a') as f:
    fcntl.flock(f, fcntl.LOCK_EX)
    sys.exit(subprocess.call(cmd))

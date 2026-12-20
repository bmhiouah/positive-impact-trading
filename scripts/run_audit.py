#!/usr/bin/env python3
"""Run a loopback-only cockpit with a disposable journal and no Gateway."""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / "data" / "marketmind.db"
DESKTOP = Path.home() / "Desktop" / "positive-impact-trading" / "data" / "marketmind.db"


def copy_journal(source: Path, target: Path) -> None:
    """Only open the copy in SQLite. Never create lock or WAL files at source."""
    def stamp(path):
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        return stat.st_ino, stat.st_mtime_ns, stat.st_size

    if not source.is_file():
        raise FileNotFoundError(source)
    if any(os.path.lexists(f"{target}{suffix}") for suffix in ("", "-wal", "-shm", "-journal")):
        raise FileExistsError(target)
    paths = [source, Path(f"{source}-wal"), Path(f"{source}-journal")]
    before = [stamp(p) for p in paths]
    if before[2] and before[2][-1]:
        raise RuntimeError("Journal is being written. Retry after the current transaction.")
    shutil.copyfile(source, target)
    if before[1]:
        shutil.copyfile(paths[1], f"{target}-wal")
    if before != [stamp(p) for p in paths]:
        raise RuntimeError("Journal changed during copy. Retry after the current transaction.")
    conn = sqlite3.connect(target)
    try:
        if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise RuntimeError("Copy failed SQLite integrity check")
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DESKTOP if DESKTOP.is_file() else LOCAL)
    parser.add_argument("--port", type=int, default=8537)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="pit-offline-") as folder:
        db = Path(folder) / "review.db"
        copy_journal(args.source.expanduser().resolve(), db)
        env = dict(os.environ, PIT_OFFLINE_AUDIT="1", PIT_AUDIT_DB=str(db),
                   PYTHONPATH=str(ROOT))
        print(f"Offline audit · http://127.0.0.1:{args.port} · {db}", flush=True)
        return subprocess.run([
            sys.executable, "-m", "streamlit", "run", str(ROOT / "marketmind/cockpit/app.py"),
            "--server.address=127.0.0.1", f"--server.port={args.port}",
            "--server.headless=true", "--browser.gatherUsageStats=false",
            "--server.runOnSave=true",
        ], cwd=ROOT, env=env).returncode


if __name__ == "__main__":
    raise SystemExit(main())

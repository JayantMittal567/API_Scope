"""Restore an ApiScope backup into a new, isolated data root."""

from __future__ import annotations

import argparse
import shutil
import sqlite3
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("backup", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    if args.backup.is_symlink():
        raise ValueError("Backup root cannot be a symlink.")
    backup = args.backup.resolve(strict=True)
    parent = args.destination.parent.resolve(strict=True)
    destination = parent / args.destination.name
    if not backup.is_dir() or destination.exists() or destination.is_symlink():
        raise ValueError("Backup must be a directory and destination must not exist.")
    databases = []
    for path in backup.rglob("*"):
        if path.is_symlink():
            raise ValueError("Backup contains a symlink.")
        if path.is_file() and (path.name == "cloud.db" or path.suffix == ".sqlite"):
            databases.append(path)
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
                if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise ValueError(f"Database integrity check failed: {path.name}")
    if not any(path.name == "cloud.db" for path in databases):
        raise ValueError("Backup is missing cloud.db.")
    shutil.copytree(backup, destination, symlinks=False)
    print(destination)


if __name__ == "__main__":
    main()

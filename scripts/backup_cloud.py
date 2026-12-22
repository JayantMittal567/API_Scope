"""Create SQLite-consistent backups of a stopped or live ApiScope data root."""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import time
from pathlib import Path


def backup_database(source: Path, destination: Path) -> None:
    if not source.is_file():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with (
        sqlite3.connect(source, timeout=30) as src,
        sqlite3.connect(destination, timeout=30) as dst,
    ):
        src.backup(dst)
        result = dst.execute("PRAGMA integrity_check").fetchone()
        if result != ("ok",):
            raise RuntimeError(f"Integrity check failed for {source.name}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("data_root", type=Path)
    parser.add_argument("backup_root", type=Path)
    args = parser.parse_args()
    if args.data_root.is_symlink():
        raise ValueError("Data root cannot be a symlink.")
    data_root = args.data_root.resolve(strict=True)
    backup_root = args.backup_root.resolve()
    if not data_root.is_dir():
        raise ValueError("Data root must be a real directory.")
    databases: list[Path] = []
    for path in data_root.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"Symlink is not allowed in data root: {path}")
        if path.is_file() and (path.name == "cloud.db" or path.suffix == ".sqlite"):
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(data_root):
                raise ValueError(f"Database escaped data root: {path}")
            databases.append(path)
    timestamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    target = backup_root / f"apiscope-{timestamp}"
    target.mkdir(parents=True, exist_ok=False)
    for database in databases:
        relative = database.relative_to(data_root)
        backup_database(database, target / relative)
    for item in data_root.iterdir():
        if item.name.endswith(("-wal", "-shm", "-journal")):
            continue
        if item.is_file() and item.name == "cloud.db":
            continue
        destination = target / item.name
        if item.is_dir():
            shutil.copytree(
                item,
                destination,
                symlinks=False,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(
                    "*.sqlite", "*.sqlite-wal", "*.sqlite-shm", "*.sqlite-journal"
                ),
            )
        elif item.is_file():
            shutil.copy2(item, destination)
    if not databases:
        raise ValueError("No cloud.db or project SQLite database found.")
    print(target)


if __name__ == "__main__":
    main()

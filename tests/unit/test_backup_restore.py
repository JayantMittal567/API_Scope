from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import backup_cloud
import restore_cloud


def test_backup_and_restore_copy_databases_consistently(tmp_path, monkeypatch):
    data = tmp_path / "data"
    project = data / "projects" / "project-one"
    project.mkdir(parents=True)
    for database in (data / "cloud.db", project / "history.sqlite"):
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE record (value TEXT)")
            connection.execute("INSERT INTO record VALUES ('synthetic')")
    (data / "cloud.db-wal").write_bytes(b"do not copy")
    (project / "spec.yaml").write_text("openapi: 3.0.0\n", encoding="utf-8")

    monkeypatch.setattr(
        sys,
        "argv",
        ["backup_cloud.py", str(data), str(tmp_path / "backups")],
    )
    backup_cloud.main()
    backup = next((tmp_path / "backups").iterdir())
    assert not (backup / "cloud.db-wal").exists()
    assert (backup / "projects" / "project-one" / "spec.yaml").is_file()

    monkeypatch.setattr(
        sys,
        "argv",
        ["restore_cloud.py", str(backup), str(tmp_path / "restored")],
    )
    restore_cloud.main()
    for database in (
        tmp_path / "restored" / "cloud.db",
        tmp_path / "restored" / "projects" / "project-one" / "history.sqlite",
    ):
        with sqlite3.connect(database) as connection:
            assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert connection.execute("SELECT value FROM record").fetchone() == (
                "synthetic",
            )


def test_backup_rejects_symlinks(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("synthetic", encoding="utf-8")
    try:
        (data / "linked.txt").symlink_to(outside)
    except OSError:
        pytest.skip("Symlink creation is unavailable")
    monkeypatch.setattr(sys, "argv", ["backup_cloud.py", str(data), str(tmp_path)])
    with pytest.raises(ValueError, match="Symlink"):
        backup_cloud.main()

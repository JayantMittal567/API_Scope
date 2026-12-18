"""Integration tests for the GET /healthz application readiness endpoint.

Covers container/deployment readiness probing against temporary SQLite databases.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient as RawTestClient

import apiscope.data.repositories as repositories
import apiscope.web.app as web_app
from apiscope.core.results import CaseResult, CaseStatus, RunResult
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import RunRepository, check_database_readiness
from apiscope.web import DashboardConfig, create_web_app
from tests.conftest import AuthenticatedTestClient as TestClient

SQL_PATTERN = re.compile(
    r"\b(SELECT\s+\w|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|"
    r"CREATE\s+TABLE|DROP\s+TABLE|ALTER\s+TABLE|PRAGMA\s+\w|sqlite_master)",
    re.IGNORECASE,
)


def _make_app(db_path: Path) -> FastAPI:
    """Build a dashboard app with a mocked run service and no real HTTP client."""
    return create_web_app(
        config=DashboardConfig(db_path=db_path), run_service=MagicMock()
    )


def _client(db_path: Path) -> TestClient:
    return TestClient(_make_app(db_path))


def _initialized_db(db_path: Path) -> Path:
    """Create a properly initialized ApiScope database containing zero runs."""
    manager = DatabaseManager(db_path)
    try:
        RunRepository(manager)
    finally:
        manager.close()
    return db_path


def _sample_run() -> RunResult:
    now = datetime.now(UTC)
    case = CaseResult(
        test_name="Create User",
        module="users",
        tags=["smoke"],
        status=CaseStatus.PASSED,
        verified=True,
        method="POST",
        url="https://api.example.com/users",
        status_code=201,
        elapsed_ms=12.5,
        request_headers={"Content-Type": "application/json"},
        response_headers={"Content-Type": "application/json"},
        assertion_results=[
            {"rule_type": "status_code", "passed": True, "message": "ok"}
        ],
        extracted_variables={},
        extraction_errors=[],
    )
    return RunResult(
        run_id="run-healthz-1",
        environment_name="test",
        started_at=now,
        finished_at=now,
        duration_ms=12.5,
        total_tests=1,
        passed_tests=1,
        failed_tests=0,
        error_tests=0,
        skipped_tests=0,
        results=[case],
    )


def _populated_db(db_path: Path) -> Path:
    manager = DatabaseManager(db_path)
    try:
        RunRepository(manager).save_run(_sample_run())
    finally:
        manager.close()
    return db_path


def test_healthz_returns_200_for_empty_initialized_database(tmp_path: Path) -> None:
    """An initialized database with zero runs is ready."""
    client = _client(_initialized_db(tmp_path / "empty.db"))

    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ready"}


def test_healthz_returns_200_for_populated_database(tmp_path: Path) -> None:
    """A populated database is ready."""
    client = _client(_populated_db(tmp_path / "populated.db"))

    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ready"}


@pytest.mark.parametrize(
    "failure",
    [
        repositories.sqlite3.OperationalError("unable to open database file"),
        repositories.sqlite3.DatabaseError("file is not a database"),
        PermissionError("access is denied"),
    ],
)
def test_healthz_returns_503_on_database_access_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """SQLite and OS-level access failures map to 503 unavailable."""
    db_path = _initialized_db(tmp_path / "unavailable.db")
    monkeypatch.setattr(repositories.sqlite3, "connect", MagicMock(side_effect=failure))

    response = _client(db_path).get("/healthz")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "database": "error"}


def test_healthz_returns_503_for_corrupt_or_missing_database(tmp_path: Path) -> None:
    """Corrupt and absent databases are unavailable, and no database is created."""
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"this is not a sqlite database file" * 64)
    corrupt_response = _client(corrupt).get("/healthz")
    assert corrupt_response.status_code == 503
    assert corrupt_response.json() == {"status": "unavailable", "database": "error"}

    missing = tmp_path / "missing.db"
    missing_response = RawTestClient(_make_app(missing)).get("/healthz")
    assert missing_response.status_code == 503
    assert missing_response.json() == {"status": "unavailable", "database": "error"}
    assert not missing.exists()


def test_api_health_still_returns_404_on_empty_database(tmp_path: Path) -> None:
    """/api/health behaviour is unchanged while /healthz reports readiness."""
    client = _client(_initialized_db(tmp_path / "empty.db"))

    assert client.get("/api/health").status_code == 404
    assert client.get("/healthz").status_code == 200


def test_healthz_response_structure_is_valid_json(tmp_path: Path) -> None:
    """Both outcomes expose the same two-key JSON structure."""
    ready_client = _client(_initialized_db(tmp_path / "ready.db"))
    unavailable_client = RawTestClient(_make_app(tmp_path / "absent.db"))

    for response, expected_status, expected_db in (
        (ready_client.get("/healthz"), "ok", "ready"),
        (unavailable_client.get("/healthz"), "unavailable", "error"),
    ):
        assert response.headers["content-type"].startswith("application/json")
        payload = response.json()
        assert isinstance(payload, dict)
        assert set(payload) == {"status", "database"}
        assert payload["status"] == expected_status
        assert payload["database"] == expected_db


def test_healthz_does_not_leak_paths_or_exception_details(tmp_path: Path) -> None:
    """Readiness responses never expose paths, SQL, or exception internals."""
    db_path = tmp_path / "secret-dir" / "history.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"corrupt" * 128)

    response = _client(db_path).get("/healthz")
    body = response.text

    assert response.status_code == 503
    assert str(db_path) not in body
    assert db_path.name not in body
    for leak in ("sqlite", "Traceback", "SELECT", "Error", "database file"):
        assert leak not in body


@pytest.mark.parametrize(
    "service_name",
    ["HealthService", "ZombieService", "SilentFailureService"],
)
def test_healthz_does_not_invoke_analysis_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service_name: str
) -> None:
    """The readiness probe performs no module health, zombie, or silent-failure work."""
    spy = MagicMock(side_effect=AssertionError(f"{service_name} must not be used"))
    monkeypatch.setattr(web_app, service_name, spy)

    response = _client(_initialized_db(tmp_path / "ready.db")).get("/healthz")

    assert response.status_code == 200
    assert spy.call_count == 0


def test_web_app_contains_no_sql_statements() -> None:
    """All SQL stays in the data layer."""
    source = Path(web_app.__file__).read_text(encoding="utf-8")

    assert SQL_PATTERN.search(source) is None


def test_healthz_returns_200_as_first_request_on_fresh_startup(tmp_path: Path) -> None:
    """Startup initializes a nonexistent database so the first probe is ready."""
    db_path = tmp_path / "fresh.db"
    assert not db_path.exists()

    with TestClient(_make_app(db_path)) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ready"}
    assert db_path.is_file()


def test_api_health_returns_404_on_fresh_startup(tmp_path: Path) -> None:
    """/api/health keeps its semantics after startup initialization."""
    with TestClient(_make_app(tmp_path / "fresh.db")) as client:
        api_health = client.get("/api/health")
        readiness = client.get("/healthz")

    assert api_health.status_code == 404
    assert readiness.status_code == 200


def test_startup_failure_starts_degraded_and_reports_503(tmp_path: Path) -> None:
    """Unusable database locations start the app in degraded mode with a sanitized 503."""
    directory_db = tmp_path / "db_directory"
    directory_db.mkdir()
    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"not a sqlite database file" * 64)

    for db_path in (directory_db, corrupt_db):
        with TestClient(_make_app(db_path)) as client:
            response = client.get("/healthz")

        assert response.status_code == 503
        assert response.json() == {"status": "unavailable", "database": "error"}
        body = response.text
        assert str(db_path) not in body
        assert db_path.name not in body
        for leak in ("Traceback", "sqlite", "Error", "SELECT", "unable to open"):
            assert leak not in body


def test_repeated_startup_shutdown_cycles(tmp_path: Path) -> None:
    """Three consecutive lifespans stay ready and release every SQLite handle."""
    db_dir = tmp_path / "cycles"
    db_dir.mkdir()
    db_path = db_dir / "history.db"

    for _ in range(3):
        with TestClient(_make_app(db_path)) as client:
            response = client.get("/healthz")
            assert response.status_code == 200
            assert response.json() == {"status": "ok", "database": "ready"}

    shutil.rmtree(db_dir)
    assert not db_dir.exists()


def test_startup_propagates_unexpected_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Programming errors are not swallowed by lifespan error handling."""
    monkeypatch.setattr(
        web_app, "initialize_database", MagicMock(side_effect=TypeError("bug"))
    )

    with pytest.raises(TypeError), TestClient(_make_app(tmp_path / "unexpected.db")):
        pass


def test_in_memory_database_reports_unavailable() -> None:
    """An ephemeral database cannot be served after the startup connection closes."""
    with TestClient(_make_app(Path(":memory:"))) as client:
        response = client.get("/healthz")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "database": "error"}


def test_check_database_readiness_does_not_create_or_modify_database(
    tmp_path: Path,
) -> None:
    """The probe itself stays read-only."""
    missing = tmp_path / "absent.db"
    assert check_database_readiness(missing) is False
    assert not missing.exists()

    populated = _populated_db(tmp_path / "populated.db")
    before = populated.read_bytes()
    assert check_database_readiness(populated) is True
    assert populated.read_bytes() == before


def test_readiness_requires_web_sessions_table(tmp_path: Path) -> None:
    db_path = _initialized_db(tmp_path / "session-table.db")
    assert check_database_readiness(db_path) is True
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DROP TABLE web_sessions")
        conn.commit()
    finally:
        conn.close()
    assert check_database_readiness(db_path) is False

"""Shared pytest fixtures for ApiScope tests."""

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from apiscope.data.connection import create_connection

TEST_DASHBOARD_PASSWORD = "test-dashboard-password-for-suite"


@pytest.fixture(autouse=True)
def _dashboard_test_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", TEST_DASHBOARD_PASSWORD)


class AuthenticatedTestClient(TestClient):
    """Test client that authenticates through the actual login route."""

    _auth_entered: bool = False
    _logged_in: bool = False

    def __enter__(self) -> AuthenticatedTestClient:
        super().__enter__()
        self._auth_entered = True
        return self

    def request(self, method: str, url: str, **kwargs: object):
        if not self._auth_entered:
            self.__enter__()
        if not self._logged_in and url.split("?", 1)[0] != "/login":
            super().request(
                "POST",
                "/login",
                content=urlencode({"password": TEST_DASHBOARD_PASSWORD}),
                headers={"content-type": "application/x-www-form-urlencoded"},
                follow_redirects=False,
            )
            self._logged_in = True
        return super().request(method, url, **kwargs)


@pytest.fixture
def in_memory_db() -> Generator[sqlite3.Connection, None, None]:
    """Provide a fresh, configured in-memory SQLite database connection."""
    conn = create_connection(":memory:")
    try:
        yield conn
    finally:
        conn.close()

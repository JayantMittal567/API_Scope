"""Shared pytest fixtures for ApiScope tests."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Generator
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from apiscope.core import advisor_budget
from apiscope.data.connection import create_connection
from apiscope.web.auth import token_hash
from apiscope.web.security import generate_session_csrf_token

TEST_DASHBOARD_PASSWORD = "test-dashboard-password-for-suite"
TEST_CSRF_SECRET = "test-csrf-secret-for-pytest-suite-32chars"


@pytest.fixture(autouse=True)
def _isolate_shared_advisor_budget(
    request: pytest.FixtureRequest,
) -> Generator[None, None, None]:
    """Keep AI/advisor suite accounting within the test that created it.

    Production intentionally shares one process-wide budget. These tests exercise
    that behavior within each test, while preventing previous tests' reservations
    from affecting a later test in the same pytest process.
    """
    isolated_files = {
        "test_ai_generator.py",
        "test_test_planning.py",
        "test_planning_approval.py",
        "test_a7_deep_advisor.py",
    }
    if request.node.path.name not in isolated_files:
        yield
        return

    with advisor_budget._shared_lock:
        previous = advisor_budget._shared
        advisor_budget._shared = None
    try:
        yield
    finally:
        with advisor_budget._shared_lock:
            advisor_budget._shared = previous


@pytest.fixture(autouse=True)
def _dashboard_test_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", TEST_DASHBOARD_PASSWORD)
    monkeypatch.setenv("APISCOPE_CSRF_SECRET", TEST_CSRF_SECRET)


class AuthenticatedTestClient(TestClient):
    """Test client that authenticates through the actual login route."""

    _auth_entered: bool = False
    _logged_in: bool = False

    def __enter__(self) -> AuthenticatedTestClient:
        super().__enter__()
        self._auth_entered = True
        self._logged_in = False
        return self

    def request(self, method: str, url: str, **kwargs: object):
        if not self._auth_entered:
            self.__enter__()
        if not self._logged_in and url.split("?", 1)[0] != "/login":
            login_page = super().request("GET", "/login", follow_redirects=False)
            csrf_token = re.search(
                r'name="csrf_token" value="([^"]+)"', login_page.text
            ).group(1)
            super().request(
                "POST",
                "/login",
                content=urlencode(
                    {"password": TEST_DASHBOARD_PASSWORD, "csrf_token": csrf_token}
                ),
                headers={"content-type": "application/x-www-form-urlencoded"},
                follow_redirects=False,
            )
            self._logged_in = True
        if (
            method.upper() not in {"GET", "HEAD", "OPTIONS"}
            and url.split("?", 1)[0] != "/login"
        ):
            headers = dict(kwargs.get("headers") or {})
            if not any(key.lower() == "x-csrf-token" for key in headers):
                session = self.cookies.get("apiscope_session")
                if session:
                    headers["X-CSRF-Token"] = generate_session_csrf_token(
                        TEST_CSRF_SECRET, token_hash(session)
                    )
            kwargs["headers"] = headers
        return super().request(method, url, **kwargs)


@pytest.fixture
def in_memory_db() -> Generator[sqlite3.Connection, None, None]:
    """Provide a fresh, configured in-memory SQLite database connection."""
    conn = create_connection(":memory:")
    try:
        yield conn
    finally:
        conn.close()

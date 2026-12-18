"""Cryptographic CSRF primitives and origin policy tests."""

from __future__ import annotations

import asyncio

import pytest

from apiscope.web.app import DashboardConfig
from apiscope.web.middleware import _collect_body
from apiscope.web.security import (
    generate_login_csrf_cookie,
    generate_login_csrf_form_token,
    generate_login_csrf_tokens,
    generate_session_csrf_token,
    resolve_csrf_secret,
    validate_origin_referer,
    verify_login_csrf_cookie,
    verify_login_csrf_form_token,
    verify_session_csrf_token,
)


def test_secret_configuration_and_masked_representation() -> None:
    first = resolve_csrf_secret()
    second = resolve_csrf_secret("")
    assert len(__import__("base64").urlsafe_b64decode(first + "=")) == 32
    assert first != second
    assert resolve_csrf_secret("s" * 32) == "s" * 32
    with pytest.raises(ValueError, match="only whitespace"):
        resolve_csrf_secret(" " * 32)
    with pytest.raises(ValueError, match="at least 32"):
        resolve_csrf_secret("short")
    assert "do-not-show-this" not in repr(
        DashboardConfig(csrf_secret="do-not-show-this" * 3)
    )


def test_session_csrf_is_bound_fresh_and_independently_reusable() -> None:
    secret = "k" * 32
    session = "a" * 64
    token1 = generate_session_csrf_token(secret, session, now=1000)
    token2 = generate_session_csrf_token(secret, session, now=1000)
    assert token1 != token2
    assert verify_session_csrf_token(token1, secret, session, 300, now=1000)
    assert verify_session_csrf_token(token2, secret, session, 300, now=1000)
    assert not verify_session_csrf_token(token1, secret, "b" * 64, 300, now=1000)
    assert not verify_session_csrf_token(token1 + "x", secret, session, 300, now=1000)
    assert not verify_session_csrf_token(None, secret, session, 300, now=1000)
    assert not verify_session_csrf_token("malformed", secret, session, 300, now=1000)
    expired = generate_session_csrf_token(secret, session, now=1000)
    assert not verify_session_csrf_token(expired, secret, session, 300, now=1301)
    future = generate_session_csrf_token(secret, session, now=1061)
    assert not verify_session_csrf_token(future, secret, session, 300, now=1000)
    cookie = generate_login_csrf_cookie(secret, now=1000)
    form = generate_login_csrf_form_token(
        secret, verify_login_csrf_cookie(cookie, secret) or "", now=1000
    )
    assert not verify_session_csrf_token(form, secret, session, 300, now=1000)


def test_login_csrf_cookie_form_binding_expiry_and_tab_reuse() -> None:
    secret = "l" * 32
    cookie, form = generate_login_csrf_tokens(secret, now=5000)
    assert verify_login_csrf_form_token(form, cookie, secret, now=5000)
    same_cookie, another_form = generate_login_csrf_tokens(secret, cookie, now=5001)
    assert same_cookie == cookie
    assert verify_login_csrf_form_token(form, cookie, secret, now=5001)
    assert verify_login_csrf_form_token(another_form, cookie, secret, now=5001)
    assert not verify_login_csrf_form_token(form, None, secret, now=5000)
    assert not verify_login_csrf_form_token(None, cookie, secret, now=5000)
    assert not verify_login_csrf_form_token(form, cookie[:-1] + "x", secret, now=5000)
    assert not verify_login_csrf_form_token(
        another_form, generate_login_csrf_cookie(secret, now=5001), secret, now=5001
    )
    assert verify_login_csrf_cookie(cookie, secret, now=6801) is None
    assert verify_login_csrf_cookie(cookie, secret, now=4939) is None
    assert not verify_login_csrf_form_token(form, cookie, secret, now=6801)
    tampered_form = form[:-1] + ("0" if form[-1] != "0" else "1")
    assert not verify_login_csrf_form_token(tampered_form, cookie, secret, now=5000)
    assert not verify_login_csrf_form_token(form, cookie, secret, now=4939)
    assert not verify_login_csrf_form_token(form, cookie, "s" * 32, now=5000)
    assert verify_session_csrf_token(form, secret, "x" * 64, 1800, now=5000) is False
    assert verify_login_csrf_cookie("broken", secret, now=5000) is None


@pytest.mark.parametrize(
    "host,scheme,origin,referer,expected",
    [
        ("example.test", "http", "http://example.test", None, True),
        ("example.test", "https", "https://example.test", None, True),
        ("[2001:db8::1]:8443", "https", "https://[2001:db8::1]:8443", None, True),
        ("example.test:80", "http", "http://example.test", None, True),
        ("example.test:443", "https", "https://example.test", None, True),
        ("example.test:8080", "http", "http://example.test:8080", None, True),
        ("example.test", "https", "https://other.test", None, False),
        ("example.test", "https", "http://example.test", None, False),
        ("example.test:8443", "https", "https://example.test:9443", None, False),
        ("example.test", "https", "null", None, False),
        ("example.test", "https", "not-a-url", None, False),
        ("example.test", "https", "   ", None, False),
        ("example.test", "https", None, "https://example.test/path?q=1", True),
        ("example.test", "https", None, "https://evil.test/path", False),
        ("example.test", "https", None, "bad referer", False),
        ("example.test", "https", None, None, True),
        ("example.test,evil.test", "https", None, None, False),
        ("https://user:pass@example.test", "https", None, None, False),
        ("example.test", "https", "https://example.test/path", None, False),
        ("example.test", "https", "https://example.test?x=1", None, False),
        ("example.test", "https", "https://example.test#frag", None, False),
        ("example.test", "https", "https://example.test", "https://evil.test/", False),
        (
            "example.test",
            "https",
            "https://example.test",
            "https://user@example.test/",
            False,
        ),
        ("example.test", "ftp", None, None, False),
        ("example.test", "https", "https://example.test", "", False),
    ],
)
def test_origin_referer_policy(
    host: str, scheme: str, origin: str | None, referer: str | None, expected: bool
) -> None:
    assert validate_origin_referer(host, scheme, origin, referer) is expected


def test_origin_and_referer_both_must_match_and_malformed_host_fails() -> None:
    assert not validate_origin_referer(
        "example.test", "https", "https://example.test", "http://example.test/"
    )
    assert not validate_origin_referer("", "https", None, None)
    assert not validate_origin_referer("example.test:bad", "https", None, None)
    assert not validate_origin_referer("example.test/path", "https", None, None)
    assert not validate_origin_referer("example.test:99999", "https", None, None)
    assert not validate_origin_referer("999.1.1.1", "https", None, None)
    assert not validate_origin_referer("[2001:db8::zz]", "https", None, None)


def test_disconnected_request_body_is_reported_without_replay() -> None:
    async def receive():
        return {"type": "http.disconnect"}

    assert asyncio.run(_collect_body(receive)) is None

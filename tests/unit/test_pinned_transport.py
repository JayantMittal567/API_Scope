from __future__ import annotations

import socket
import time

import httpx
import pytest

from apiscope.web.pinned_transport import (
    PinnedPublicTransport,
    _PinnedBackend,
    _resolve_public,
)


def test_public_dns_resolution_has_a_bounded_wait(monkeypatch):
    def slow_resolve(*_args, **_kwargs):
        time.sleep(1.2)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", slow_resolve)
    started = time.monotonic()
    with pytest.raises(socket.gaierror, match="timed out"):
        _resolve_public("api.example.test", 443)
    assert time.monotonic() - started < 1.15


class _Socket:
    def __init__(self):
        self.options = []

    def setsockopt(self, *args):
        self.options.append(args)

    def close(self):
        pass


def test_pinned_backend_dials_validated_literal_address(monkeypatch):
    calls = []
    fake = _Socket()

    def connect(address, timeout, source_address=None):
        calls.append((address, timeout, source_address))
        return fake

    monkeypatch.setattr(socket, "create_connection", connect)
    backend = _PinnedBackend(
        frozenset({("https", "api.example.test", 443)}),
        lambda _host, _port: ["93.184.216.34"],
    )
    stream = backend.connect_tcp("api.example.test", 443, timeout=2)
    assert calls == [(("93.184.216.34", 443), 2, None)]
    stream.close()


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "168.63.129.16",
        "::ffff:93.184.216.34",
    ],
)
def test_pinned_backend_rejects_nonpublic_or_mapped_dns_answers(address, monkeypatch):
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *_args, **_kwargs: pytest.fail("must not dial"),
    )
    backend = _PinnedBackend(
        frozenset({("https", "api.example.test", 443)}),
        lambda _host, _port: ["93.184.216.34", address],
    )
    with pytest.raises(OSError, match="not entirely public"):
        backend.connect_tcp("api.example.test", 443)


def test_pinned_backend_rejects_azure_wireserver_dns_answer(monkeypatch):
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *_args, **_kwargs: pytest.fail("must not dial Azure WireServer"),
    )
    backend = _PinnedBackend(
        frozenset({("https", "api.example.test", 443)}),
        lambda _host, _port: ["168.63.129.16"],
    )
    with pytest.raises(OSError, match="not entirely public"):
        backend.connect_tcp("api.example.test", 443)


def test_pinned_transport_rejects_origin_changes(monkeypatch):
    transport = PinnedPublicTransport(["https://api.example.test"])
    monkeypatch.setattr(
        httpx.HTTPTransport,
        "handle_request",
        lambda _self, request: httpx.Response(200, request=request),
    )
    response = transport.handle_request(
        httpx.Request("GET", "https://api.example.test/x")
    )
    assert response.status_code == 200
    with pytest.raises(httpx.ConnectError):
        transport.handle_request(httpx.Request("GET", "https://other.example.test/x"))
    transport.close()

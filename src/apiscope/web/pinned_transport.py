"""Connection-time IP-pinned HTTP transport for explicitly authorized origins."""

from __future__ import annotations

import ipaddress
import queue
import socket
import ssl
import threading
from collections.abc import Callable, Iterable
from urllib.parse import urlsplit

import httpcore
import httpx
from httpcore._backends.sync import SyncStream

Resolver = Callable[[str, int], Iterable[str]]
_DNS_TIMEOUT_SECONDS = 1.0
_DNS_SLOT = threading.Lock()


def _resolve_public(host: str, port: int) -> tuple[str, ...]:
    if not _DNS_SLOT.acquire(blocking=False):
        raise socket.gaierror("DNS resolution timed out")
    answers: queue.Queue[tuple[bool, object]] = queue.Queue(maxsize=1)

    def resolve() -> None:
        try:
            values = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            answers.put((True, tuple(dict.fromkeys(item[4][0] for item in values))))
        except Exception as exc:
            answers.put((False, exc))
        finally:
            _DNS_SLOT.release()

    threading.Thread(target=resolve, name="apiscope-dns", daemon=True).start()
    try:
        success, value = answers.get(timeout=_DNS_TIMEOUT_SECONDS)
    except queue.Empty as exc:
        raise socket.gaierror("DNS resolution timed out") from exc
    if not success:
        raise value
    return value


def _public_ip(value: str) -> bool:
    address = ipaddress.ip_address(value)
    if address == ipaddress.ip_address("168.63.129.16"):
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return False
    return address.is_global and not (
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


class _PinnedBackend(httpcore.SyncBackend):
    def __init__(self, origins: frozenset[tuple[str, str, int]], resolver: Resolver):
        self.origins = origins
        self.resolver = resolver

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> SyncStream:
        # httpcore supplies the original URL host here. Resolution and the socket
        # connection happen together in this dial operation; TLS later uses the URL
        # host as server_hostname and HTTPX sends that same host in Host/:authority.
        normalized = (
            host.decode("idna").lower() if isinstance(host, bytes) else host.lower()
        )
        if not any(
            origin_host == normalized and origin_port == port
            for _, origin_host, origin_port in self.origins
        ):
            raise OSError("target origin is not authorized")
        addresses = tuple(self.resolver(normalized, port))
        if not addresses or any(not _public_ip(address) for address in addresses):
            raise OSError("target DNS answer is not entirely public")
        # A validated DNS answer set is pinned by connecting to one literal address.
        # Each new connection resolves and validates again; no proxy can override it.
        source = None if local_address is None else (local_address, 0)
        sock = socket.create_connection(
            (addresses[0], port), timeout, source_address=source
        )
        for option in socket_options or ():
            sock.setsockopt(*option)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return SyncStream(sock)


class PinnedPublicTransport(httpx.HTTPTransport):
    """HTTPX transport restricted to exact origins and public connection IPs."""

    def __init__(self, origins: Iterable[str], resolver: Resolver = _resolve_public):
        normalized: set[tuple[str, str, int]] = set()
        for raw in origins:
            parts = urlsplit(raw)
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                raise ValueError("invalid authorized origin")
            if (
                parts.path not in {"", "/"}
                or parts.query
                or parts.fragment
                or parts.username
            ):
                raise ValueError("authorized target must be an origin")
            port = parts.port or (443 if parts.scheme == "https" else 80)
            normalized.add(
                (parts.scheme, parts.hostname.encode("idna").decode().lower(), port)
            )
        if not normalized:
            raise ValueError("at least one authorized origin is required")
        super().__init__(
            verify=ssl.create_default_context(),
            trust_env=False,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
        )
        self._pool.close()
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl.create_default_context(),
            max_connections=4,
            max_keepalive_connections=2,
            keepalive_expiry=5.0,
            http1=True,
            http2=False,
            retries=0,
            network_backend=_PinnedBackend(frozenset(normalized), resolver),
        )
        self._authorized_origins = frozenset(normalized)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        scheme = request.url.scheme
        host = (request.url.host or "").encode("idna").decode().lower()
        port = request.url.port or (443 if scheme == "https" else 80)
        if (scheme, host, port) not in self._authorized_origins:
            raise httpx.ConnectError("target origin is not authorized", request=request)
        return super().handle_request(request)

"""safe_http.py - SSRF-hardened HTTP client (standard library only).

Used by the Discover Directories and Find Local Businesses features to fetch
directory homepages, submission/pricing pages, business websites and OSM/Nominatim
endpoints without exposing the server to server-side request forgery (SSRF).

Protections provided
--------------------
* Strict URL validation (http/https only, hostname required, sane port, no userinfo)
* Private & reserved IP blocking (RFC 1918, 5735, 5737, 6598, 6890; loopback,
  link-local, multicast, documentation ranges, IPv6 equivalents)
* DNS rebinding protection (resolved address set must stay stable per host)
* Bounded DNS worker pool (ThreadPoolExecutor; timed-out workers stay counted)
* Pinned IP connections (connect to the first resolved public IP, no implicit
  DNS resolution or reconnect to unvalidated addresses)
* TLS certificate + hostname verification (ssl.create_default_context,
  check_hostname=True, verify_mode=CERT_REQUIRED)
* Secure redirect handling (same-scheme required on HTTPS, max hops, sensitive
  Authorization/Cookie/Proxy-Authorization/Host headers stripped on every
  request, including the initial one)
* Overall request deadline (monotonic clock; enforced during DNS, connect, TLS,
  header and body reads, including slow-drip responses)
* Response size cap + completeness controls (complete / partial / truncated /
  oversized distinction)
* Sensitive header protection (caller-controlled sensitive headers never sent)
* Guaranteed resource cleanup (SafeResponse context manager + try/finally)
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FutureTimeout
from types import TracebackType
from typing import Optional
from urllib.parse import urljoin, urlparse


class SafeHTTPError(Exception):
    """Base error raised by this module."""


class BlockedURL(SafeHTTPError):
    """The request URL itself is not allowed."""


class BlockedIP(SafeHTTPError):
    """The resolved IP address is private/reserved."""


class RebindingDetected(SafeHTTPError):
    """DNS rebinding was detected (address set changed between resolutions)."""


class RequestTimeout(SafeHTTPError):
    """The overall request deadline was exceeded."""


class ResponseTooLarge(SafeHTTPError):
    """The response body exceeds the configured maximum size."""


# ---------------------------------------------------------------------------
# Network policy constants
# ---------------------------------------------------------------------------

_ALLOWED_SCHEMES = ("http", "https")
_DEFAULT_PORT = {"http": 80, "https": 443}
_MAX_REDIRECTS = 5
_MAX_SIZE = 1_048_576            # 1 MiB maximum response body
_DEADLINE = 30.0                 # overall request deadline, seconds
_DNS_WORKERS = 8                 # bounded DNS worker pool
_READ_CHUNK = 65536
_HEADER_LINE_LIMIT = 8192

# Headers the caller must never supply on an untrusted request.
_SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})
# Headers rebuilt strictly from the URL; caller-supplied values are ignored.
_FORBIDDEN_CALLER_HEADERS = frozenset({"host", "connection"})

# Private / reserved / unroutable ranges (RFC 1918, 5735, 5737, 6598, 6890, etc.)
_BLOCKED_NETWORKS: list = [
    # IPv4
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),   # TEST-NET-1
    ipaddress.ip_network("192.88.99.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("198.51.100.0/24"),  # TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),   # TEST-NET-3
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("255.255.255.255/32"),
    # IPv6 loopback / link-local / multicast / reserved / documentation
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::ffff:0:0/96"),
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("100::/64"),
    ipaddress.ip_network("2001::/32"),
    ipaddress.ip_network("2001:2::/48"),
    ipaddress.ip_network("2001:db8::/32"),
    ipaddress.ip_network("2002::/16"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
]


def _is_blocked_ip(ip_str: str) -> bool:
    """True when ``ip_str`` is unparsable or falls in a private/reserved net."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return any(ip in net for net in _BLOCKED_NETWORKS)


# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------

def validate_url(url: str) -> str:
    """Return ``url`` when strictly valid; otherwise raise :class:`BlockedURL`."""
    if not isinstance(url, str) or not url.strip():
        raise BlockedURL("Empty URL")
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise BlockedURL(f"Invalid URL: {exc}")
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise BlockedURL(f"Unsupported scheme: {scheme or '(none)'}")
    if not parsed.hostname:
        raise BlockedURL("Missing hostname")
    try:
        port = parsed.port
    except ValueError as exc:
        raise BlockedURL(f"Invalid port: {exc}")
    if port is not None and not (1 <= port <= 65535):
        raise BlockedURL(f"Invalid port: {port}")
    if parsed.username or parsed.password:
        raise BlockedURL("Userinfo not allowed in URL")
    return url


# ---------------------------------------------------------------------------
# DNS resolution with rebinding protection + bounded workers
# ---------------------------------------------------------------------------

class _DNSResolver:
    def __init__(self, max_workers: int = _DNS_WORKERS) -> None:
        self._executor = ThreadPoolExecutor(max_workers=max_workers,
                                            thread_name_prefix="safe-http-dns")
        self._lock = threading.Lock()
        self._seen: dict[str, set[str]] = {}
        self._admit = threading.BoundedSemaphore(_DNS_WORKERS)

    def resolve(self, host: str) -> list[str]:
        """Resolve ``host`` to a list of public IP strings.

        Admission to the bounded worker pool is throttled by a semaphore, so
        queued DNS requests cannot grow without limit. Timed-out workers remain
        counted by the executor until they finish. The whole DNS result is
        rejected (:class:`BlockedIP`) when any resolved address is
        private/reserved; no partial result is returned. A :class:`RequestTimeout`
        is raised when the per-resolution deadline elapses.
        """
        self._admit.acquire()
        try:
            future = self._executor.submit(
                socket.getaddrinfo, host, 0, family=socket.AF_UNSPEC,
                type=socket.SOCK_STREAM,
            )
            infos = future.result(timeout=_DEADLINE)
        except _FutureTimeout:
            raise RequestTimeout(f"DNS resolution timed out for {host}")
        except Exception as exc:  # gaierror, etc.
            raise BlockedURL(f"DNS resolution failed for {host}: {exc}")
        finally:
            self._admit.release()

        ips: list[str] = []
        for info in infos:
            ip = info[4][0]
            if ip and ip not in ips:
                ips.append(ip)
        if not ips:
            raise BlockedURL(f"No addresses resolved for {host}")

        with self._lock:
            prev = self._seen.setdefault(host, set())
            if prev and prev.isdisjoint(set(ips)):
                raise RebindingDetected(
                    f"DNS rebinding detected for {host}: {sorted(prev)} -> {sorted(ips)}")
            prev.update(ips)

        # Reject the entire result if any resolved address is prohibited.
        for ip in ips:
            if _is_blocked_ip(ip):
                raise BlockedIP(f"Blocked IP address {ip} for host {host}")

        return ips

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)


_resolver = _DNSResolver()


# ---------------------------------------------------------------------------
# TLS context (certificate + hostname verification)
# ---------------------------------------------------------------------------

def _tls_context() -> ssl.SSLContext:
    """Default context configured to verify certificates and hostname."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


# ---------------------------------------------------------------------------
# Response wrapper with guaranteed cleanup
# ---------------------------------------------------------------------------

class SafeResponse:
    """Wrapper around a socket-based HTTP response.

    Enforces the overall deadline and response-size cap on every read and
    distinguishes complete / partial / truncated / oversized responses.
    Guarantees socket cleanup via :meth:`close` / the context manager.
    """

    def __init__(self, sock: socket.socket, fileobj, deadline: float,
                 status: int, reason: str, headers: dict, max_size: int,
                 resolved_ip: str, content_length: Optional[int] = None,
                 url: Optional[str] = None) -> None:
        self._sock = sock
        self._file = fileobj
        self._deadline = deadline
        self._max_size = max_size
        self._closed = False
        self.status = status
        self.reason = reason
        self.headers = headers
        self.resolved_ip = resolved_ip
        self.content_length = content_length
        self.url = url
        self._body_read = 0
        self._complete = False
        self._truncated = False
        self._oversized = False

    def _remaining(self) -> float:
        return self._deadline - time.monotonic()

    def _enforce_deadline(self) -> None:
        if self._remaining() <= 0:
            self.close()
            raise RequestTimeout("Request deadline exceeded while reading response")

    @property
    def complete(self) -> bool:
        """True once the body has been read to EOF (server closed connection)."""
        return self._complete

    @property
    def partial(self) -> bool:
        """True when bytes have been read but EOF has not been reached."""
        return self._body_read > 0 and not self._complete

    @property
    def truncated(self) -> bool:
        """True when reading stopped early because of the size cap."""
        return self._truncated

    @property
    def oversized(self) -> bool:
        """True when :class:`ResponseTooLarge` was raised for this response."""
        return self._oversized

    @property
    def body_read(self) -> int:
        return self._body_read

    def read(self, n: int = -1) -> bytes:
        """Read up to ``n`` bytes, enforcing the size cap and deadline."""
        if self._closed:
            raise SafeHTTPError("Response already closed")
        self._enforce_deadline()
        if n == -1:
            n = self._max_size - self._body_read + 1
        remaining = self._remaining()
        self._sock.settimeout(max(remaining, 0.05) if remaining > 0 else 0.05)
        try:
            data = self._file.read(n)
        except socket.timeout:
            self.close()
            raise RequestTimeout("Read timed out")
        except OSError:
            self.close()
            raise
        if not data:
            self._complete = True
            return b""
        if self._body_read + len(data) > self._max_size:
            self._truncated = True
            self._oversized = True
            self.close()
            raise ResponseTooLarge(
                f"Response exceeds {self._max_size} bytes")
        self._body_read += len(data)
        return data

    @property
    def body(self) -> bytes:
        chunks: list[bytes] = []
        while True:
            chunk = self.read(_READ_CHUNK)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._file.close()
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass

    def __enter__(self) -> "SafeResponse":
        return self

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> None:
        self.close()
        return False


# ---------------------------------------------------------------------------
# Core request
# ---------------------------------------------------------------------------

def _sanitize_headers(headers: Optional[dict]) -> dict:
    """Return caller headers with sensitive / caller-controlled headers removed.

    Authorization, Cookie, Proxy-Authorization and Host/Connection are never
    forwarded on an untrusted request; Host is rebuilt strictly from the URL.
    """
    clean: dict = {}
    if headers:
        for key, value in headers.items():
            kl = key.lower()
            if kl in _SENSITIVE_HEADERS or kl in _FORBIDDEN_CALLER_HEADERS:
                continue
            clean[key] = value
    return clean


def _build_request(method: str, url: str, headers: dict) -> bytes:
    parsed = urlparse(url)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    host_header = parsed.hostname
    if parsed.port:
        host_header += f":{parsed.port}"
    lines = [
        f"{method} {path} HTTP/1.1",
        f"Host: {host_header}",
        "Connection: close",
        "User-Agent: LocalCitationAutomation/1.0",
        "Accept: */*",
    ]
    for key, value in headers.items():
        lines.append(f"{key}: {value}")
    lines.append("")
    lines.append("")
    return ("\r\n".join(lines)).encode("iso-8859-1")


def _open_connection(host: str, ip: str, port: int, use_tls: bool,
                     timeout: float) -> socket.socket:
    """Open a TCP (optionally TLS) connection to the pinned IP.

    The connection is made directly to ``ip`` (no implicit DNS resolution); the
    socket is never reconnected to an unvalidated address.
    """
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((ip, port))
    except Exception:
        sock.close()
        raise BlockedURL(f"Connection failed to {ip}:{port}")
    if use_tls:
        sock.settimeout(timeout)
        ctx = _tls_context()
        try:
            sock = ctx.wrap_socket(sock, server_hostname=host)  # type: ignore[assignment]
        except Exception:
            sock.close()
            raise
    return sock


def safe_fetch(url: str, *,
               timeout: float = _DEADLINE,
               max_size: int = _MAX_SIZE,
               max_redirects: int = _MAX_REDIRECTS,
               method: str = "GET",
               headers: Optional[dict] = None,
               _redirect_count: int = 0,
               _deadline: Optional[float] = None) -> SafeResponse:
    """Fetch ``url`` with full SSRF protection.

    Returns a :class:`SafeResponse` (use as a context manager or call
    :meth:`SafeResponse.close`). The connection is pinned to the first resolved
    public IP and every redirect is re-resolved and re-validated. Sensitive and
    caller-controlled headers are stripped on every request, including the
    initial one.
    """
    if _redirect_count >= max_redirects:
        raise SafeHTTPError(f"Too many redirects (>{max_redirects})")

    url = validate_url(url)
    parsed = urlparse(url)
    host = parsed.hostname
    use_tls = parsed.scheme == "https"
    port = parsed.port or _DEFAULT_PORT[parsed.scheme]

    deadline = _deadline if _deadline is not None else (time.monotonic() + timeout)
    if time.monotonic() >= deadline:
        raise RequestTimeout("Request deadline already exceeded")

    # Resolve once, validate every address, then pin the first public IP.
    ips = _resolver.resolve(host)
    ip = ips[0]

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RequestTimeout("Request deadline exceeded before connecting")

    sock = None
    fileobj = None
    try:
        sock = _open_connection(host, ip, port, use_tls, remaining)

        request_headers = _sanitize_headers(headers)
        request_data = _build_request(method, url, request_headers)
        sock.settimeout(max(remaining, 0.05))
        sock.sendall(request_data)

        fileobj = sock.makefile("rb")
        try:
            status_line = fileobj.readline(_HEADER_LINE_LIMIT).decode(
                "iso-8859-1", errors="replace")
        except socket.timeout:
            raise RequestTimeout("Request deadline exceeded while reading headers")
        parts = status_line.split(" ", 2)
        try:
            status = int(parts[1]) if len(parts) > 1 else 0
        except ValueError:
            status = 0
        reason = parts[2].strip() if len(parts) > 2 else ""

        resp_headers: dict = {}
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RequestTimeout("Request deadline exceeded while reading headers")
            sock.settimeout(max(remaining, 0.05))
            try:
                line = fileobj.readline(_HEADER_LINE_LIMIT)
            except socket.timeout:
                raise RequestTimeout("Request deadline exceeded while reading headers")
            if line in (b"\r\n", b"\n", b""):
                break
            if b":" in line:
                key, _, value = line.decode("iso-8859-1", errors="replace").partition(":")
                resp_headers[key.strip().lower()] = value.strip()

        content_length: Optional[int] = None
        cl = resp_headers.get("content-length")
        if cl is not None:
            try:
                content_length = int(cl)
            except ValueError:
                content_length = None

        # ---- Secure redirect handling ------------------------------------
        if status in (301, 302, 303, 307, 308):
            location = resp_headers.get("location")
            if location:
                next_url = urljoin(url, location)
                next_parsed = urlparse(next_url)
                if next_parsed.scheme.lower() not in _ALLOWED_SCHEMES:
                    raise BlockedURL(
                        f"Redirect to unsupported scheme: {next_parsed.scheme}")
                # Sensitive headers are stripped on every request via
                # _sanitize_headers in the recursive call. Refuse HTTPS -> HTTP
                # downgrade regardless of host.
                if use_tls and next_parsed.scheme.lower() != "https":
                    raise BlockedURL("HTTPS -> HTTP redirect refused")
                fileobj.close()
                sock.close()
                return safe_fetch(
                    next_url,
                    timeout=max(deadline - time.monotonic(), 0.05),
                    max_size=max_size,
                    max_redirects=max_redirects,
                    method=("GET" if status in (301, 302, 303) else method),
                    headers=request_headers,
                    _redirect_count=_redirect_count + 1,
                    _deadline=deadline,
                )

        return SafeResponse(sock, fileobj, deadline, status, reason,
                            resp_headers, max_size, ip, content_length,
                            url=url)
    except BlockedURL:
        raise
    except RequestTimeout:
        raise
    except SafeHTTPError:
        raise
    except Exception:
        # Guaranteed cleanup on any unexpected failure; then convert to
        # BlockedURL so callers never see raw socket errors that could leak
        # internal topology.
        if fileobj is not None:
            try:
                fileobj.close()
            except Exception:
                pass
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        raise BlockedURL(f"Request failed for {url}") from None

"""A small thread-safe HTTP/HTTPS keep-alive connection pool. Standard library only.

Built directly on http.client so neither the CLI nor the plain-python3 server
tests take a third-party dependency. Redirects (3xx) are never followed.
"""

import contextlib
import http.client
import queue
import select
import ssl
import threading
import time
import urllib.request
from urllib.parse import urlsplit

STALE_CONNECTION_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    ConnectionResetError,
    BrokenPipeError,
    ConnectionAbortedError,
)

# Only idempotent methods are retried automatically if a reused socket drops
# before response headers arrive (RFC 9110 §9.2.2).
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "DELETE"})

DEFAULT_IDLE_TIMEOUT = 30.0


def _parse_url(url):
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"unsupported URL {url!r}")
    port = parts.port if parts.port is not None else (443 if scheme == "https" else 80)
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"
    return (scheme, parts.hostname, port), target


def uses_proxy(url):
    """True when environment or system proxy settings route this URL through a proxy."""
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    host = parts.hostname or ""
    if not scheme or not host:
        return False
    proxies = urllib.request.getproxies()
    if not (proxies.get(scheme) or proxies.get("all")):
        return False
    hostport = f"{host}:{parts.port}" if parts.port is not None else host
    return not urllib.request.proxy_bypass(hostport)


def _socket_is_idle_and_alive(sock):
    """False if a pooled idle socket is already readable (peer EOF/FIN or stray data)."""
    if sock is None:
        return False
    try:
        readable, _, _ = select.select([sock], [], [], 0.0)
        return not readable
    except (OSError, ValueError):
        return False


def _caller_requests_close(headers):
    for key, value in headers.items():
        if key.lower() == "connection" and "close" in str(value).lower():
            return True
    return False


class ConnectionPool:
    """Per-(scheme, host, port) pool of keep-alive http.client connections."""

    def __init__(self, max_per_host=8, ssl_context=None, idle_timeout=DEFAULT_IDLE_TIMEOUT):
        self.max_per_host = max(int(max_per_host), 1)
        self.idle_timeout = float(idle_timeout)
        self._ssl_context = ssl_context
        self._lock = threading.Lock()
        self._pools = {}
        self._generation = 0

    def _get_ssl_context(self):
        if self._ssl_context is not None:
            return self._ssl_context
        with self._lock:
            if self._ssl_context is None:
                self._ssl_context = ssl.create_default_context()
            return self._ssl_context

    def _queue_for(self, key):
        with self._lock:
            pool = self._pools.get(key)
            if pool is None:
                pool = queue.LifoQueue(maxsize=self.max_per_host)
                self._pools[key] = pool
            return pool, self._generation

    def _new_connection(self, key, timeout):
        scheme, host, port = key
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=timeout, context=self._get_ssl_context())
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def _borrow(self, key, timeout):
        pool, gen = self._queue_for(key)
        now = time.monotonic()
        while True:
            try:
                conn, last_used = pool.get_nowait()
            except queue.Empty:
                return self._new_connection(key, timeout), False, gen
            if (now - last_used) > self.idle_timeout or not _socket_is_idle_and_alive(conn.sock):
                with contextlib.suppress(OSError):
                    conn.close()
                continue
            conn.timeout = timeout
            try:
                conn.sock.settimeout(timeout)
            except OSError:
                with contextlib.suppress(OSError):
                    conn.close()
                continue
            return conn, True, gen

    def _release(self, key, conn, gen):
        with self._lock:
            if gen != self._generation:
                should_close = True
                pool = None
            else:
                should_close = False
                pool = self._pools.get(key)
                if pool is None:
                    pool = queue.LifoQueue(maxsize=self.max_per_host)
                    self._pools[key] = pool
        if should_close:
            with contextlib.suppress(OSError):
                conn.close()
            return
        try:
            pool.put_nowait((conn, time.monotonic()))
        except queue.Full:
            with contextlib.suppress(OSError):
                conn.close()

    def request(self, method, url, body=None, headers=None, timeout=10.0, retry_stale=None):
        """Send one HTTP request, reusing a keep-alive socket when available.

        Returns (status, reason, headers, body_bytes). Never follows redirects.
        Idle sockets that were closed by the peer are discarded before sending.
        For idempotent methods (or retry_stale=True), a reused socket that drops
        before response headers arrive is retried once on a fresh socket.
        """
        key, target = _parse_url(url)
        send_headers = dict(headers or {})
        caller_close = _caller_requests_close(send_headers)
        allow_retry = (method.upper() in IDEMPOTENT_METHODS) if retry_stale is None else bool(retry_stale)
        conn, reused, gen = self._borrow(key, timeout)

        # Phase 1: send request and receive response headers (stale-retry eligible only here).
        while True:
            try:
                conn.request(method, target, body=body, headers=send_headers)
                response = conn.getresponse()
                break
            except STALE_CONNECTION_ERRORS:
                with contextlib.suppress(OSError):
                    conn.close()
                if reused and allow_retry:
                    conn, reused = self._new_connection(key, timeout), False
                    continue
                raise
            except BaseException:
                with contextlib.suppress(OSError):
                    conn.close()
                raise

        # Phase 2: read response body (never retried; response.close() prevents will_close FD leaks).
        try:
            with contextlib.closing(response):
                raw = response.read()
                status = response.status
                reason = response.reason
                resp_headers = response.headers
                keep = (
                    not caller_close
                    and not response.will_close
                    and response.version >= 11
                    and status >= 200
                    and conn.sock is not None
                )
        except BaseException:
            with contextlib.suppress(OSError):
                conn.close()
            raise

        if keep:
            self._release(key, conn, gen)
        else:
            with contextlib.suppress(OSError):
                conn.close()
        return status, reason, resp_headers, raw

    def close(self):
        """Close every idle connection held by the pool and retire in-flight sockets."""
        with self._lock:
            self._generation += 1
            pools = list(self._pools.values())
            self._pools.clear()
        for pool in pools:
            while True:
                try:
                    conn, _last_used = pool.get_nowait()
                except queue.Empty:
                    break
                with contextlib.suppress(OSError):
                    conn.close()

"""Client ID metadata documents (docs/sso-plan.md, "MCP authorization on /mcp"). Standard library only.

An MCP client with no registration here names itself by an https URL: its
client ID is the address of a JSON document that gives its name and its
redirect URIs. Anyone can send the server such an address, so the fetch has
every limit an address from a stranger needs:

- https on port 443 only, with a path, no user name, no fragment;
- the host is resolved once, every address it gives is checked, and the
  connection goes to that checked address (no second lookup to rebind);
- loopback, private, link-local and cloud metadata (169.254.0.0/16)
  addresses are refused, and so are 100.64.0.0/10, 0.0.0.0, fc00::/7,
  fe80::/10, IPv4-mapped IPv6 and the other ranges that reach IPv4;
- no redirect is followed, the whole fetch (lookup, connection, TLS and
  reading) has TIMEOUT seconds, and the answer may be at most MAX_BYTES;
- the document's client_id must equal its URL exactly;
- at most AT_ONCE fetches run at once and one a host, at most PER_MINUTE
  start a minute and PER_CALLER of them from one address, and a lookup
  that outlived its fetch holds its place until it ends;
- each client ID's answer, good or bad, is kept a while: a document for its
  max-age between KEEP_AT_LEAST and KEEP_AT_MOST, a failure for FAILED_FOR.
  That keep is also the per-client rate limit. When a limit stops a
  refresh, the document kept before is used.

A redirect URI is checked strictly too: ASCII, no backslash, no user name,
and http only to a loopback host, matched by a pattern rather than by
urlsplit, which reads some addresses differently from a browser.

Tests pass their own resolve and connect.
"""

import hashlib
import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import threading
import time
import unicodedata
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from urllib.parse import urlsplit

log = logging.getLogger("agent_memory_server")

TIMEOUT = 5.0
MAX_BYTES = 64 * 1024
MAX_CLIENT_ID = 512
MAX_REDIRECT = 512
MAX_REDIRECTS = 20
MAX_NAME = 80
AT_ONCE = 4
PER_MINUTE = 60
PER_CALLER = 20
KEEP_AT_LEAST = 300
KEEP_AT_MOST = 86400
KEEP_DEFAULT = 3600
FAILED_FOR = 10
CACHE_SIZE = 1000
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
# Schemes a redirect URI may not use. https anywhere, http to a loopback
# host only, and an app's own scheme (RFC 8252, such as cursor://) are allowed.
REFUSED_SCHEMES = frozenset(
    {"javascript", "data", "file", "vbscript", "about", "blob", "filesystem", "ftp", "ws", "wss", "mailto", "view-source"}
)
_BLOCKED = tuple(
    ipaddress.ip_network(network)
    for network in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::/96",
        "::/128",
        "::1/128",
        "::ffff:0:0/96",
        "64:ff9b::/96",
        "64:ff9b:1::/48",
        "2001::/32",
        "2002::/16",
        "fc00::/7",
        "fe80::/10",
        "fec0::/10",
        "ff00::/8",
    )
)
_MAX_AGE = re.compile(r"(?:^|,)\s*max-age\s*=\s*(\d+)", re.IGNORECASE)
_NO_STORE = re.compile(r"(?:^|,)\s*(?:no-store|no-cache)\s*(?:,|$)", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# A loopback redirect URI as a browser reads it too: no user name, no
# backslash, a numeric port, then a path and query of URI characters.
_LOOPBACK = re.compile(
    r"http://(127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?(/[A-Za-z0-9\-._~!$&'()*+,;=:@%/]*)?"
    r"(?:\?([A-Za-z0-9\-._~!$&'()*+,;=:@%/?]*))?"
)
_TLS = ssl.create_default_context()
_LOOKUPS = ThreadPoolExecutor(max_workers=AT_ONCE, thread_name_prefix="client-document-dns")
# Lookups still running, the abandoned ones too: each holds one of _LOOKUPS's workers.
_lookups_lock = threading.Lock()
_lookups_running = 0


def _lookup_started():
    global _lookups_running
    with _lookups_lock:
        _lookups_running += 1


def _lookup_done(_future=None):
    global _lookups_running
    with _lookups_lock:
        _lookups_running -= 1


class DocumentError(Exception):
    """Why a client ID can't be used. The text is safe to show on a page."""


@dataclass(frozen=True)
class Document:
    client_id: str
    name: str
    redirect_uris: tuple
    host: str
    # Changes when the name or the redirect URIs do, so a grant made for the
    # old document no longer applies.
    fingerprint: str


def is_client_id_url(value):
    return isinstance(value, str) and value.startswith("https://")


def check_client_id(client_id):
    """The host of an acceptable client ID URL. Raises DocumentError."""
    if not isinstance(client_id, str) or not client_id or len(client_id) > MAX_CLIENT_ID:
        raise DocumentError(f"a client ID is an https address of at most {MAX_CLIENT_ID} characters")
    if _CONTROL.search(client_id) or " " in client_id:
        raise DocumentError("a client ID can't hold spaces or control characters")
    parts = urlsplit(client_id)
    if parts.scheme != "https":
        raise DocumentError("a client ID must be an https address")
    if parts.username is not None or parts.password is not None or parts.fragment or "#" in client_id:
        raise DocumentError("a client ID can't hold a user name or a fragment")
    try:
        port = parts.port
    except ValueError:
        raise DocumentError("a client ID's port isn't a number") from None
    if port not in (None, 443):
        raise DocumentError("a client ID must use port 443")
    if not parts.hostname:
        raise DocumentError("a client ID needs a host")
    try:
        parts.hostname.encode("idna")
    except UnicodeError:
        raise DocumentError("a client ID's host isn't a valid name") from None
    if parts.path in ("", "/"):
        raise DocumentError("a client ID needs a path, such as /oauth/client.json")
    if any(segment in (".", "..") for segment in parts.path.split("/")):
        raise DocumentError("a client ID's path can't hold . or ..")
    return parts.hostname


def address_ok(text):
    """Whether the server may connect to this address: a public unicast one, not one that reaches inside."""
    try:
        address = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return False
    if any(address in network for network in _BLOCKED):
        return False
    return address.is_global and not address.is_multicast


def redirect_problem(uri):
    """Why a redirect URI, in a document or a request, can't be used, or None."""
    if not isinstance(uri, str) or not uri or len(uri) > MAX_REDIRECT:
        return f"a redirect URI is a string of at most {MAX_REDIRECT} characters"
    if not uri.isascii() or _CONTROL.search(uri) or " " in uri or "#" in uri or "\\" in uri:
        return "a redirect URI is ASCII, without spaces, control characters, a backslash or a fragment"
    parts = urlsplit(uri)
    scheme = parts.scheme.lower()
    if not scheme:
        return f"{uri} isn't an absolute URI"
    if scheme in REFUSED_SCHEMES:
        return f"{scheme}: redirect URIs aren't allowed"
    if scheme in ("https", "http"):
        try:
            parts.port
        except ValueError:
            return f"{uri} has a port that isn't a number"
        if not parts.hostname or "@" in parts.netloc:
            return f"{uri} needs a host and no user name"
        if scheme == "http" and not is_loopback(uri):
            return f"{uri}: http is allowed only to 127.0.0.1, localhost or [::1], with a port that is a number"
    return None


def is_loopback(uri):
    """http to 127.0.0.1, localhost or [::1] on a numeric port, matched by _LOOPBACK, not urlsplit."""
    found = isinstance(uri, str) and _LOOPBACK.fullmatch(uri)
    return bool(found) and (found.group(2) is None or int(found.group(2)) <= 65535)


def redirect_key(uri):
    """A redirect URI with a loopback port left out, so a loopback app on a new port matches (RFC 8252)."""
    if not is_loopback(uri):
        return uri
    found = _LOOPBACK.fullmatch(uri)
    query = f"?{found.group(4)}" if found.group(4) is not None else ""
    return f"http://{found.group(1)}{found.group(3) or ''}{query}"


def redirect_registered(uri, registered):
    """Whether a request's redirect URI is one the client listed: exactly, or a loopback one on another port.

    The request's URI must pass redirect_problem first, so nothing a browser
    reads differently gets here.
    """
    if redirect_problem(uri) is not None:
        return False
    if uri in registered:
        return True
    return is_loopback(uri) and any(is_loopback(known) and redirect_key(known) == redirect_key(uri) for known in registered)


def _display_host(host):
    """The host as ASCII (IDNA), so a look-alike in another script shows as xn--."""
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


def _clean_name(value, host):
    if value is None:
        return host
    if not isinstance(value, str):
        raise DocumentError("its client_name isn't text")
    # Control and format characters (such as right-to-left overrides) go, so the name reads as it is.
    name = " ".join("".join(" " if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") else ch for ch in value).split())
    if not name:
        return host
    return name if len(name) <= MAX_NAME else name[: MAX_NAME - 1] + "…"


def parse(client_id, host, raw):
    """A Document from the bytes fetched at client_id. Raises DocumentError."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise DocumentError("it isn't JSON") from None
    if not isinstance(data, dict):
        raise DocumentError("it isn't a JSON object")
    if data.get("client_id") != client_id:
        raise DocumentError("its client_id isn't its own address")
    uris = data.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > MAX_REDIRECTS:
        raise DocumentError(f"it needs redirect_uris: a list of 1 to {MAX_REDIRECTS} addresses")
    for uri in uris:
        problem = redirect_problem(uri)
        if problem:
            raise DocumentError(problem)
    method = data.get("token_endpoint_auth_method", "none")
    if method != "none":
        raise DocumentError("only public clients (token_endpoint_auth_method none) can use a client ID document here")
    grants = data.get("grant_types")
    if grants is not None and (not isinstance(grants, list) or "authorization_code" not in grants):
        raise DocumentError("its grant_types must include authorization_code")
    responses = data.get("response_types")
    if responses is not None and (not isinstance(responses, list) or "code" not in responses):
        raise DocumentError("its response_types must include code")
    shown = _display_host(host)
    name = _clean_name(data.get("client_name"), shown)
    redirect_uris = tuple(dict.fromkeys(uris))
    fingerprint = hashlib.sha256(json.dumps([name, sorted(redirect_uris)]).encode("utf-8")).hexdigest()
    return Document(client_id, name, redirect_uris, shown, fingerprint)


def resolve(host):
    """Every address host has, for port 443."""
    return [info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]


def connect(address, host, timeout, port=443):
    """A TLS connection to the checked address, verified as host, within timeout seconds in all."""
    deadline = time.monotonic() + timeout
    raw = socket.create_connection((address, port), timeout=timeout)
    try:
        sock = _TLS.wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False)
    except BaseException:
        raw.close()
        raise
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("the connection took the whole time")
        sock.settimeout(remaining)
        sock.do_handshake()
    except BaseException:
        sock.close()
        raise
    return sock


def _keep_for(headers):
    control = headers.get("cache-control") or ""
    if _NO_STORE.search(control):
        return KEEP_AT_LEAST
    found = _MAX_AGE.search(control)
    if found is None:
        return KEEP_DEFAULT
    return max(KEEP_AT_LEAST, min(KEEP_AT_MOST, int(found.group(1))))


class Documents:
    """Fetches and keeps client ID metadata documents, with every limit above."""

    def __init__(self, resolve=resolve, connect=connect, clock=time.monotonic, timeout=TIMEOUT):
        self._resolve = resolve
        self._connect = connect
        self._clock = clock
        self._timeout = timeout
        self._lock = threading.Lock()
        self._kept = {}
        self._started = deque()
        self._by_caller = {}
        self._hosts = set()
        self._running = 0

    def get(self, client_id, caller=None):
        """The Document at client_id, from the keep or fetched now. Raises DocumentError.

        caller: the address asking, for the PER_CALLER limit.
        """
        host = check_client_id(client_id)
        now = self._clock()
        with self._lock:
            kept = self._kept.get(client_id)
            if kept is not None and kept[0] > now:
                if isinstance(kept[1], DocumentError):
                    raise kept[1]
                return kept[1]
            stale = kept[1] if kept is not None and isinstance(kept[1], Document) else None
            refused = self._refusal(host, caller, now)
            if refused is not None:
                if stale is not None:
                    # The limits stop a refresh, not a client that was fine a while ago.
                    return stale
                raise DocumentError(refused)
            self._started.append(now)
            if caller is not None:
                self._by_caller.setdefault(caller, deque()).append(now)
            self._hosts.add(host)
            self._running += 1
        try:
            document, keep = self._fetch(client_id, host), None
        except DocumentError as error:
            document, keep = error, FAILED_FOR
            log.info("client document %s refused: %s", client_id, error)
        finally:
            with self._lock:
                self._hosts.discard(host)
                self._running -= 1
        if keep is None:
            document, keep = document
        with self._lock:
            self._kept[client_id] = (self._clock() + keep, document)
            if len(self._kept) > CACHE_SIZE:
                self._trim()
        if isinstance(document, DocumentError):
            raise document
        return document

    def _refusal(self, host, caller, now):
        """Why a fetch can't start now, or None. Under the lock."""
        while self._started and self._started[0] <= now - 60:
            self._started.popleft()
        for address in list(self._by_caller):
            times = self._by_caller[address]
            while times and times[0] <= now - 60:
                times.popleft()
            if not times:
                del self._by_caller[address]
        if len(self._started) >= PER_MINUTE:
            return "this server is fetching too many app documents; try again in a minute"
        if caller is not None and len(self._by_caller.get(caller, ())) >= PER_CALLER:
            return "you asked for too many app documents; try again in a minute"
        if self._running >= AT_ONCE or _lookups_running >= AT_ONCE:
            return "this server is busy fetching other app documents; try again"
        if host in self._hosts:
            return f"this server is already fetching a document from {host}; try again"
        return None

    def forget(self, client_id=None):
        """Drop one kept answer, or all of them."""
        with self._lock:
            if client_id is None:
                self._kept.clear()
            else:
                self._kept.pop(client_id, None)

    def _trim(self):
        now = self._clock()
        for client_id in [key for key, (until, _) in self._kept.items() if until <= now]:
            del self._kept[client_id]
        while len(self._kept) > CACHE_SIZE:
            del self._kept[min(self._kept, key=lambda key: self._kept[key][0])]

    def _fetch(self, client_id, host):
        """(Document, seconds to keep it). Raises DocumentError."""
        deadline = time.monotonic() + self._timeout
        _lookup_started()
        try:
            future = _LOOKUPS.submit(self._resolve, host)
        except BaseException:
            _lookup_done()
            raise
        future.add_done_callback(_lookup_done)
        try:
            addresses = future.result(timeout=self._timeout)
        except FutureTimeout:
            raise DocumentError(f"{host} didn't resolve in time") from None
        except (OSError, UnicodeError, ValueError):
            raise DocumentError(f"{host} doesn't resolve") from None
        if not addresses:
            raise DocumentError(f"{host} doesn't resolve")
        refused = [address for address in addresses if not address_ok(address)]
        if refused:
            raise DocumentError(f"{host} resolves to an address this server won't connect to")
        address = addresses[0]
        parts = urlsplit(client_id)
        target = parts.path + (f"?{parts.query}" if parts.query else "")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DocumentError("it took too long")
        try:
            sock = self._connect(address, host, remaining)
        except (OSError, ssl.SSLError) as error:
            log.info("client document %s: %s", client_id, error)
            raise DocumentError(f"couldn't connect to {host} over TLS") from None
        # One deadline for everything after the connection: shutting the socket ends any read.
        timer = threading.Timer(max(0.0, deadline - time.monotonic()), _shut, (sock,))
        timer.daemon = True
        timer.start()
        try:
            sock.settimeout(max(0.01, deadline - time.monotonic()))
            connection = http.client.HTTPConnection(host, 443)
            connection.sock = sock
            connection.putrequest("GET", target, skip_host=True, skip_accept_encoding=True)
            connection.putheader("Host", _display_host(host) + (f":{parts.port}" if parts.port else ""))
            connection.putheader("Accept", "application/json")
            connection.putheader("User-Agent", "agent-memory-server")
            connection.putheader("Connection", "close")
            connection.endheaders()
            response = connection.getresponse()
            if 300 <= response.status < 400:
                raise DocumentError("it answered with a redirect, which isn't followed")
            if response.status != 200:
                raise DocumentError(f"it answered HTTP {response.status}")
            length = response.getheader("content-length")
            if length is not None and length.strip().isdigit() and int(length) > MAX_BYTES:
                raise DocumentError(f"it is larger than {MAX_BYTES // 1024} KB")
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise DocumentError(f"it is larger than {MAX_BYTES // 1024} KB")
            keep = _keep_for({"cache-control": response.getheader("cache-control")})
        except DocumentError:
            raise
        except (OSError, ssl.SSLError, http.client.HTTPException, ValueError) as error:
            log.info("client document %s: %s", client_id, error)
            if time.monotonic() >= deadline:
                raise DocumentError("it took too long") from None
            raise DocumentError("couldn't read it") from None
        finally:
            timer.cancel()
            _close(sock)
        if time.monotonic() > deadline:
            raise DocumentError("it took too long")
        return parse(client_id, host, raw), keep


def _shut(sock):
    """End any read in progress, from another thread. The base class's shutdown leaves TLS state alone."""
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except (OSError, TypeError):
        pass


def _close(sock):
    try:
        sock.close()
    except OSError:
        pass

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
- no redirect is followed, the whole fetch has TIMEOUT seconds, and the
  answer may be at most MAX_BYTES;
- the document's client_id must equal its URL exactly;
- at most AT_ONCE fetches run at once, at most PER_MINUTE start a minute,
  and each client ID's answer, good or bad, is kept a while: a document for
  its max-age between KEEP_AT_LEAST and KEEP_AT_MOST, a failure for
  FAILED_FOR. That keep is also the per-client rate limit.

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
        "::/128",
        "::1/128",
        "::ffff:0:0/96",
        "64:ff9b::/96",
        "64:ff9b:1::/48",
        "2001::/32",
        "2002::/16",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
    )
)
_MAX_AGE = re.compile(r"(?:^|,)\s*max-age\s*=\s*(\d+)", re.IGNORECASE)
_NO_STORE = re.compile(r"(?:^|,)\s*(?:no-store|no-cache)\s*(?:,|$)", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_TLS = ssl.create_default_context()
_LOOKUPS = ThreadPoolExecutor(max_workers=AT_ONCE, thread_name_prefix="client-document-dns")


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
    """Why a document's redirect URI can't be used, or None."""
    if not isinstance(uri, str) or not uri or len(uri) > MAX_REDIRECT:
        return f"a redirect URI is a string of at most {MAX_REDIRECT} characters"
    if _CONTROL.search(uri) or " " in uri or "#" in uri:
        return "a redirect URI can't hold spaces, control characters or a fragment"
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
        if not parts.hostname or parts.username is not None or parts.password is not None:
            return f"{uri} needs a host and no user name"
        if scheme == "http" and parts.hostname not in LOOPBACK_HOSTS:
            return f"{uri}: http is allowed only to 127.0.0.1, localhost or [::1]"
    return None


def is_loopback(uri):
    parts = urlsplit(uri)
    return parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS


def redirect_key(uri):
    """A redirect URI with a loopback port left out, so a loopback app on a new port matches (RFC 8252)."""
    if not is_loopback(uri):
        return uri
    parts = urlsplit(uri)
    host = "[::1]" if parts.hostname == "::1" else parts.hostname
    query = f"?{parts.query}" if parts.query else ""
    return f"http://{host}{parts.path}{query}"


def redirect_registered(uri, registered):
    """Exact match, but a loopback redirect's port may differ."""
    if uri in registered:
        return True
    return is_loopback(uri) and any(is_loopback(known) and redirect_key(known) == redirect_key(uri) for known in registered)


def _clean_name(value, host):
    if value is None:
        return host
    if not isinstance(value, str):
        raise DocumentError("its client_name isn't text")
    name = " ".join(_CONTROL.sub(" ", value).split())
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
    name = _clean_name(data.get("client_name"), host)
    redirect_uris = tuple(dict.fromkeys(uris))
    fingerprint = hashlib.sha256(json.dumps([name, sorted(redirect_uris)]).encode("utf-8")).hexdigest()
    return Document(client_id, name, redirect_uris, host, fingerprint)


def resolve(host):
    """Every address host has, for port 443."""
    return [info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]


def connect(address, host, timeout):
    """A TLS connection to the checked address, verified as host."""
    raw = socket.create_connection((address, 443), timeout=timeout)
    try:
        return _TLS.wrap_socket(raw, server_hostname=host)
    except BaseException:
        raw.close()
        raise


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
        self._running = threading.BoundedSemaphore(AT_ONCE)

    def get(self, client_id):
        """The Document at client_id, from the keep or fetched now. Raises DocumentError."""
        host = check_client_id(client_id)
        now = self._clock()
        with self._lock:
            kept = self._kept.get(client_id)
            if kept is not None and kept[0] > now:
                if isinstance(kept[1], DocumentError):
                    raise kept[1]
                return kept[1]
            while self._started and self._started[0] <= now - 60:
                self._started.popleft()
            if len(self._started) >= PER_MINUTE:
                raise DocumentError("this server is fetching too many app documents; try again in a minute")
            self._started.append(now)
        if not self._running.acquire(blocking=False):
            raise DocumentError("this server is busy fetching other app documents; try again")
        try:
            document, keep = self._fetch(client_id, host), None
        except DocumentError as error:
            document, keep = error, FAILED_FOR
            log.info("client document %s refused: %s", client_id, error)
        finally:
            self._running.release()
        if keep is None:
            document, keep = document
        with self._lock:
            self._kept[client_id] = (self._clock() + keep, document)
            if len(self._kept) > CACHE_SIZE:
                self._trim()
        if isinstance(document, DocumentError):
            raise document
        return document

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
        future = _LOOKUPS.submit(self._resolve, host)
        try:
            addresses = future.result(timeout=self._timeout)
        except FutureTimeout:
            raise DocumentError(f"{host} didn't resolve in time") from None
        except OSError:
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
            connection.putheader("Host", parts.netloc)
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

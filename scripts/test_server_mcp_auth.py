#!/usr/bin/env python3
"""MCP authorization (docs/sso-plan.md, S3a): client ID metadata documents, consent, and /mcp tokens.

The document fetcher's tests need only the standard library: a local HTTP
server stands in for an app's host, and the tests pass their own resolve and
connect. The flow's tests need the server extra (scripts/test-server), and
drive the MCP SDK's own OAuth client against the app with the fake provider.
"""

import asyncio
import html
import importlib.util
import json
import logging
import re
import secrets
import socket
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

HAVE_SERVER = all(importlib.util.find_spec(name) for name in ("starlette", "httpx", "jwt", "cryptography", "mcp"))

from agent_memory_server import client_documents, grants, members
from agent_memory_server.client_documents import DocumentError, Documents
from agent_memory_server.embedding import Embedding
from agent_memory_server.qdrant import Qdrant
from agent_memory_server.settings import Settings
from agent_memory_server.store import ServerStore
from server_doubles import CLIENT_ID, CLIENT_SECRET, ISSUER, FakeProvider, FakeQdrant, HashEmbedder

if HAVE_SERVER:
    from starlette.testclient import TestClient

    from agent_memory_server import oauth, oidc
    from agent_memory_server.app import create_app

PUBLIC = "https://memory.acme.test"
MCP = PUBLIC + "/mcp"
APP = "https://app.example/oauth/client.json"
OTHER_APP = "https://other.example/client.json"
APP_REDIRECT = "http://127.0.0.1:3000/callback"
WEB_REDIRECT = "https://app.example/callback"
PUBLIC_ADDRESS = "93.184.216.34"
PROTOCOL = "2025-06-18"


def document(client_id=APP, **changes):
    found = {
        "client_id": client_id,
        "client_name": "Example App",
        "redirect_uris": [APP_REDIRECT, WEB_REDIRECT],
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
    }
    found.update(changes)
    return found


def query_of(url):
    return {name: values[0] for name, values in parse_qs(urlsplit(url).query).items()}


class AppHost:
    """A local HTTP server standing in for every app's host.

    routes maps a path to (status, headers, body). connect() ignores the
    address it's given and connects here, recording it, so the tests see
    which address the fetcher chose. resolve() answers from addresses.
    """

    def __init__(self):
        self.routes = {}
        self.delay = 0
        self.requests = []
        self.connected = []
        self.resolved = []
        self.addresses = {"app.example": [PUBLIC_ADDRESS], "other.example": [PUBLIC_ADDRESS]}
        host = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                host.requests.append((self.path, self.headers.get("Host")))
                if host.delay:
                    time.sleep(host.delay)
                status, headers, body = host.routes.get(self.path, (404, {}, b"not here"))
                try:
                    self.send_response(status)
                    for name, value in headers.items():
                        self.send_header(name, value)
                    if "Content-Length" not in headers and not headers.get("_no_length"):
                        self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def serve(self, client_id, body=None, status=200, headers=None):
        path = urlsplit(client_id).path
        raw = body if isinstance(body, bytes) else json.dumps(document(client_id) if body is None else body).encode()
        self.routes[path] = (status, {"Content-Type": "application/json", **(headers or {})}, raw)

    def resolve(self, host):
        self.resolved.append(host)
        found = self.addresses.get(host)
        if found is None:
            raise socket.gaierror("no such host")
        return list(found)

    def connect(self, address, host, timeout):
        self.connected.append((address, host))
        return socket.create_connection(("127.0.0.1", self.server.server_port), timeout=timeout)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class DocumentCase(unittest.TestCase):
    def setUp(self):
        quiet = logging.NullHandler()
        logging.getLogger("agent_memory_server").addHandler(quiet)
        self.addCleanup(logging.getLogger("agent_memory_server").removeHandler, quiet)
        self.host = AppHost()
        self.addCleanup(self.host.stop)
        self.clock = Clock()
        self.documents = Documents(resolve=self.host.resolve, connect=self.host.connect, clock=self.clock, timeout=2.0)

    def refused(self, client_id=APP):
        with self.assertRaises(DocumentError) as caught:
            self.documents.get(client_id)
        return str(caught.exception)


class DocumentFetchTest(DocumentCase):
    def test_a_valid_document(self):
        self.host.serve(APP)
        found = self.documents.get(APP)
        self.assertEqual((found.client_id, found.name, found.host), (APP, "Example App", "app.example"))
        self.assertEqual(found.redirect_uris, (APP_REDIRECT, WEB_REDIRECT))
        self.assertEqual(self.host.requests, [("/oauth/client.json", "app.example")])
        # It connected to the address it checked, as the host it verifies.
        self.assertEqual(self.host.connected, [(PUBLIC_ADDRESS, "app.example")])

    def test_a_client_id_that_isnt_its_url(self):
        self.host.serve(APP, document(client_id="https://app.example/other.json"))
        self.assertIn("client_id isn't its own address", self.refused())

    def test_a_redirect_is_not_followed(self):
        self.host.routes["/oauth/client.json"] = (302, {"Location": "/moved.json"}, b"")
        self.host.serve("https://app.example/moved.json", document())
        self.assertIn("redirect", self.refused())
        self.assertEqual([path for path, _ in self.host.requests], ["/oauth/client.json"])

    def test_a_document_over_64_kb(self):
        big = document(padding="x" * (client_documents.MAX_BYTES + 10))
        self.host.serve(APP, big)
        self.assertIn("larger than 64 KB", self.refused())

    def test_a_document_over_64_kb_without_a_length(self):
        big = json.dumps(document(padding="x" * (client_documents.MAX_BYTES + 10))).encode()
        self.host.routes["/oauth/client.json"] = (200, {"_no_length": "1"}, big)
        self.assertIn("larger than 64 KB", self.refused())

    def test_a_timeout(self):
        self.documents = Documents(resolve=self.host.resolve, connect=self.host.connect, clock=self.clock, timeout=0.3)
        self.host.serve(APP)
        self.host.delay = 1.5
        started = time.monotonic()
        self.assertIn("took too long", self.refused())
        self.assertLess(time.monotonic() - started, 1.2)

    def test_addresses_that_reach_inside_are_refused(self):
        for address in (
            "10.0.0.8",
            "172.16.4.1",
            "192.168.1.1",
            "127.0.0.1",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "::1",
            "fe80::1",
            "fc00::5",
            "::ffff:10.0.0.8",
            "::ffff:93.184.216.34",
            "64:ff9b::a00:8",
            "2002:a00:8::1",
            "224.0.0.1",
        ):
            with self.subTest(address=address):
                self.documents.forget()
                self.host.addresses["app.example"] = [address]
                self.host.serve(APP)
                self.assertIn("won't connect to", self.refused())
        self.assertEqual(self.host.connected, [])

    def test_one_inside_address_among_public_ones_is_refused(self):
        self.host.addresses["app.example"] = [PUBLIC_ADDRESS, "10.0.0.8"]
        self.host.serve(APP)
        self.assertIn("won't connect to", self.refused())
        self.assertEqual(self.host.connected, [])

    def test_a_host_that_turns_private_on_the_next_lookup(self):
        self.host.serve(APP)
        self.documents.get(APP)
        self.host.addresses["app.example"] = ["10.0.0.8"]
        self.clock.now += client_documents.KEEP_DEFAULT + 1
        self.assertIn("won't connect to", self.refused())
        # One connection, to the public address; each fetch resolved once.
        self.assertEqual(self.host.connected, [(PUBLIC_ADDRESS, "app.example")])
        self.assertEqual(self.host.resolved, ["app.example", "app.example"])

    def test_client_id_shapes(self):
        for client_id, words in (
            ("http://app.example/client.json", "https"),
            ("https://app.example:8443/client.json", "port 443"),
            ("https://app.example", "path"),
            ("https://app.example/", "path"),
            ("https://user@app.example/client.json", "user name"),
            ("https://app.example/client.json#x", "fragment"),
            ("https://app.example/a/../client.json", ". or .."),
            ("https://app.example/" + "a" * 600, "at most"),
        ):
            with self.subTest(client_id=client_id):
                self.assertIn(words, self.refused(client_id))
        self.assertEqual(self.host.resolved, [])
        self.assertIsNone(client_documents.check_client_id("https://app.example:443/client.json") and None)

    def test_a_host_that_doesnt_resolve(self):
        self.assertIn("doesn't resolve", self.refused("https://nowhere.example/client.json"))

    def test_bad_documents(self):
        for body, words in (
            (b"not json", "isn't JSON"),
            (b"[1]", "isn't a JSON object"),
            (document(redirect_uris=[]), "redirect_uris"),
            (document(redirect_uris=["javascript:alert(1)"]), "javascript"),
            (document(redirect_uris=["http://app.example/callback"]), "http is allowed only"),
            (document(redirect_uris=["https://app.example/cb#x"]), "fragment"),
            (document(token_endpoint_auth_method="client_secret_basic"), "public clients"),
            (document(grant_types=["client_credentials"]), "authorization_code"),
            (document(response_types=["token"]), "code"),
            (document(client_name=5), "client_name"),
        ):
            with self.subTest(body=body):
                self.documents.forget()
                self.host.serve(APP, body)
                self.assertIn(words, self.refused())

    def test_names_are_cleaned_and_an_apps_own_scheme_is_allowed(self):
        self.host.serve(APP, document(client_name="Example\n\tApp " + "x" * 200, redirect_uris=["cursor://anysphere/cb"]))
        found = self.documents.get(APP)
        self.assertTrue(found.name.startswith("Example App x"))
        self.assertLessEqual(len(found.name), client_documents.MAX_NAME)
        self.assertEqual(found.redirect_uris, ("cursor://anysphere/cb",))
        self.host.serve(APP, document(client_name=None))
        self.documents.forget()
        self.assertEqual(self.documents.get(APP).name, "app.example")


class DocumentKeepTest(DocumentCase):
    def test_a_document_is_kept_and_a_change_is_seen_after(self):
        self.host.serve(APP)
        first = self.documents.get(APP)
        self.documents.get(APP)
        self.assertEqual(len(self.host.requests), 1)
        self.host.serve(APP, document(client_name="Renamed"))
        self.clock.now += client_documents.KEEP_DEFAULT + 1
        second = self.documents.get(APP)
        self.assertEqual(second.name, "Renamed")
        self.assertNotEqual(first.fingerprint, second.fingerprint)

    def test_max_age_is_kept_between_five_minutes_and_a_day(self):
        for control, kept in (("max-age=10", 300), ("max-age=99999999", 86400), ("no-store", 300), ("public, max-age=900", 900)):
            with self.subTest(control=control):
                self.documents.forget()
                self.host.requests.clear()
                self.host.serve(APP, headers={"Cache-Control": control})
                self.documents.get(APP)
                self.clock.now += kept - 1
                self.documents.get(APP)
                self.assertEqual(len(self.host.requests), 1)
                self.clock.now += 2
                self.documents.get(APP)
                self.assertEqual(len(self.host.requests), 2)

    def test_a_failure_is_kept_briefly(self):
        self.host.serve(APP, document(client_id="https://elsewhere.example/x.json"))
        self.refused()
        self.refused()
        self.assertEqual(len(self.host.requests), 1)
        self.clock.now += client_documents.FAILED_FOR + 1
        self.refused()
        self.assertEqual(len(self.host.requests), 2)

    def test_fetches_a_minute_are_capped(self):
        self.addCleanup(setattr, client_documents, "PER_MINUTE", client_documents.PER_MINUTE)
        client_documents.PER_MINUTE = 2
        for number in range(2):
            self.host.serve(f"https://app.example/{number}.json")
            self.documents.get(f"https://app.example/{number}.json")
        self.host.serve("https://app.example/2.json")
        self.assertIn("too many", self.refused("https://app.example/2.json"))
        self.clock.now += 61
        self.documents.get("https://app.example/2.json")

    def test_fetches_at_once_are_capped(self):
        self.documents._running = client_documents.AT_ONCE
        self.host.serve(APP)
        self.assertIn("busy", self.refused())

    def test_one_fetch_a_host_at_once(self):
        self.documents._hosts.add("app.example")
        self.host.serve(APP)
        self.assertIn("already fetching a document from app.example", self.refused())
        self.host.serve(OTHER_APP)
        self.assertEqual(self.documents.get(OTHER_APP).client_id, OTHER_APP)

    def test_fetches_from_one_address_are_capped(self):
        self.addCleanup(setattr, client_documents, "PER_CALLER", client_documents.PER_CALLER)
        client_documents.PER_CALLER = 2
        for number in range(3):
            self.host.serve(f"https://app.example/{number}.json")
        for number in range(2):
            self.documents.get(f"https://app.example/{number}.json", "198.51.100.7")
        with self.assertRaises(DocumentError) as caught:
            self.documents.get("https://app.example/2.json", "198.51.100.7")
        self.assertIn("you asked for too many", str(caught.exception))
        # Another address still gets its fetch, and the first one does a minute later.
        self.documents.get("https://app.example/2.json", "198.51.100.8")
        self.documents.forget()
        self.clock.now += 61
        self.documents.get("https://app.example/2.json", "198.51.100.7")

    def test_a_known_document_is_used_when_a_limit_stops_its_refresh(self):
        self.host.serve(APP)
        first = self.documents.get(APP)
        self.clock.now += client_documents.KEEP_DEFAULT + 1
        self.documents._running = client_documents.AT_ONCE
        self.assertIs(self.documents.get(APP), first)
        self.assertEqual(len(self.host.requests), 1)
        # An app it never fetched still waits.
        self.host.serve(OTHER_APP)
        self.assertIn("busy", self.refused(OTHER_APP))

    def test_lookups_that_outlive_their_fetch_hold_their_places(self):
        stuck = threading.Event()
        self.addCleanup(stuck.set)

        def slow(host):
            stuck.wait(10)
            return [PUBLIC_ADDRESS]

        documents = Documents(resolve=slow, connect=self.host.connect, clock=self.clock, timeout=0.2)
        for number in range(client_documents.AT_ONCE):
            with self.assertRaises(DocumentError) as caught:
                documents.get(f"https://app.example/{number}.json")
            self.assertIn("didn't resolve in time", str(caught.exception))
        started = time.monotonic()
        with self.assertRaises(DocumentError) as caught:
            documents.get("https://other.example/client.json")
        self.assertIn("busy", str(caught.exception))
        self.assertLess(time.monotonic() - started, 0.1)
        stuck.set()
        deadline = time.monotonic() + 5
        while client_documents._lookups_running and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(client_documents._lookups_running, 0)
        self.host.serve(OTHER_APP)
        self.assertEqual(self.documents.get(OTHER_APP).client_id, OTHER_APP)

    def test_a_host_name_that_cant_be_one(self):
        self.assertIn("valid name", self.refused("https://" + "a" * 64 + ".example/client.json"))
        self.assertIn("valid name", self.refused("https://app..example/client.json"))

        def bad(host):
            raise UnicodeError("label empty or too long")

        documents = Documents(resolve=bad, connect=self.host.connect, clock=self.clock)
        with self.assertRaises(DocumentError) as caught:
            documents.get(APP)
        self.assertIn("doesn't resolve", str(caught.exception))

    def test_ipv4_compatible_and_site_local_ipv6_are_refused(self):
        for address in ("::7f00:1", "::a00:8", "fec0::1"):
            with self.subTest(address=address):
                self.assertFalse(client_documents.address_ok(address))

    def test_a_name_loses_format_characters_and_a_host_shows_as_ascii(self):
        self.host.serve(APP, document(client_name="Good\u202eppA\u2066 Tool"))
        self.assertEqual(self.documents.get(APP).name, "Good ppA Tool")
        look_alike = "https://\u0430pp.example/client.json"
        self.host.addresses["\u0430pp.example"] = [PUBLIC_ADDRESS]
        self.host.serve(look_alike, document(client_id=look_alike, client_name=None))
        found = self.documents.get(look_alike)
        self.assertTrue(found.host.startswith("xn--"), found.host)
        self.assertEqual(found.name, found.host)


def _openssl(*args, cwd):
    import subprocess

    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True, timeout=30)


class RealConnectTest(unittest.TestCase):
    """client_documents.connect itself, against a local TLS server with a CA made for the test."""

    @classmethod
    def setUpClass(cls):
        import shutil

        if shutil.which("openssl") is None:
            raise unittest.SkipTest("needs the openssl command to make a test CA")
        cls.folder = tempfile.TemporaryDirectory()
        where = cls.folder.name
        Path(where, "leaf.ext").write_text(
            "subjectAltName=DNS:app.example\n"
            "basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature\n"
            "extendedKeyUsage=serverAuth\n"
            "subjectKeyIdentifier=hash\n"
            "authorityKeyIdentifier=keyid\n"
        )
        Path(where, "ca.ext").write_text(
            "basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n"
        )
        key = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes")
        try:
            _openssl("req", "-new", *key, "-keyout", "ca.key", "-out", "ca.csr", "-subj", "/CN=agent-memory test CA", cwd=where)
            _openssl(
                "x509", "-req", "-in", "ca.csr", "-signkey", "ca.key", "-out", "ca.pem", "-days", "2",
                "-extfile", "ca.ext", cwd=where,
            )
            _openssl("req", "-new", *key, "-keyout", "leaf.key", "-out", "leaf.csr", "-subj", "/CN=app.example", cwd=where)
            _openssl(
                "x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-set_serial", "2",
                "-out", "leaf.pem", "-days", "2", "-extfile", "leaf.ext", cwd=where,
            )
        except Exception as error:  # an openssl too old for these flags
            cls.folder.cleanup()
            raise unittest.SkipTest(f"openssl couldn't make a test CA: {error}")

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def setUp(self):
        where = self.folder.name
        trusting = ssl.create_default_context(cafile=str(Path(where, "ca.pem")))
        self.addCleanup(setattr, client_documents, "_TLS", client_documents._TLS)
        client_documents._TLS = trusting
        self.names = []
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(str(Path(where, "leaf.pem")), str(Path(where, "leaf.key")))
        server.sni_callback = lambda sock, name, context: self.names.append(name)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.listener.close)
        self.port = self.listener.getsockname()[1]

        def serve():
            while True:
                try:
                    raw, _ = self.listener.accept()
                except OSError:
                    return
                try:
                    with server.wrap_socket(raw, server_side=True) as tls:
                        tls.recv(1)
                except (OSError, ssl.SSLError):
                    pass

        threading.Thread(target=serve, daemon=True).start()

    def test_it_verifies_the_host_and_sends_it_as_sni(self):
        sock = client_documents.connect("127.0.0.1", "app.example", 2.0, port=self.port)
        sock.close()
        self.assertEqual(self.names, ["app.example"])
        with self.assertRaises(ssl.SSLCertVerificationError):
            client_documents.connect("127.0.0.1", "other.example", 2.0, port=self.port)
        self.assertEqual(self.names, ["app.example", "other.example"])

    def test_the_handshake_shares_the_connections_time(self):
        silent = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(silent.close)
        started = time.monotonic()
        with self.assertRaises((TimeoutError, OSError)):
            client_documents.connect("127.0.0.1", "app.example", 0.4, port=silent.getsockname()[1])
        self.assertLess(time.monotonic() - started, 0.7)


class RedirectRulesTest(unittest.TestCase):
    def test_a_loopback_port_may_differ(self):
        registered = (APP_REDIRECT, WEB_REDIRECT)
        self.assertTrue(client_documents.redirect_registered("http://127.0.0.1:4000/callback", registered))
        self.assertTrue(client_documents.redirect_registered(WEB_REDIRECT, registered))
        self.assertFalse(client_documents.redirect_registered("http://127.0.0.1:4000/other", registered))
        self.assertFalse(client_documents.redirect_registered("http://localhost:3000/callback", registered))
        self.assertFalse(client_documents.redirect_registered("https://app.example:8443/callback", registered))
        self.assertEqual(client_documents.redirect_key("http://[::1]:5000/cb?x=1"), "http://[::1]/cb?x=1")

    def test_addresses_a_browser_reads_differently_never_match(self):
        registered = (APP_REDIRECT, WEB_REDIRECT, "http://localhost/cb")
        for uri in (
            "http://evil.example\\@127.0.0.1/callback",
            "http://evil.example\\@127.0.0.1:3000/callback",
            "http://127.0.0.1:3000\\@evil.example/callback",
            "http://evil.example@127.0.0.1:3000/callback",
            "http://127.0.0.1:3000@evil.example/callback",
            "http://127.0.0.1:3000/callback#x",
            "http://127.0.0.1:3000/callback\\..\\x",
            "http://127.0.0.1:99999/callback",
            "http://127.0.0.1:3000/callback\u00e9",
            "http://localhost.evil.example/cb",
            "http://localhost:80.evil.example/cb",
            "https://app.example@evil.example/callback",
            "https://app.example/callback " + "x",
        ):
            with self.subTest(uri=uri):
                self.assertFalse(client_documents.redirect_registered(uri, registered))
                self.assertFalse(client_documents.redirect_registered(uri, registered + (uri,)))
        self.assertTrue(client_documents.redirect_registered("http://localhost:8123/cb", registered))

    def test_a_document_cant_list_an_address_a_browser_reads_differently(self):
        for uri in ("http://evil.example\\@127.0.0.1/callback", "https://good.example@evil.example/", "http://127.0.0.1:x/cb"):
            with self.subTest(uri=uri):
                self.assertIsNotNone(client_documents.redirect_problem(uri))


@unittest.skipUnless(HAVE_SERVER, "needs the server extra (scripts/test-server)")
class McpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        quiet = logging.NullHandler()
        logging.getLogger("agent_memory_server").addHandler(quiet)
        self.addCleanup(logging.getLogger("agent_memory_server").removeHandler, quiet)
        data = Path(self.tmp.name)
        secret = data / "oidc_client_secret"
        secret.write_text(CLIENT_SECRET + "\n")
        self.settings = Settings.from_env(
            {
                "AGENT_MEMORY_SERVER_DATA": str(data),
                "AGENT_MEMORY_PUBLIC_URL": PUBLIC,
                "AGENT_MEMORY_OIDC_ISSUER": ISSUER,
                "AGENT_MEMORY_OIDC_CLIENT_ID": CLIENT_ID,
                "AGENT_MEMORY_OIDC_CLIENT_SECRET_FILE": str(secret),
            }
        )
        self.store = ServerStore(self.settings.db_path)
        self.fake = FakeProvider()
        provider = oidc.Provider(ISSUER, CLIENT_ID, fetch=self.fake.fetch)
        self.host = AppHost()
        self.addCleanup(self.host.stop)
        self.host.serve(APP)
        self.host.serve(OTHER_APP, document(OTHER_APP, client_name="Other App"))
        self.documents = Documents(resolve=self.host.resolve, connect=self.host.connect)
        embedding = Embedding(self.store, HashEmbedder(), Qdrant("http://qdrant:6333", transport=FakeQdrant()))
        self.app = create_app(self.settings, self.store, embedding, retry_seconds=0, provider=provider, documents=self.documents)
        self.client = TestClient(self.app, base_url=PUBLIC, follow_redirects=False)
        members.add_owner(self.store, "miguel@acme.test", "miguel", "Acme", "Platform")
        members.invite(self.store, "alice@acme.test", "alice", "member", "Platform")
        self.verifier = secrets.token_urlsafe(48)

    def authorize(self, client_id=APP, redirect_uri=APP_REDIRECT, **params):
        query = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "code_challenge": oauth.challenge_of(self.verifier),
            "code_challenge_method": "S256",
            "state": "app-state",
            "resource": MCP,
            "scope": "read",
            **params,
        }
        return self.client.get("/oauth/authorize", params={name: value for name, value in query.items() if value is not None})

    def answer(self, page, action="allow", origin=PUBLIC):
        self.assertEqual(page.status_code, 200, page.text)
        data = {name: html.unescape(value) for name, value in re.findall(r'name="(pending|value|step)" value="([^"]+)"', page.text)}
        data["action"] = action
        return self.client.post("/oauth/consent", data=data, headers={"Origin": origin} if origin else {})

    def where(self, response):
        if response.status_code == 302:
            return response.headers["location"]
        self.assertEqual(response.status_code, 200, response.text)
        found = re.search(r'<meta http-equiv="refresh" content="0;url=([^"]+)">', response.text)
        self.assertIsNotNone(found, response.text)
        return html.unescape(found.group(1))

    def at_provider(self, location, email="alice@acme.test", sub="sub-alice"):
        self.assertTrue(location.startswith(ISSUER), location)
        return self.client.get(self.fake.authorize(location, email=email, sub=sub))

    def code(self, response, redirect_uri=APP_REDIRECT):
        location = self.where(response)
        self.assertTrue(location.startswith(redirect_uri + "?"), location)
        answer = query_of(location)
        self.assertNotIn("error", answer, answer)
        self.assertEqual((answer["state"], answer["iss"]), ("app-state", PUBLIC))
        return answer["code"]

    def first_time(self, client_id=APP, redirect_uri=APP_REDIRECT, email="alice@acme.test", sub="sub-alice"):
        """The consent page, Allow, the provider: the code."""
        page = self.authorize(client_id, redirect_uri)
        self.assertIn("Allow", page.text)
        return self.code(self.at_provider(self.where(self.answer(page)), email, sub), redirect_uri)

    def exchange(self, code, client_id=APP, redirect_uri=APP_REDIRECT, **extra):
        data = {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": self.verifier,
            "resource": MCP,
            **extra,
        }
        return self.client.post("/oauth/token", data={k: v for k, v in data.items() if v is not None})

    def token(self, **kwargs):
        response = self.exchange(self.first_time(**kwargs))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def mcp(self, secret):
        if not getattr(self, "live", False):
            # /mcp needs the app's lifespan, which runs the SDK's session manager.
            self.enterContext(self.client)
            self.live = True
        return self.client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
            },
            headers={
                "Authorization": f"Bearer {secret}",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": PROTOCOL,
            },
        )

    def sql(self, query, *args):
        connection = sqlite3.connect(self.store.path)
        connection.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in connection.execute(query, args)]
        finally:
            connection.close()

    def drop_session(self):
        self.client.cookies.delete("__Host-am_session")


class DiscoveryTest(McpCase):
    def test_a_401_on_mcp_names_the_resource_metadata(self):
        response = self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response.headers["www-authenticate"],
            f'Bearer resource_metadata="{PUBLIC}/.well-known/oauth-protected-resource/mcp", scope="read"',
        )
        response = self.mcp("am_not_a_token")
        self.assertEqual(
            response.headers["www-authenticate"],
            f'Bearer error="invalid_token", resource_metadata="{PUBLIC}/.well-known/oauth-protected-resource/mcp", scope="read"',
        )
        # /v1 keeps its plain challenge.
        self.assertEqual(self.client.get("/v1/whoami").headers["www-authenticate"], "Bearer")

    def test_the_metadata_documents(self):
        resource = self.client.get("/.well-known/oauth-protected-resource/mcp").json()
        self.assertEqual(resource["resource"], MCP)
        self.assertEqual(resource["authorization_servers"], [PUBLIC])
        self.assertEqual(resource["scopes_supported"], ["read"])
        server = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertIs(server["client_id_metadata_document_supported"], True)
        self.assertIs(server["authorization_response_iss_parameter_supported"], True)
        self.assertEqual(server["code_challenge_methods_supported"], ["S256"])

    def test_cors_on_the_any_origin_paths(self):
        web = {"Origin": "https://web.example"}
        preflight = self.client.options(
            "/oauth/token", headers={**web, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}
        )
        self.assertEqual(preflight.status_code, 204)
        self.assertEqual(preflight.headers["access-control-allow-origin"], "*")
        self.assertIn("POST", preflight.headers["access-control-allow-methods"])
        metadata = self.client.get("/.well-known/oauth-protected-resource/mcp", headers=web)
        self.assertEqual(metadata.headers["access-control-allow-origin"], "*")
        token = self.client.post("/oauth/token", data={"grant_type": "authorization_code"}, headers=web)
        self.assertEqual(token.status_code, 401)
        self.assertEqual(token.headers["access-control-allow-origin"], "*")
        # /mcp and the browser pages keep refusing an Origin that isn't listed.
        self.assertEqual(self.client.post("/mcp", json={}, headers=web).status_code, 403)
        self.assertNotIn("access-control-allow-origin", self.client.get("/oauth/authorize", headers=web).headers)


class ConsentTest(McpCase):
    def test_a_client_that_sends_no_state_or_scope(self):
        # The Cursor CLI: PKCE alone binds its code, and it gets read.
        page = self.authorize(state=None, scope=None)
        location = self.where(self.at_provider(self.where(self.answer(page))))
        self.assertTrue(location.startswith(APP_REDIRECT + "?"), location)
        answer = query_of(location)
        self.assertNotIn("state", answer)
        self.assertEqual(answer["iss"], PUBLIC)
        token = self.exchange(answer["code"])
        self.assertEqual(token.status_code, 200, token.text)
        self.assertEqual(token.json()["scope"], "read")
        self.assertEqual(self.mcp(token.json()["access_token"]).status_code, 200)

    def test_the_flow_end_to_end(self):
        page = self.authorize()
        self.assertEqual(page.status_code, 200, page.text)
        for words in ("Example App", "app.example", APP, APP_REDIRECT, "the person who signs in next", "on this computer"):
            self.assertIn(html.escape(words), page.text)
        # The provider's sign-in doesn't start before consent.
        self.assertEqual(self.fake.authorize_requests, [])
        to_provider = self.answer(page)
        back = self.at_provider(self.where(to_provider))
        self.assertIn("__Host-am_consent=", back.headers.get("set-cookie", ""))
        response = self.exchange(self.code(back))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body["token_type"], body["scope"]), ("Bearer", "read"))
        self.assertTrue(3500 < body["expires_in"] <= 3600, body)
        self.assertNotIn("person", body)
        row = self.sql("SELECT * FROM token WHERE source = 'oauth'")[0]
        self.assertEqual((row["person"], row["resource"], json.loads(row["scopes"])), ("alice", "/mcp", ["read"]))
        self.assertEqual(row["label"], "MCP: Example App")
        grant = self.sql("SELECT * FROM oauth_grant")[0]
        self.assertEqual((grant["person"], grant["client_id"], grant["redirect_key"]), ("alice", APP, "http://127.0.0.1/callback"))
        self.assertEqual(self.sql("SELECT grant_id FROM grant_token WHERE token_id = ?", row["id"]), [{"grant_id": grant["id"]}])
        self.assertEqual(self.mcp(body["access_token"]).status_code, 200)
        # A token for /mcp is refused on /v1.
        refused = self.client.get("/v1/whoami", headers={"Authorization": f"Bearer {body['access_token']}"})
        self.assertEqual((refused.status_code, refused.json()["code"]), (401, "resource"))
        audit = [entry["action"] for entry in self.sql("SELECT action FROM audit")]
        self.assertIn("mcp_client_approved", audit)

    def test_the_second_time_in_the_same_browser_has_no_page(self):
        self.token()
        again = self.authorize(state="second")
        self.assertEqual(again.status_code, 302, again.text)
        answer = query_of(again.headers["location"])
        self.assertEqual((answer["state"], answer["iss"]), ("second", PUBLIC))
        self.assertEqual(self.exchange(answer["code"]).status_code, 200)

    def test_without_a_session_the_consent_cookie_goes_straight_to_the_provider(self):
        self.token()
        self.drop_session()
        again = self.authorize()
        self.assertEqual(again.status_code, 302)
        code = self.code(self.at_provider(again.headers["location"]))
        self.assertEqual(self.exchange(code).status_code, 200)

    def test_another_person_signing_in_gets_the_page(self):
        self.token()
        self.drop_session()
        again = self.authorize()
        after = self.at_provider(again.headers["location"], email="miguel@acme.test", sub="sub-miguel")
        self.assertEqual(after.status_code, 200, after.text)
        self.assertIn("as miguel", after.text)
        self.assertNotIn("Use another account", after.text)
        code = self.code(self.answer(after))
        self.assertEqual(self.exchange(code).status_code, 200)
        people = sorted(row["person"] for row in self.sql("SELECT person FROM oauth_grant"))
        self.assertEqual(people, ["alice", "miguel"])

    def test_cancel_on_the_page_after_the_sign_in(self):
        self.token()
        self.drop_session()
        after = self.at_provider(self.authorize().headers["location"], email="miguel@acme.test", sub="sub-miguel")
        refused = query_of(self.where(self.answer(after, action="cancel")))
        self.assertEqual(refused["error"], "access_denied")
        self.assertEqual(self.answer(after).status_code, 403)

    def test_a_new_redirect_uri_asks_again(self):
        self.token()
        page = self.authorize(redirect_uri=WEB_REDIRECT)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Allow", page.text)
        self.assertNotIn("on this computer", page.text)

    def test_a_loopback_redirect_on_another_port_keeps_its_grant(self):
        self.token()
        moved = "http://127.0.0.1:4555/callback"
        again = self.authorize(redirect_uri=moved)
        self.assertEqual(again.status_code, 302, again.text)
        self.assertEqual(self.exchange(query_of(again.headers["location"])["code"], redirect_uri=moved).status_code, 200)

    def test_a_withdrawn_grant_asks_again_and_ends_its_tokens(self):
        secret = self.token()["access_token"]
        grant_id = self.sql("SELECT id FROM oauth_grant")[0]["id"]
        self.assertEqual(grants.withdraw(self.store, grant_id, "alice"), 1)
        self.assertEqual(self.mcp(secret).status_code, 401)
        self.assertEqual(self.authorize().status_code, 200)

    def test_removing_a_member_withdraws_their_grants(self):
        self.token()
        members.remove(self.store, "alice", "miguel")
        self.assertEqual(self.sql("SELECT person FROM oauth_grant WHERE withdrawn_at IS NULL"), [])
        self.assertEqual(self.sql("SELECT * FROM consent_cookie"), [])
        members.invite(self.store, "alice@acme.test", "alice", "member", "Platform")
        self.drop_session()
        page = self.authorize()
        self.assertEqual(page.status_code, 200)
        self.assertIn("Allow", page.text)

    def test_a_changed_document_asks_again(self):
        self.token()
        self.host.serve(APP, document(client_name="Example App 2"))
        self.documents.forget(APP)
        page = self.authorize()
        self.assertEqual(page.status_code, 200)
        self.assertIn("Example App 2", page.text)

    def test_a_new_client_after_a_silent_sign_in_still_gets_the_page(self):
        self.token()
        page = self.authorize(client_id=OTHER_APP)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Other App", page.text)
        self.assertIn("as alice", page.text)
        self.assertIn("Use another account", page.text)
        # Allow with the session fresh: the code at once, no provider.
        before = len(self.fake.authorize_requests)
        code = self.code(self.answer(page))
        self.assertEqual(len(self.fake.authorize_requests), before)
        self.assertEqual(self.exchange(code, client_id=OTHER_APP).status_code, 200)

    def test_use_another_account_asks_the_one_who_signs_in(self):
        self.token()
        page = self.authorize(client_id=OTHER_APP)
        after = self.at_provider(self.where(self.answer(page, action="another")), email="miguel@acme.test", sub="sub-miguel")
        self.assertIn("as miguel", after.text)
        self.assertEqual(self.exchange(self.code(self.answer(after)), client_id=OTHER_APP).status_code, 200)

    def test_a_consent_from_another_origin_is_refused(self):
        page = self.authorize()
        self.assertEqual(self.answer(page, origin="https://evil.example").status_code, 403)
        self.assertEqual(self.answer(page, origin=None).status_code, 403)

    def test_a_cancelled_consent_goes_back_with_access_denied(self):
        answer = query_of(self.where(self.answer(self.authorize(), action="cancel")))
        self.assertEqual((answer["error"], answer["iss"]), ("access_denied", PUBLIC))
        self.assertEqual(self.sql("SELECT * FROM oauth_grant"), [])


class RequestRulesTest(McpCase):
    def test_a_redirect_uri_the_document_doesnt_list(self):
        page = self.authorize(redirect_uri="https://evil.example/callback")
        self.assertEqual(page.status_code, 400)
        self.assertIn("one the app registered", page.text)
        code = self.first_time()
        refused = self.exchange(code, redirect_uri="http://127.0.0.1:3001/callback")
        self.assertEqual(refused.json()["error"], "invalid_grant")

    def test_a_resource_other_than_mcp(self):
        answer = query_of(self.where(self.authorize(resource=PUBLIC)))
        self.assertEqual(answer["error"], "invalid_target")
        code = self.first_time()
        self.assertEqual(self.exchange(code, resource=PUBLIC).json()["error"], "invalid_target")

    def test_write_asked_for_gets_read(self):
        page = self.authorize(scope="read write")
        code = self.code(self.at_provider(self.where(self.answer(page))))
        body = self.exchange(code).json()
        self.assertEqual(body["scope"], "read")

    def test_an_unusable_document_is_a_page(self):
        self.host.serve(APP, document(client_id="https://elsewhere.example/x.json"))
        page = self.authorize()
        self.assertEqual(page.status_code, 400)
        self.assertIn("can&#x27;t be used", page.text)

    def test_a_backslash_redirect_uri_is_a_page(self):
        for uri in ("http://evil.example\\@127.0.0.1:3000/callback", "http://evil.example\\@127.0.0.1/callback"):
            with self.subTest(uri=uri):
                page = self.authorize(redirect_uri=uri)
                self.assertEqual(page.status_code, 400)
                self.assertIn("app registered", page.text)
        self.assertFalse(oauth.is_loopback_redirect("http://evil.example\\@127.0.0.1/callback"))
        self.assertTrue(oauth.is_loopback_redirect("http://127.0.0.1:5123/callback"))

    def test_a_withdrawal_while_the_token_is_made_revokes_it(self):
        code = self.first_time()
        found = grants.find

        def then_withdrawn(*args):
            grant = found(*args)
            if grant is not None:
                grants.withdraw(self.store, grant["id"], "alice")
            return grant

        self.addCleanup(setattr, grants, "find", found)
        grants.find = then_withdrawn
        answer = self.exchange(code)
        self.assertEqual(answer.json()["error"], "invalid_grant")
        self.assertIn("withdrawn", answer.json()["error_description"])
        tokens = self.sql("SELECT revoked_at FROM token WHERE source = 'oauth'")
        self.assertEqual(len(tokens), 1)
        self.assertIsNotNone(tokens[0]["revoked_at"])

    def test_a_redirect_uri_on_this_server_is_refused(self):
        self.host.serve(APP, document(redirect_uris=[PUBLIC + "/oauth/code"]))
        self.documents.forget(APP)
        page = self.authorize(redirect_uri=PUBLIC + "/oauth/code")
        self.assertEqual(page.status_code, 400)
        self.assertIn("on this server", page.text)

    def test_a_code_for_one_app_doesnt_work_for_another(self):
        code = self.first_time()
        self.assertEqual(self.exchange(code, client_id=OTHER_APP).json()["error"], "invalid_grant")

    def test_a_secret_is_refused_and_revoke_works(self):
        code = self.first_time()
        self.assertEqual(self.exchange(code, client_secret="x").json()["error"], "invalid_client")
        again = self.authorize()
        secret = self.exchange(query_of(again.headers["location"])["code"]).json()["access_token"]
        self.assertEqual(self.client.post("/oauth/revoke", data={"client_id": APP, "token": secret}).status_code, 200)
        self.assertEqual(self.mcp(secret).status_code, 401)

    def test_a_reader_gets_read(self):
        members.invite(self.store, "rita@acme.test", "rita", "reader", "Platform")
        body = self.token(email="rita@acme.test", sub="sub-rita")
        self.assertEqual(body["scope"], "read")


class SdkClientTest(McpCase):
    """The MCP SDK's own OAuth client, from a 401 through discovery and the metadata document to /mcp."""

    def test_the_sdk_signs_in_with_a_client_id_metadata_document(self):
        import httpx2
        from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider, TokenStorage
        from mcp.shared.auth import OAuthClientMetadata

        class Memory(TokenStorage):
            def __init__(self):
                self.tokens = self.client_info = None

            async def get_tokens(self):
                return self.tokens

            async def set_tokens(self, tokens):
                self.tokens = tokens

            async def get_client_info(self):
                return self.client_info

            async def set_client_info(self, client_info):
                self.client_info = client_info

        opened = {}
        test = self

        async def redirect_handler(url):
            opened["url"] = url

        async def callback_handler():
            # The person's browser: the consent page, Allow, the provider, and back to the app.
            parts = urlsplit(opened["url"])
            test.assertEqual(f"{parts.scheme}://{parts.netloc}{parts.path}", PUBLIC + "/oauth/authorize")
            asked = query_of(opened["url"])
            test.assertEqual((asked["client_id"], asked["resource"], asked["scope"]), (APP, MCP, "read"))
            page = await asyncio.to_thread(test.client.get, parts.path + "?" + parts.query)
            forward = await asyncio.to_thread(test.answer, page)
            back = await asyncio.to_thread(test.at_provider, test.where(forward))
            answer = query_of(test.where(back))
            return AuthorizationCodeResult(code=answer["code"], state=answer["state"], iss=answer.get("iss"))

        storage = Memory()
        auth = OAuthClientProvider(
            server_url=MCP,
            client_metadata=OAuthClientMetadata(
                redirect_uris=[APP_REDIRECT],
                client_name="Example App",
                token_endpoint_auth_method="none",
                grant_types=["authorization_code"],
                response_types=["code"],
            ),
            storage=storage,
            redirect_handler=redirect_handler,
            callback_handler=callback_handler,
            client_metadata_url=APP,
        )
        inner = self.app.app

        async def run():
            async with inner.router.lifespan_context(inner):
                transport = httpx2.ASGITransport(app=self.app)
                async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC, auth=auth) as http:
                    return await http.post(
                        "/mcp",
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": PROTOCOL,
                                "capabilities": {},
                                "clientInfo": {"name": "sdk-test", "version": "1"},
                            },
                        },
                        headers={"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": PROTOCOL},
                    )

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["result"]["serverInfo"]["name"], "agent-memory")
        self.assertEqual(storage.client_info.client_id, APP)
        self.assertEqual(storage.tokens.scope, "read")
        token = self.sql("SELECT * FROM token WHERE source = 'oauth'")
        self.assertEqual([(row["person"], row["resource"]) for row in token], [("alice", "/mcp")])


if __name__ == "__main__":
    unittest.main()

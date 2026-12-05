#!/usr/bin/env python3
"""Tests for stdlib HTTP keep-alive connection pooling (http_pool, server_client, qdrant)."""

import http.client
import json
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import http_pool
import server_client
from agent_memory_server.qdrant import Qdrant, QdrantError, QdrantUnavailable


class _KeepAliveServer:
    def __init__(self, handler_cls):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


class HttpPoolTest(unittest.TestCase):
    def setUp(self):
        self.ports = []
        self.post_count = 0
        self.drop_next = False
        self.drop_mid_body = False
        self.slow_entered = threading.Event()
        self.slow_release = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_HEAD(self):
                outer.ports.append(self.client_address[1])
                self.send_response(200)
                self.send_header("Content-Length", "10")
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length)
                outer.post_count += 1
                if outer.drop_next:
                    outer.drop_next = False
                    self.close_connection = True
                    return
                outer.ports.append(self.client_address[1])
                body = json.dumps({"echo": json.loads(raw), "port": self.client_address[1]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if outer.drop_next:
                    outer.drop_next = False
                    self.close_connection = True
                    return
                outer.ports.append(self.client_address[1])
                if self.path == "/slow":
                    outer.slow_entered.set()
                    outer.slow_release.wait(5)
                if self.path == "/mid-body-drop":
                    self.close_connection = True
                    self.send_response(200)
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.wfile.write(b"partial")
                    self.wfile.flush()
                    return
                if self.path == "/204":
                    self.send_response(204)
                    self.end_headers()
                    return
                if self.path == "/http10":
                    self.protocol_version = "HTTP/1.0"
                    self.close_connection = True
                    body = b'{"v":10}'
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/redirect" or self.path == "/collections":
                    self.send_response(302)
                    self.send_header("Location", "http://evil.example/steal")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/close":
                    body = json.dumps({"ok": True}).encode()
                    self.close_connection = True
                    self.send_response(200)
                    self.send_header("Connection", "close")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/readyz":
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                    return
                body = json.dumps({"port": self.client_address[1], "path": self.path}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = _KeepAliveServer(Handler)
        self.addCleanup(self.server.close)
        self.pool = http_pool.ConnectionPool(max_per_host=4)
        self.addCleanup(self.pool.close)

    def test_reuses_same_tcp_connection_across_get_post_head_and_204(self):
        for _ in range(2):
            status, _, _, raw = self.pool.request("GET", self.server.url + "/v1/health")
            self.assertEqual(status, 200)
            self.assertIn("port", json.loads(raw))
        status, _, _, raw = self.pool.request("POST", self.server.url + "/echo", body=b'{"x":1}')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["echo"], {"x": 1})
        status, _, _, raw = self.pool.request("HEAD", self.server.url + "/v1/health")
        self.assertEqual((status, raw), (200, b""))
        status, _, _, raw = self.pool.request("GET", self.server.url + "/204")
        self.assertEqual((status, raw), (204, b""))
        self.assertEqual(len(self.ports), 5)
        self.assertEqual(len(set(self.ports)), 1)

    def test_retries_idempotent_get_on_stale_drop_but_not_non_idempotent_post(self):
        status, _, _, _ = self.pool.request("GET", self.server.url + "/v1/health")
        self.assertEqual(status, 200)
        first_port = self.ports[-1]
        self.drop_next = True
        status, _, _, raw = self.pool.request("GET", self.server.url + "/v1/health")
        self.assertEqual(status, 200)
        self.assertNotEqual(json.loads(raw)["port"], first_port)

        # POST dropped after send on a reused socket must NOT be silently retried.
        self.post_count = 0
        self.drop_next = True
        with self.assertRaises(http_pool.STALE_CONNECTION_ERRORS):
            self.pool.request("POST", self.server.url + "/echo", body=b'{"k":1}')
        self.assertEqual(self.post_count, 1)

    def test_mid_body_disconnect_is_never_retried(self):
        self.pool.request("GET", self.server.url + "/v1/health")
        before = len(self.ports)
        with self.assertRaises(http.client.IncompleteRead):
            self.pool.request("GET", self.server.url + "/mid-body-drop")
        self.assertEqual(len(self.ports) - before, 1)

    def test_connection_close_and_http10_are_not_returned_to_pool(self):
        status, _, _, _ = self.pool.request("GET", self.server.url + "/close")
        self.assertEqual(status, 200)
        first_port = self.ports[-1]
        status, _, _, _ = self.pool.request("GET", self.server.url + "/http10")
        self.assertEqual(status, 200)
        second_port = self.ports[-1]
        self.assertNotEqual(second_port, first_port)
        status, _, _, _ = self.pool.request("GET", self.server.url + "/v1/health")
        self.assertEqual(status, 200)
        self.assertNotEqual(self.ports[-1], second_port)

    def test_idle_timeout_discards_stale_connections(self):
        short_pool = http_pool.ConnectionPool(max_per_host=2, idle_timeout=0.05)
        self.addCleanup(short_pool.close)
        short_pool.request("GET", self.server.url + "/v1/health")
        first_port = self.ports[-1]
        time.sleep(0.08)
        short_pool.request("GET", self.server.url + "/v1/health")
        self.assertNotEqual(self.ports[-1], first_port)

    def test_close_during_in_flight_request_does_not_repopulate_pool(self):
        results = []

        def worker():
            status, _, _, _ = self.pool.request("GET", self.server.url + "/slow")
            results.append(status)

        thread = threading.Thread(target=worker)
        thread.start()
        self.assertTrue(self.slow_entered.wait(5))
        self.pool.close()
        self.slow_release.set()
        thread.join(timeout=5)
        self.assertEqual(results, [200])
        self.assertEqual(self.pool._pools, {})

    def test_ssl_context_is_cached_once_per_pool(self):
        first = self.pool._get_ssl_context()
        second = self.pool._get_ssl_context()
        self.assertIs(first, second)

    def test_proxy_detection_routes_client_to_urllib_opener(self):
        with mock.patch("urllib.request.getproxies", return_value={"http": "http://proxy.internal:3128"}), \
             mock.patch("urllib.request.proxy_bypass", return_value=False):
            self.assertTrue(http_pool.uses_proxy("http://team.example:8765/v1/health"))
            fake_response = mock.MagicMock()
            fake_response.__enter__.return_value = fake_response
            fake_response.read.return_value = b'{"status": "ok"}'
            with mock.patch.object(server_client._OPENER, "open", return_value=fake_response) as opened:
                client = server_client.Client("http://team.example:8765")
                self.assertEqual(client.health(), {"status": "ok"})
                self.assertEqual(opened.call_count, 1)

    def test_never_follows_redirects_and_client_and_qdrant_refuse_them(self):
        status, _, headers, _ = self.pool.request("GET", self.server.url + "/redirect")
        self.assertEqual(status, 302)
        self.assertEqual(headers.get("Location"), "http://evil.example/steal")

        client = server_client.Client(self.server.url, token="am_secret")
        self.addCleanup(server_client.close_pool)
        with self.assertRaises(server_client.ServerError) as ctx:
            client.request("GET", "/redirect")
        self.assertEqual(ctx.exception.status, 302)
        self.assertIn("http://evil.example/steal", str(ctx.exception))

        qdrant = Qdrant(self.server.url)
        self.addCleanup(qdrant.close)
        with self.assertRaisesRegex(QdrantError, "302"):
            qdrant.collection_names()

    def test_client_and_qdrant_reuse_connections_by_default(self):
        client = server_client.Client(self.server.url)
        self.addCleanup(server_client.close_pool)
        first = client.health()
        second = client.health()
        self.assertEqual(first["port"], second["port"])

        qdrant = Qdrant(self.server.url)
        self.addCleanup(qdrant.close)
        before = len(self.ports)
        self.assertTrue(qdrant.ready())
        self.assertTrue(qdrant.ready())
        qdrant_ports = self.ports[before:]
        self.assertEqual(len(qdrant_ports), 2)
        self.assertEqual(qdrant_ports[0], qdrant_ports[1])

    def test_qdrant_pool_maps_connection_errors_to_unavailable(self):
        dead_port = self.server.httpd.server_port
        self.server.close()
        qdrant = Qdrant(f"http://127.0.0.1:{dead_port}", timeout=1.0)
        self.addCleanup(qdrant.close)
        self.assertFalse(qdrant.ready())
        with self.assertRaises(QdrantUnavailable):
            qdrant.collection_names()

    def test_concurrent_requests_share_pool_safely(self):
        errors = []

        def worker(index):
            try:
                for step in range(4):
                    status, _, _, raw = self.pool.request("GET", f"{self.server.url}/w/{index}/{step}")
                    if status != 200 or json.loads(raw)["path"] != f"/w/{index}/{step}":
                        errors.append(f"bad response for {index}/{step}")
            except Exception as exc:
                errors.append(str(exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()

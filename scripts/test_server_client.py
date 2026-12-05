#!/usr/bin/env python3
"""The CLI's server client: config files, HTTP calls, connect, migrate, and list.

Standard library only. A stub server on 127.0.0.1 plays the agent-memory
server, so the client's real urllib requests are what the tests check. One
test at the end runs migrate against the real app, and needs the server extra.
"""

import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import agent_memory
import editors
import memory_migrate
import outbox
import server_client
import store_core
from stub_server import StubServer

HAVE_STARLETTE = all(importlib.util.find_spec(name) for name in ("starlette", "httpx"))

REPO = "github.com/example/proj"
OTHER = "github.com/example/other"


def sha(number):
    return hashlib.sha1(str(number).encode()).hexdigest()


def fixture_rows(count=86, repo=REPO, people=("miguel", "ana")):
    """count rows in the shape save_approved stores, with their own updated_at and occurred_at."""
    rows = []
    for index in range(count):
        kind = ("change", "learning", "decision")[index % 3]
        document = {
            "id": f"{people[index % len(people)]}-{kind}-s{index}",
            "kind": kind,
            "domain": ("code", "architecture", "operations")[index % 3],
            "repo": repo,
            "tool": "git" if kind == "change" else "claude-code",
            "session_id": f"s{index}",
            "text": f"memory number {index}",
            "org": "Org",
            "team": "Team",
            "person": people[index % len(people)],
            "occurred_at": f"2026-11-{1 + index % 28:02d}T10:{index % 60:02d}:00+00:00",
        }
        if kind == "change":
            document["commit"] = sha(index)
            document["commits"] = [sha(index + 1000), sha(index)]
            document["pull_request"] = index
        if index == 4:
            document["superseded_by"] = "ana-learning-s7"
        rows.append((document, f"2026-11-{1 + index % 28:02d}T12:00:{index % 60:02d}+00:00"))
    return rows


def write_store(path, rows, rejections=()):
    connection = store_core.connect(Path(path))
    try:
        for document, updated_at in rows:
            row = store_core.normalize_document(document, updated_at)
            store_core._upsert_shared(connection, row, row["commits"])
        for repo, commit in rejections:
            connection.execute(
                "INSERT INTO rejected_commit (repo, sha, rejected_at) VALUES (?, ?, ?)",
                (repo, commit, "2026-11-18T12:59:52+00:00"),
            )
    finally:
        connection.close()


class HomeCase(unittest.TestCase):
    """A temporary HOME and AGENT_MEMORY_DIR, so nothing touches the real ~/.config or data/."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.state = Path(self.tmp.name) / "state"
        self.home.mkdir()
        self.state.mkdir()
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home), "AGENT_MEMORY_DIR": str(self.state)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = self.home / ".config" / "agent-memory"

    def write_config(self, name, text):
        self.config.mkdir(parents=True, exist_ok=True)
        (self.config / name).write_text(text, encoding="utf-8")

    def stub(self, **kwargs):
        server = StubServer(**kwargs)
        self.addCleanup(server.close)
        return server


def mode_bits(path):
    return stat.S_IMODE(path.stat().st_mode)


class ConfigTest(HomeCase):
    def test_no_server_file_means_no_server(self):
        self.assertIsNone(server_client.read_config())
        self.assertIsNone(server_client.target(REPO))

    def test_server_file_with_comments_quotes_and_mode(self):
        self.write_config("server", "# mine\nurl = 'http://127.0.0.1:8765/'\ntoken = am_abc  # read and write\nmode = Per_Repo\n")
        self.assertEqual(
            server_client.read_config(), {"url": "http://127.0.0.1:8765", "token": "am_abc", "mode": "per-repo"}
        )

    def test_a_bad_mode_or_url_names_the_file(self):
        self.write_config("server", "url = http://127.0.0.1:8765\nmode = everywhere\n")
        with self.assertRaisesRegex(server_client.ConfigError, "server has mode 'everywhere'"):
            server_client.read_config()
        self.write_config("server", "url = 127.0.0.1:8765\n")
        with self.assertRaisesRegex(server_client.ConfigError, "http:// or https://"):
            server_client.read_config()

    def test_shared_mode_sends_every_repo_to_one_server(self):
        self.write_config("server", "url = http://a.test\ntoken = am_a\n")
        self.write_config("servers", f"{REPO} = http://b.test\n")
        self.assertEqual(server_client.target(REPO), ("http://a.test", "am_a"))

    def test_per_repo_mapping(self):
        self.write_config("server", "url = http://a.test\ntoken = am_a\nmode = per-repo\n")
        self.write_config("servers", f"{REPO} = http://b.test/\n{OTHER} = http://a.test\n")
        self.write_config("tokens", "http://b.test = am_b\n")
        self.assertEqual(server_client.target(REPO), ("http://b.test", "am_b"))
        self.assertEqual(server_client.target(OTHER), ("http://a.test", "am_a"), "the default url keeps its token")
        self.assertEqual(server_client.target("github.com/x/unmapped"), ("http://a.test", "am_a"))
        self.write_config("tokens", "")
        self.assertEqual(server_client.target(REPO), ("http://b.test", None), "another server never gets the default token")

    def test_legacy_mode_comes_from_the_database_file(self):
        self.assertEqual(server_client.legacy_mode(), "shared")
        self.write_config("database", "mode = per-repo\nqdrant_url = http://127.0.0.1:6333\n")
        self.assertEqual(server_client.legacy_mode(), "per-repo")

    def test_written_files_holding_tokens_are_0600(self):
        self.write_config("server", "url = http://old.test\n")
        os.chmod(self.config / "server", 0o644)
        path = server_client.write_config("http://a.test/", "am_a", "per-repo")
        self.assertEqual(mode_bits(path), 0o600)
        self.assertEqual(server_client.read_config(), {"url": "http://a.test", "token": "am_a", "mode": "per-repo"})
        self.write_config("servers", f"{OTHER} = http://c.test\n")
        servers, tokens = server_client.map_repo(REPO, "http://b.test", "am_b")
        self.assertEqual(mode_bits(tokens), 0o600)
        self.assertEqual(server_client.read_servers(), {OTHER: "http://c.test", REPO: "http://b.test"})
        server_client.map_repo(REPO, "http://d.test")
        self.assertEqual(server_client.read_servers()[REPO], "http://d.test", "a remote is mapped once")
        self.assertEqual(server_client.read_tokens(), {"http://b.test": "am_b"})


ROUTES = """
# Written by agent-memory.
[servers.acme]
url = "https://memory.acme.internal/"

[servers.studio]
url = "https://memory.studio.example"

[servers.globex]
url = "http://127.0.0.1:8766"

[servers.personal]
url = "http://127.0.0.1:8765"

[[routes]]
repo = "github.com/acme/*"
home = "acme"
read = ["studio", "acme", "studio"]

[[routes]]
repo = "github.com/acme/legacy-api"
home = "globex"

[[routes]]
repo = "github.com/acme/web-*"
home = "studio"

[[routes]]
repo = "*"
home = "personal"
"""


class RoutingTest(HomeCase):
    """servers.toml: named servers and repo routes, and the old files read as routes."""

    def routing(self):
        return server_client.read_routing()

    def home_of(self, remote):
        return server_client.route_for(remote, self.routing()).home

    def test_servers_and_routes_are_read(self):
        self.write_config("servers.toml", ROUTES)
        routing = self.routing()
        self.assertEqual(routing.servers["acme"], "https://memory.acme.internal", "urls are cleaned")
        self.assertEqual([route.repo for route in routing.routes], ["github.com/acme/*", "github.com/acme/legacy-api", "github.com/acme/web-*", "*"])
        self.assertEqual(routing.source, str(self.config / "servers.toml"))

    def test_an_exact_route_wins_then_the_longest_glob_then_star(self):
        self.write_config("servers.toml", ROUTES)
        self.assertEqual(self.home_of("github.com/acme/legacy-api"), "globex")
        self.assertEqual(self.home_of("github.com/acme/web-shop"), "studio", "github.com/acme/web-* is longer than github.com/acme/*")
        self.assertEqual(self.home_of("github.com/acme/api"), "acme")
        self.assertEqual(self.home_of("github.com/acme/group/sub"), "acme", "* crosses /")
        self.assertEqual(self.home_of("gitlab.com/someone/else"), "personal")
        self.assertEqual(self.home_of(""), "personal", "no remote id takes the * route")

    def test_matching_ignores_case(self):
        self.write_config("servers.toml", ROUTES)
        self.assertEqual(self.home_of("github.com/Acme/Legacy-API"), "globex")
        self.assertEqual(self.home_of("GitHub.com/ACME/api"), "acme")

    def test_the_read_set_is_home_first_without_repeats(self):
        self.write_config("servers.toml", ROUTES)
        route = server_client.route_for("github.com/acme/api", self.routing())
        self.assertEqual(route.reads(), ["acme", "studio"])
        self.assertEqual(server_client.route_for("x/y/z", self.routing()).reads(), ["personal"])

    def test_without_a_star_route_an_unmapped_repo_is_refused(self):
        self.write_config("servers.toml", ROUTES.replace('repo = "*"\nhome = "personal"', 'repo = "github.com/other/*"\nhome = "personal"'))
        with self.assertRaisesRegex(server_client.ConfigError, "no route sends gitlab.com/x/y to a server.*route set gitlab.com/x/y"):
            self.home_of("gitlab.com/x/y")
        with self.assertRaisesRegex(server_client.ConfigError, "no remote id, and there is no \\* route"):
            self.home_of("")

    def test_target_uses_the_home_server_and_its_token(self):
        self.write_config("servers.toml", ROUTES)
        self.write_config("tokens", "https://memory.acme.internal = am_acme\n")
        self.assertEqual(server_client.target("github.com/acme/api"), ("https://memory.acme.internal", "am_acme"))
        self.assertEqual(server_client.target("github.com/acme/legacy-api"), ("http://127.0.0.1:8766", None))
        # The old server file is ignored once servers.toml exists.
        self.write_config("server", "url = http://old.test\ntoken = am_old\n")
        self.assertEqual(server_client.target("gitlab.com/x/y"), ("http://127.0.0.1:8765", None))

    def test_server_for_reads_servers_toml_without_an_old_server_file(self):
        self.write_config("servers.toml", ROUTES)
        self.assertEqual(agent_memory.server_for("github.com/acme/legacy-api"), ("http://127.0.0.1:8766", None))
        self.write_config("servers.toml", "[servers.a]\nurl = 'http://a.test'\n")
        with self.assertRaisesRegex(server_client.ConfigError, "no route sends"):
            agent_memory.server_for(REPO)

    def test_no_config_at_all_is_no_server(self):
        self.assertIsNone(self.routing())
        with self.assertRaisesRegex(server_client.ConfigError, "no agent-memory server is configured"):
            agent_memory.server_for(REPO)

    def test_a_broken_file_is_refused_with_its_path_and_route(self):
        cases = [
            ("[servers\n", "not valid TOML"),
            ("[servers.Acme]\nurl = 'http://a.test'\n", "server 'Acme'"),
            ("[servers.a]\n", "server a needs a url"),
            ("[servers.a]\nurl = 'ftp://a.test'\n", "http:// or https://"),
            ("[servers.a]\nurl = 'http://a.test'\n[[routes]]\nrepo = 'x/*'\nhome = 'b'\n", "route x/\\* names server 'b'"),
            ("[servers.a]\nurl = 'http://a.test'\n[[routes]]\nrepo = 'x/?'\nhome = 'a'\n", "may use \\* as a wildcard"),
            ("[servers.a]\nurl = 'http://a.test'\n[[routes]]\nhome = 'a'\n", "a route needs a repo"),
            ("[servers.a]\nurl = 'http://a.test'\n[[routes]]\nrepo = 'x'\nhome = 'a'\n[[routes]]\nrepo = 'X'\nhome = 'a'\n", "route X is there twice"),
            ("[servers.a]\nurl = 'http://a.test'\n[[routes]]\nrepo = 'x'\nhome = 'a'\nread = 'a'\n", "read must be a list"),
            ("[servers.a]\nurl = 8765\n", "server a: url must be a string"),
            ("[servers.a]\nurl = ['http://a.test']\n", "server a: url must be a string"),
            ("[servers.a]\nurl = 'http://a.test'\n[[routes]]\nrepo = 'x'\nhome = ['a']\n", "route x needs a home"),
            ("[servers.a]\nurl = 'http://a.test'\n[[routes]]\nrepo = 'x'\n", "route x needs a home"),
        ]
        for text, said in cases:
            with self.subTest(said=said):
                self.write_config("servers.toml", text)
                with self.assertRaisesRegex(server_client.ConfigError, said) as caught:
                    self.routing()
                self.assertIn(str(self.config / "servers.toml"), str(caught.exception))

    def test_the_old_shared_layout_is_one_default_server(self):
        self.write_config("server", "url = http://127.0.0.1:8765\ntoken = am_t\nmode = shared\n")
        self.write_config("servers", f"{OTHER} = http://ignored.test\n")
        routing = self.routing()
        self.assertEqual((routing.servers, routing.source), ({"default": "http://127.0.0.1:8765"}, "old files"))
        self.assertEqual([(route.repo, route.home) for route in routing.routes], [("*", "default")])
        self.assertEqual(server_client.target(OTHER), ("http://127.0.0.1:8765", "am_t"))

    def test_the_old_per_repo_layout_names_each_server_after_its_host(self):
        long_host = "memory-store.platform-engineering.example-corporation.internal"
        self.write_config("server", "url = http://127.0.0.1:8765\nmode = per-repo\n")
        self.write_config(
            "servers",
            f"{REPO} = https://memory.acme.internal\n{OTHER} = http://127.0.0.1:8766\n"
            f"github.com/example/third = https://{long_host}\ngithub.com/example/fourth = http://127.0.0.1:8765\n",
        )
        self.write_config("tokens", "https://memory.acme.internal = am_acme\n")
        routing = self.routing()
        names = {url: name for name, url in routing.servers.items()}
        self.assertEqual(names["http://127.0.0.1:8765"], "default")
        self.assertEqual(names["https://memory.acme.internal"], "memory-acme-internal")
        self.assertEqual(names["http://127.0.0.1:8766"], "127-0-0-1")
        long_name = names[f"https://{long_host}"]
        self.assertTrue(server_client.SERVER_NAME.fullmatch(long_name), long_name)
        self.assertLessEqual(len(long_name), 32)
        # The same targets as before routes existed.
        self.assertEqual(server_client.target(REPO), ("https://memory.acme.internal", "am_acme"))
        self.assertEqual(server_client.target(OTHER), ("http://127.0.0.1:8766", None))
        self.assertEqual(server_client.target("github.com/example/fourth"), ("http://127.0.0.1:8765", None))
        self.assertEqual(server_client.target("gitlab.com/not/listed"), ("http://127.0.0.1:8765", None))
        # Matching now ignores case, where the servers file matched exactly.
        self.assertEqual(server_client.target(REPO.upper()), ("https://memory.acme.internal", "am_acme"))

    def test_two_old_urls_on_one_host_get_the_port_in_the_name(self):
        self.write_config("server", "url = http://127.0.0.1:8765\nmode = per-repo\n")
        self.write_config("servers", f"{REPO} = http://a.test:8001\n{OTHER} = http://a.test:8002\n")
        # Named in sorted URL order, as editors.entry_names names their MCP entries: 8001 gets the plain name.
        servers = self.routing().servers
        self.assertEqual(servers, {"default": "http://127.0.0.1:8765", "a-test": "http://a.test:8001", "a-test-8002": "http://a.test:8002"})
        names = editors.entry_names(["http://127.0.0.1:8765", *sorted(set(server_client.read_servers().values()))])
        self.assertEqual(names["http://a.test:8001"], "agent-memory-a-test")
        self.assertEqual(names["http://a.test:8002"], "agent-memory-a-test-8002")

    def test_the_old_files_token_comes_first_in_shared_mode_and_for_no_remote(self):
        # A tokens line left from an earlier per-repo setup isn't read in shared mode, as before routes.
        self.write_config("server", "url = https://memory.team.example\nmode = shared\n")
        self.write_config("tokens", "https://memory.team.example = am_old_from_per_repo\n")
        self.assertEqual(server_client.target(REPO), ("https://memory.team.example", None))
        self.assertEqual(agent_memory.server_for(REPO), ("https://memory.team.example", None))
        self.write_config("server", "url = https://memory.team.example\ntoken = am_server\nmode = per-repo\n")
        self.assertEqual(server_client.target(None), ("https://memory.team.example", "am_server"))
        # A mapped remote in per-repo mode reads tokens first, as before.
        self.write_config("servers", f"{REPO} = https://memory.team.example\n")
        self.assertEqual(server_client.target(REPO), ("https://memory.team.example", "am_old_from_per_repo"))

    def test_the_conversion_makes_only_routes_servers_toml_accepts(self):
        self.write_config("server", "url = http://127.0.0.1:8765\nmode = per-repo\n")
        self.write_config(
            "servers",
            "github.com/foo/bar = http://a.test\ngithub.com/Foo/Bar = http://b.test\ngithub.com/acme/* = http://c.test\n",
        )
        routing = self.routing()
        self.assertEqual([route.repo for route in routing.routes], ["*", "github.com/Foo/Bar"])
        # What it holds can be written as servers.toml and read back.
        lines = [f"[servers.{name}]\nurl = '{url}'" for name, url in routing.servers.items()]
        lines += [f"[[routes]]\nrepo = '{route.repo}'\nhome = '{route.home}'" for route in routing.routes]
        server_client.parse_routing("\n".join(lines))
        # A key with * never matched a remote id, and still doesn't.
        self.assertEqual(server_client.target("github.com/acme/web"), ("http://127.0.0.1:8765", None))


class ClientTest(HomeCase):
    def test_every_request_sends_json_and_no_origin(self):
        stub = self.stub(token="am_t")
        client = server_client.Client(stub.url, "am_t")
        client.whoami()
        client.commits_status(REPO, [sha(1)])
        for request in stub.requests:
            headers = {key.lower(): value for key, value in request["headers"].items()}
            self.assertEqual(headers["content-type"], "application/json")
            self.assertNotIn("origin", headers)
            self.assertEqual(headers["authorization"], "Bearer am_t")
            self.assertEqual(headers["user-agent"], "agent-memory-cli")
        self.assertEqual(stub.requests[1]["body"], {"repo": REPO, "shas": [sha(1)]})

    def test_search_and_repos(self):
        stub = self.stub(token="am_t")
        for session, repo, text in (("s1", REPO, "deploy with make"), ("s2", OTHER, "deploy by hand"), ("s3", REPO, "tests need docker")):
            document = {
                "kind": "learning", "domain": "code", "text": text, "repo": repo, "tool": "git", "session_id": session,
                "org": "Org", "team": "Team", "occurred_at": f"2026-11-2{session[1]}T10:00:00+00:00",
            }
            self.assertEqual(stub.post_memory(document)[0], 201)
        client = server_client.Client(stub.url, "am_t")
        found = client.search("deploy", repo=REPO, limit=5, kind=None)
        self.assertEqual([hit["text"] for hit in found["results"]], ["deploy with make"])
        self.assertEqual(stub.requests[-1]["body"], {"query": "deploy", "repo": REPO, "limit": 5}, "None filters are left out")
        # By repo: github.com/example/other sorts before github.com/example/proj.
        self.assertEqual(
            client.repos(),
            [
                {"repo": OTHER, "memories": 1, "last_occurred_at": "2026-11-22T10:00:00+00:00"},
                {"repo": REPO, "memories": 2, "last_occurred_at": "2026-11-23T10:00:00+00:00"},
            ],
        )
        with self.assertRaises(server_client.ServerError) as caught:
            client.search("  ")
        self.assertEqual(caught.exception.status, 400)

    def test_no_token_sends_no_authorization(self):
        stub = self.stub()
        server_client.Client(stub.url).whoami()
        self.assertNotIn("authorization", {key.lower() for key in stub.requests[0]["headers"]})

    def test_errors(self):
        stub = self.stub(token="am_t")
        with self.assertRaises(server_client.ServerError) as caught:
            server_client.Client(stub.url, "am_wrong").whoami()
        self.assertEqual(caught.exception.status, 401)
        self.assertIn("connect again", server_client.explain(caught.exception))
        self.assertIsNone(server_client.Client(stub.url, "am_t").get_memory("no/such id"))
        self.assertEqual(stub.requests[-1]["path"], "/v1/memories/no%2Fsuch%20id", "the id is quoted, slash included")
        stub.close()
        with self.assertRaisesRegex(server_client.ServerUnreachable, "did not answer"):
            server_client.Client(stub.url, "am_t", timeout=2).whoami()

    def test_a_redirect_is_never_followed(self):
        # urllib would send the token to the Location host, and turn the POST into a GET.
        elsewhere = self.stub()
        stub = self.stub(token="am_t")
        stub.redirect_to = elsewhere.url + "/steal"
        client = server_client.Client(stub.url, "am_t")
        for call in (client.whoami, lambda: client.import_rows([], [])):
            with self.assertRaises(server_client.ServerError) as caught:
                call()
            self.assertEqual(caught.exception.status, 302)
            self.assertIn("never follows a redirect", str(caught.exception))
            self.assertIn(elsewhere.url + "/steal", str(caught.exception))
        self.assertEqual(elsewhere.requests, [], "nothing reached the other host")
        self.assertEqual([request["method"] for request in stub.requests], ["GET", "POST"])

    def test_a_page_that_is_not_json_is_not_the_server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _HtmlHandler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.handle_request, daemon=True).start()
        with self.assertRaisesRegex(server_client.ServerUnreachable, "is that the agent-memory server"):
            server_client.Client(f"http://127.0.0.1:{server.server_port}").health()


class _HtmlHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<html>not this</html>")


def run_cli(function, stdin="", **values):
    out = io.StringIO()
    with mock.patch.object(sys, "stdin", io.StringIO(stdin)), contextlib.redirect_stdout(out):
        code = function(argparse.Namespace(**values))
    return code, out.getvalue()


def connect(url, stdin="", token_stdin=False, mode=None, repo=""):
    return run_cli(agent_memory.connect_cmd, stdin, url=url, token_stdin=token_stdin, mode=mode, repo=repo)


class ConnectTest(HomeCase):
    """connect --url and --repo, the shorthand over servers.toml."""

    def test_connect_with_a_token_writes_servers_toml_and_keeps_the_token_in_tokens(self):
        stub = self.stub(token="am_t")
        code, out = connect(stub.url + "/", stdin="am_t\n", token_stdin=True)
        self.assertEqual(code, 0)
        self.assertEqual(server_client.read_config(), {"url": stub.url, "token": "am_t", "mode": "shared"})
        self.assertEqual(mode_bits(self.config / "servers.toml"), 0o600)
        self.assertEqual(mode_bits(self.config / "tokens"), 0o600)
        self.assertNotIn("am_t", (self.config / "servers.toml").read_text())
        self.assertFalse((self.config / "server").exists(), "connect no longer writes the old server file")
        routing = server_client.read_routing()
        self.assertEqual(routing.servers, {"default": stub.url})
        self.assertEqual([(route.repo, route.home) for route in routing.routes], [("*", "default")])
        self.assertIn("as tester in Org/Team, scopes: read, write", out)

    def test_connect_with_auth_off(self):
        stub = self.stub()
        code, out = connect(stub.url)
        self.assertEqual(code, 0)
        self.assertFalse((self.config / "tokens").exists())
        self.assertIn("auth is off", out)

    def test_nothing_is_written_when_the_check_fails(self):
        stub = self.stub(token="am_t")
        with self.assertRaisesRegex(SystemExit, "connect again with --token-stdin"):
            connect(stub.url)
        with self.assertRaisesRegex(SystemExit, "unknown or revoked"):
            connect(stub.url, stdin="am_wrong\n", token_stdin=True)
        with self.assertRaisesRegex(SystemExit, "empty line"):
            connect(stub.url, stdin="\n", token_stdin=True)
        with self.assertRaisesRegex(SystemExit, "may use \\* as a wildcard"):
            connect(stub.url, repo="github.com/x/?")
        stub.close()
        with self.assertRaisesRegex(SystemExit, "did not answer"):
            connect(stub.url)
        self.assertFalse(self.config.exists() and any(self.config.iterdir()))

    def test_repo_adds_a_server_and_a_route_without_a_mode(self):
        default, team = self.stub(), self.stub(token="am_team")
        connect(default.url)
        code, out = connect(team.url, stdin="am_team\n", token_stdin=True, repo=REPO, mode="per-repo")
        self.assertEqual(code, 0)
        self.assertIn("--mode is ignored", out)
        self.assertEqual(server_client.target(REPO), (team.url, "am_team"))
        self.assertEqual(server_client.target(OTHER), (default.url, None))
        self.assertEqual(server_client.read_config()["url"], default.url, "--repo leaves the default server alone")

    def test_url_replaces_the_default_server_and_says_when_star_goes_elsewhere(self):
        first, second, third = self.stub(), self.stub(), self.stub()
        connect(first.url)
        connect(second.url)
        self.assertEqual(server_client.read_routing().servers, {"default": second.url})
        self.write_config("servers.toml", f"[servers.other]\nurl = '{third.url}'\n[[routes]]\nrepo = '*'\nhome = 'other'\n")
        code, out = connect(first.url)
        self.assertIn("the * route sends repos to other; to send them here, run: agent-memory route set '*' default", out)
        self.assertEqual(server_client.target(REPO), (third.url, None))

    def test_the_first_write_moves_the_old_files(self):
        team, default = self.stub(token="am_team"), self.stub(token="am_old")
        self.write_config("server", f"url = {default.url}\ntoken = am_old\nmode = per-repo\n")
        self.write_config("servers", f"{OTHER} = {team.url}\n")
        self.write_config("tokens", f"{team.url} = am_team\n")
        before = (self.config / "server").read_text()
        code, out = connect(team.url, stdin="am_team\n", token_stdin=True, repo=REPO)
        self.assertEqual(code, 0)
        self.assertIn("moved the CLI's config into", out)
        self.assertEqual((self.config / "server").read_text(), before, "the old files are left as they were")
        self.assertEqual(server_client.read_tokens()[default.url], "am_old", "the server file's token moved into tokens")
        self.assertEqual(server_client.target(OTHER), (team.url, "am_team"))
        self.assertEqual(server_client.target(REPO), (team.url, "am_team"))
        self.assertEqual(server_client.target("gitlab.com/x/y"), (default.url, "am_old"))
        # The old files are no longer read: a change there does nothing.
        self.write_config("server", "url = http://elsewhere.test\n")
        self.assertEqual(server_client.target("gitlab.com/x/y"), (default.url, "am_old"))
        code, out = connect(default.url, stdin="am_old\n", token_stdin=True)
        self.assertNotIn("moved the CLI's config", out, "the note is printed once, by the write that moved it")

    def test_the_move_keeps_the_token_shared_mode_used(self):
        # Shared mode never read tokens, so a stale line for the default URL doesn't survive the move.
        default, team = self.stub(), self.stub(token="am_team")
        self.write_config("server", f"url = {default.url}\nmode = shared\n")
        self.write_config("tokens", f"{default.url} = am_stale_from_per_repo\n")
        self.assertEqual(server_client.target(OTHER), (default.url, None))
        connect(team.url, stdin="am_team\n", token_stdin=True, repo=REPO)
        self.assertEqual(server_client.target(OTHER), (default.url, None))
        self.assertNotIn(default.url, server_client.read_tokens())
        self.assertEqual(server_client.target(REPO), (team.url, "am_team"))

    def test_auth_off_removes_a_token_saved_earlier(self):
        stub = self.stub(token="am_t")
        connect(stub.url, stdin="am_t\n", token_stdin=True)
        self.assertEqual(server_client.read_tokens(), {stub.url: "am_t"})
        stub.token = None  # the server turns auth off
        code, out = connect(stub.url)
        self.assertIn(f"removed the token saved for {stub.url}: the server has auth off", out)
        self.assertEqual(server_client.read_tokens(), {})
        self.assertEqual(server_client.target(REPO), (stub.url, None))

    def test_a_failed_command_writes_nothing_tokens_included(self):
        stub = self.stub(token="am_old")
        self.write_config("server", f"url = {stub.url}\ntoken = am_old\nmode = shared\n")
        self.write_config("tokens", f"{stub.url} = am_stale\n")
        before = {name: (self.config / name).read_text() for name in ("server", "tokens")}
        with self.assertRaisesRegex(SystemExit, "did not answer"):
            server_cmd(agent_memory.server_add, name="acme", url="http://127.0.0.1:9", token_stdin=False)
        with self.assertRaisesRegex(SystemExit, "no server named 'nosuch'"):
            server_cmd(agent_memory.route_set, pattern="*", home="nosuch", read="")
        with self.assertRaisesRegex(SystemExit, "unknown or revoked"):
            connect(stub.url, stdin="am_wrong\n", token_stdin=True)
        self.assertEqual({name: (self.config / name).read_text() for name in ("server", "tokens")}, before)
        self.assertFalse((self.config / "servers.toml").exists())

    def test_a_new_default_url_names_the_routes_that_follow_it(self):
        first, second = self.stub(), self.stub()
        self.write_config("server", f"url = {first.url}\nmode = per-repo\n")
        self.write_config("servers", f"github.com/acme/pinned = {first.url}\n")
        code, out = connect(second.url)
        self.assertIn(f"the server default is {second.url} (was {first.url})", out)
        self.assertIn(f"these routes use default, so they now go to {second.url} too: github.com/acme/pinned (home)", out)


def server_cmd(function, stdin="", **values):
    return run_cli(function, stdin, **values)


class ServerCommandsTest(HomeCase):
    """agent-memory server add, list and remove."""

    def add(self, name, url, token=None):
        return server_cmd(agent_memory.server_add, f"{token}\n" if token else "", name=name, url=url, token_stdin=bool(token))

    def test_add_checks_the_server_first_then_writes_it_and_its_token(self):
        stub = self.stub(token="am_acme")
        with self.assertRaisesRegex(SystemExit, "connect again with --token-stdin"):
            self.add("acme", stub.url)
        self.assertFalse((self.config / "servers.toml").exists())
        code, out = self.add("acme", stub.url, "am_acme")
        self.assertEqual(code, 0)
        self.assertIn(f"added the server acme: {stub.url}", out)
        self.assertIn("no route uses acme yet", out)
        self.assertEqual(server_client.read_routing().servers, {"acme": stub.url})
        self.assertEqual(server_client.read_tokens(), {stub.url: "am_acme"})
        # Again without --token-stdin: the stored token is used for the check, and kept.
        code, out = self.add("acme", stub.url)
        self.assertEqual(code, 0)
        self.assertEqual(server_client.read_tokens(), {stub.url: "am_acme"})

    def test_add_reuses_the_old_server_files_token(self):
        stub = self.stub(token="am_old")
        self.write_config("server", f"url = {stub.url}\ntoken = am_old\nmode = shared\n")
        code, out = self.add("personal", stub.url)
        self.assertEqual(code, 0, out)
        self.assertEqual(server_client.read_tokens(), {stub.url: "am_old"})

    def test_the_mode_read_config_builds_follows_the_routes(self):
        stub, other = self.stub(), self.stub()
        self.add("acme", stub.url)
        server_cmd(agent_memory.route_set, pattern="github.com/acme/*", home="acme", read="")
        self.assertEqual(server_client.read_config()["mode"], "per-repo", "no * route: repos go to different places")
        server_cmd(agent_memory.route_set, pattern="*", home="acme", read="")
        self.add("studio", other.url)
        self.assertEqual(server_client.read_config()["mode"], "shared", "every route's home is the * route's")
        server_cmd(agent_memory.route_set, pattern="github.com/studio/*", home="studio", read="")
        self.assertEqual(server_client.read_config()["mode"], "per-repo")

    def test_a_bad_name_is_refused_and_a_new_url_replaces_the_old(self):
        one, two = self.stub(), self.stub()
        with self.assertRaisesRegex(SystemExit, "can't name a server"):
            self.add("Acme", one.url)
        self.add("acme", one.url)
        code, out = self.add("acme", two.url)
        self.assertIn(f"the server acme is now {two.url} (was {one.url})", out)

    def test_a_read_only_token_is_kept_and_said(self):
        stub = self.stub(token="am_read", scopes=["read"])
        code, out = self.add("studio", stub.url, "am_read")
        self.assertIn("this token can't write: studio can be read, and can't be a route's home", out)
        self.assertEqual(server_client.read_tokens(), {stub.url: "am_read"})

    def test_list_says_who_answers_and_which_routes_use_each_server(self):
        acme, down = self.stub(token="am_acme"), self.stub()
        acme.version = "0.3.0"
        self.add("acme", acme.url, "am_acme")
        self.add("old", down.url)
        server_cmd(agent_memory.route_set, pattern="github.com/acme/*", home="acme", read="old")
        down.close()
        code, out = server_cmd(agent_memory.server_list, json=True)
        rows = {row["name"]: row for row in json.loads(out)}
        self.assertEqual((rows["acme"]["answers"], rows["acme"]["auth"], rows["acme"]["version"]), (True, "on", "0.3.0"))
        self.assertEqual(rows["acme"]["routes"], [{"repo": "github.com/acme/*", "as": "home"}])
        self.assertEqual((rows["old"]["answers"], rows["old"]["routes"]), (False, [{"repo": "github.com/acme/*", "as": "read"}]))
        self.assertIn("did not answer", rows["old"]["error"])
        code, out = server_cmd(agent_memory.server_list, json=False)
        self.assertIn(f"acme  {acme.url}\n  as tester in Org/Team, scopes: read, write, admin; token with no end date; version 0.3.0\n  routes: github.com/acme/* (home)", out)
        self.assertIn(f"old  {down.url}\n  not answering:", out)

    def test_remove_refuses_while_a_route_or_the_outbox_needs_it(self):
        stub = self.stub()
        self.add("acme", stub.url)
        server_cmd(agent_memory.route_set, pattern="*", home="acme", read="")
        with self.assertRaisesRegex(SystemExit, "routes use acme: \\* \\(home\\)"):
            server_cmd(agent_memory.server_remove, name="acme")
        server_cmd(agent_memory.route_remove, pattern="*")
        outbox.add(self.state, stub.url, "memory", {"text": "waits"})
        with self.assertRaisesRegex(SystemExit, "1 outbox item wait for"):
            server_cmd(agent_memory.server_remove, name="acme")
        for path in outbox.root(self.state).glob("*.json"):
            path.unlink()
        code, out = server_cmd(agent_memory.server_remove, name="acme")
        self.assertIn(f"removed the server acme ({stub.url})", out)
        self.assertEqual(server_client.read_routing().servers, {})
        with self.assertRaisesRegex(SystemExit, "no server named 'acme'"):
            server_cmd(agent_memory.server_remove, name="acme")


class RouteCommandsTest(HomeCase):
    """agent-memory route set, remove, list and show."""

    def setUp(self):
        super().setUp()
        self.write_config("servers.toml", "[servers.acme]\nurl = 'http://acme.test'\n[servers.studio]\nurl = 'http://studio.test'\n")

    def route(self, function, **values):
        return server_cmd(function, **values)

    def test_set_adds_replaces_and_checks_the_names(self):
        code, out = self.route(agent_memory.route_set, pattern="github.com/acme/*", home="acme", read="studio, acme")
        self.assertEqual(out, "route github.com/acme/*: home acme (http://acme.test), reads acme, studio\n")
        self.route(agent_memory.route_set, pattern="GitHub.com/ACME/*", home="studio", read="")
        routes = server_client.read_routing().routes
        self.assertEqual([(route.repo, route.home, route.read) for route in routes], [("GitHub.com/ACME/*", "studio", [])])
        with self.assertRaisesRegex(SystemExit, "no server named 'web'"):
            self.route(agent_memory.route_set, pattern="*", home="web", read="")
        with self.assertRaisesRegex(SystemExit, "no server named 'web'"):
            self.route(agent_memory.route_set, pattern="*", home="acme", read="web")
        with self.assertRaisesRegex(SystemExit, "may use \\* as a wildcard"):
            self.route(agent_memory.route_set, pattern="github.com/a?", home="acme", read="")

    def test_list_remove_and_the_strict_note(self):
        self.route(agent_memory.route_set, pattern="github.com/acme/*", home="acme", read="studio")
        self.route(agent_memory.route_set, pattern="*", home="studio", read="")
        code, out = self.route(agent_memory.route_list, json=True)
        self.assertEqual(json.loads(out), [
            {"repo": "github.com/acme/*", "home": "acme", "reads": ["acme", "studio"]},
            {"repo": "*", "home": "studio", "reads": ["studio"]},
        ])
        code, out = self.route(agent_memory.route_remove, pattern="*")
        self.assertIn("there is no * route: a repo that no route matches can't be approved", out)
        code, out = self.route(agent_memory.route_list, json=False)
        self.assertIn("github.com/acme/*  home acme  reads acme, studio", out)
        self.assertIn("there is no * route", out)
        with self.assertRaisesRegex(SystemExit, "there is no route"):
            self.route(agent_memory.route_remove, pattern="*")

    def test_show_takes_a_remote_id_or_a_folder(self):
        self.route(agent_memory.route_set, pattern="github.com/acme/*", home="acme", read="studio")
        code, out = self.route(agent_memory.route_show, target="github.com/acme/api")
        self.assertEqual(out, "github.com/acme/api matches github.com/acme/*\n  home: acme (http://acme.test)\n  reads: acme, studio\n")
        clone = Path(self.tmp.name) / "clone"
        clone.mkdir()
        subprocess.run(["git", "init", "-q", str(clone)], check=True)
        subprocess.run(["git", "-C", str(clone), "remote", "add", "origin", "git@github.com:acme/web.git"], check=True)
        code, out = self.route(agent_memory.route_show, target=str(clone))
        self.assertTrue(out.startswith("github.com/acme/web matches github.com/acme/*\n"), out)
        with self.assertRaisesRegex(SystemExit, "no route sends gitlab.com/x/y"):
            self.route(agent_memory.route_show, target="gitlab.com/x/y")

    def test_the_old_files_are_listed_and_moved_by_the_first_change(self):
        (self.config / "servers.toml").unlink()
        self.write_config("server", "url = http://old.test\ntoken = am_old\n")
        code, out = self.route(agent_memory.route_list, json=False)
        self.assertIn("*  home default  reads default", out)
        self.assertIn("read from the old server and servers files", out)
        code, out = self.route(agent_memory.route_set, pattern=REPO, home="default", read="")
        self.assertIn("moved the CLI's config into", out)
        self.assertEqual(server_client.read_tokens(), {"http://old.test": "am_old"})
        self.assertEqual(agent_memory.server_for(REPO), ("http://old.test", "am_old"))

    def test_without_any_config_the_reads_say_how_to_start(self):
        (self.config / "servers.toml").unlink()
        with self.assertRaisesRegex(SystemExit, "no agent-memory server is configured"):
            self.route(agent_memory.route_list, json=False)
        with self.assertRaisesRegex(SystemExit, "no server named 'acme'"):
            self.route(agent_memory.route_set, pattern="*", home="acme", read="")


def migrate(dry_run=False, client_for=None):
    out = io.StringIO()
    code = memory_migrate.migrate(dry_run=dry_run, out=out, client_for=client_for)
    return code, out.getvalue()


class MigrateTest(HomeCase):
    def setUp(self):
        super().setUp()
        self.rows = fixture_rows()
        self.local = self.state / "data" / "memories.sqlite"
        write_store(self.local, self.rows, [(REPO, sha(1)), (REPO, sha(2))])
        self.stub_server = self.stub(token="am_admin")
        self.write_config("server", f"url = {self.stub_server.url}\ntoken = am_admin\n")

    def imports(self):
        return [request for request in self.stub_server.requests if request["path"] == "/v1/admin/import"]

    def test_dry_run_counts_and_sends_nothing(self):
        code, out = migrate(dry_run=True)
        self.assertEqual(code, 0)
        self.assertIn("memories: 86", out)
        self.assertIn("rejected commits: 2", out)
        self.assertIn(f"repos: {REPO}", out)
        self.assertIn("people: ana, miguel", out)
        self.assertEqual(self.stub_server.requests, [])

    def test_dry_run_without_a_server_still_counts(self):
        (self.config / "server").unlink()
        code, out = migrate(dry_run=True)
        self.assertIn("(no server configured)", out)
        self.assertIn("memories: 86", out)
        with self.assertRaisesRegex(server_client.ConfigError, "connect --url"):
            migrate()

    def test_rows_arrive_with_ids_people_and_timestamps_intact(self):
        before = self.local.read_bytes()
        code, out = migrate()
        self.assertEqual(code, 0, out)
        rows = self.stub_server.rows
        self.assertEqual(len(rows), 86)
        for document, updated_at in self.rows:
            sent = rows[document["id"]]
            self.assertEqual(sent["person"], document["person"])
            self.assertEqual(sent["updated_at"], updated_at)
            self.assertEqual(sent["occurred_at"], document["occurred_at"])
            self.assertEqual(sent["text"], document["text"])
            self.assertEqual(sent.get("commits", []), document.get("commits", []))
        self.assertEqual(rows["miguel-learning-s4"]["superseded_by"], "ana-learning-s7")
        self.assertEqual(self.stub_server.rejections, {(REPO, sha(1)), (REPO, sha(2))})
        self.assertEqual([len(request["body"]["memories"]) for request in self.imports()], [50, 36, 0])
        self.assertEqual(len(self.imports()[-1]["body"]["rejections"]), 2)
        self.assertIn("sent: 86 written, 0 already there or newer, 2 rejections new", out)
        self.assertIn("verified: all 86 memories and 2 rejections are there", out)
        self.assertIn("the server holds 86 memories in all", out)
        self.assertEqual(self.local.read_bytes(), before, "migrate never writes the laptop's file")

    def test_a_rerun_is_a_no_op(self):
        migrate()
        held = json.dumps(self.stub_server.rows, sort_keys=True)
        code, out = migrate()
        self.assertEqual(code, 0)
        self.assertIn("sent: 0 written, 86 already there or newer, 0 rejections new", out)
        self.assertEqual(json.dumps(self.stub_server.rows, sort_keys=True), held)

    def test_a_missing_or_changed_row_is_reported(self):
        original = StubServer.route

        def drops_one(stub, method, path, query, body):
            status, payload = original(stub, method, path, query, body)
            if path == "/v1/admin/import":
                stub.rows.pop("ana-learning-s1", None)
                if "miguel-change-s0" in stub.rows:
                    stub.rows["miguel-change-s0"] = {**stub.rows["miguel-change-s0"], "text": "edited on the server"}
            return status, payload

        with mock.patch.object(StubServer, "route", drops_one):
            code, out = migrate()
        self.assertEqual(code, 1)
        self.assertIn("missing on the server: ana-learning-s1", out)
        self.assertIn("differs on the server: miguel-change-s0", out)

    def test_a_refused_import_stops_with_its_error(self):
        self.stub_server.fail_next = (403, {"error": "this token lacks the admin scope"})
        with self.assertRaises(server_client.ServerError) as caught:
            migrate()
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(self.stub_server.rows, {})
        with self.assertRaisesRegex(SystemExit, "lacks the admin scope"):
            self.stub_server.fail_next = (403, {"error": "this token lacks the admin scope"})
            with contextlib.redirect_stdout(io.StringIO()):
                agent_memory.migrate_cmd(argparse.Namespace(dry_run=False))

    def test_per_repo_files_go_to_the_server_their_remote_maps_to(self):
        self.local.unlink()
        self.write_config("database", "mode = per-repo\n")
        team = self.stub(token="am_team")
        self.write_config("server", f"url = {self.stub_server.url}\ntoken = am_admin\nmode = per-repo\n")
        self.write_config("servers", f"{OTHER} = {team.url}\n")
        self.write_config("tokens", f"{team.url} = am_team\n")
        base = self.home / ".local" / "share" / "agent-memory" / "databases"
        write_store(base / "github.com--example--proj" / "memories.sqlite", fixture_rows(3), [(REPO, sha(9))])
        write_store(base / "github.com--example--other" / "memories.sqlite", fixture_rows(2, repo=OTHER, people=("zoe",)))
        code, out = migrate()
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(self.stub_server.rows), ["ana-learning-s1", "miguel-change-s0", "miguel-decision-s2"])
        self.assertEqual(sorted(team.rows), ["zoe-change-s0", "zoe-learning-s1"])
        self.assertEqual(self.stub_server.rejections, {(REPO, sha(9))})
        self.assertEqual(team.rejections, set())

    def test_a_row_superseded_on_the_server_is_kept_and_passes(self):
        migrate()
        held = self.stub_server.rows["ana-learning-s1"]
        self.stub_server.rows["ana-learning-s1"] = {**held, "superseded_by": "ana-learning-s9", "updated_at": "2026-12-01T00:00:00+00:00"}
        code, out = migrate()
        self.assertEqual(code, 0, out)
        self.assertIn("newer on the server, kept there: ana-learning-s1", out)
        self.assertNotIn("differs", out)
        self.assertEqual(self.stub_server.rows["ana-learning-s1"]["superseded_by"], "ana-learning-s9")

    def test_the_token_needs_admin_and_read_before_anything_is_sent(self):
        for scopes, missing in ((("admin",), "lacks read"), (("read", "write"), "lacks admin")):
            self.stub_server.scopes = list(scopes)
            with self.subTest(scopes=scopes):
                with self.assertRaisesRegex(server_client.ConfigError, f"admin and read scopes.*{missing}. Nothing was sent"):
                    migrate()
        self.assertEqual(self.imports(), [])
        self.assertEqual(self.stub_server.rows, {})

    def test_the_local_files_come_from_the_legacy_mode_not_the_server_file(self):
        # data/memories.sqlite is a shared store: no database file says otherwise.
        self.write_config("server", f"url = {self.stub_server.url}\ntoken = am_admin\nmode = per-repo\n")
        code, out = migrate()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.stub_server.rows), 86)

    def test_files_in_the_other_mode_are_not_silently_skipped(self):
        self.write_config("database", "mode = per-repo\n")
        code, out = migrate()
        self.assertEqual(code, 0, out)
        self.assertIn(f"reading {self.local} (a shared store; ~/.config/agent-memory/database says per-repo)", out)
        self.assertEqual(len(self.stub_server.rows), 86)

    def test_both_layouts_are_read_when_both_hold_files(self):
        base = self.home / ".local" / "share" / "agent-memory" / "databases"
        extra = fixture_rows(1, repo="github.com/acme/other", people=("ana",))
        extra[0][0]["id"] = "ana-change-other"
        write_store(base / "acme-other" / "memories.sqlite", extra)
        code, out = migrate()
        self.assertEqual(code, 0, out)
        self.assertIn(f"reading {self.local}\n", out)
        self.assertIn("databases/acme-other/memories.sqlite (a per-repo store", out)
        self.assertEqual(len(self.stub_server.rows), 87)
        self.assertIn("ana-change-other", self.stub_server.rows)
        self.assertIn("verified: all 87 memories and 2 rejections are there", out)

    def test_a_repo_no_route_sends_anywhere_stops_migrate_before_anything_is_sent(self):
        base = self.home / ".local" / "share" / "agent-memory" / "databases"
        extra = fixture_rows(1, repo=OTHER, people=("ana",))
        extra[0][0]["id"] = "ana-change-other"
        write_store(base / "other" / "memories.sqlite", extra)
        self.write_config("servers.toml", f"[servers.main]\nurl = '{self.stub_server.url}'\n[[routes]]\nrepo = '{REPO}'\nhome = 'main'\n")
        self.write_config("tokens", f"{self.stub_server.url} = am_admin\n")
        code, out = migrate(dry_run=True)
        self.assertEqual(code, 0)
        self.assertIn(f"no route sends these repos to a server, and there is no * route: {OTHER}", out)
        self.assertIn("memories: 86", out)
        code, out = migrate()
        self.assertEqual(code, 1)
        self.assertIn(f"no route sends these repos to a server, and there is no * route: {OTHER}", out)
        self.assertEqual(self.imports(), [])
        self.assertEqual(self.stub_server.rows, {})
        # With a route for it, the same run goes through.
        self.write_config("servers.toml", f"[servers.main]\nurl = '{self.stub_server.url}'\n[[routes]]\nrepo = '*'\nhome = 'main'\n")
        code, out = migrate()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.stub_server.rows), 87)

    def test_an_id_in_two_local_files_is_refused(self):
        self.local.unlink()
        self.write_config("database", "mode = per-repo\n")
        self.write_config("server", f"url = {self.stub_server.url}\nmode = per-repo\n")
        base = self.home / ".local" / "share" / "agent-memory" / "databases"
        write_store(base / "a" / "memories.sqlite", fixture_rows(1))
        write_store(base / "b" / "memories.sqlite", fixture_rows(1))
        with self.assertRaisesRegex(store_core.StoreError, "more than one local file"):
            migrate()


class ListTest(HomeCase):
    def list_args(self, **changes):
        values = {name: None for name in agent_memory.LIST_FILTERS}
        values.update(limit=20, offset=0, database=None, server=None)
        values.update(changes)
        return values

    def test_list_goes_through_the_server_when_one_is_connected(self):
        stub = self.stub(token="am_t")
        self.write_config("server", f"url = {stub.url}\ntoken = am_t\n")
        stub.rows = {document["id"]: {**document, "updated_at": stamp} for document, stamp in fixture_rows(3)}
        code, out = run_cli(agent_memory.list_memories, **self.list_args(repo=REPO, since="2026-11-01"))
        self.assertEqual(code, 0)
        self.assertEqual([hit["document_id"] for hit in json.loads(out)], ["miguel-change-s0", "ana-learning-s1", "miguel-decision-s2"])
        query = stub.requests[-1]["query"]
        self.assertEqual(query["repo"], [REPO])
        self.assertEqual(query["since"], ["2026-11-01"])
        self.assertEqual(query["limit"], ["20"])
        self.assertNotIn("team", query)

    def test_a_refused_filter_is_the_servers_message(self):
        stub = self.stub()
        self.write_config("server", f"url = {stub.url}\n")
        with self.assertRaisesRegex(SystemExit, "since must be an ISO-8601 time"):
            run_cli(agent_memory.list_memories, **self.list_args(since="yesterday"))

    def test_list_asks_the_home_server_of_the_repo(self):
        default, team = self.stub(), self.stub()
        self.write_config("server", f"url = {default.url}\nmode = per-repo\n")
        self.write_config("servers", f"{OTHER} = {team.url}\n")
        # --database, the old flag, names the repo whose home server is asked.
        run_cli(agent_memory.list_memories, **self.list_args(database=OTHER))
        self.assertEqual((len(team.requests), default.requests), (1, []))
        # --repo, the filter, picks that repo's home server too.
        run_cli(agent_memory.list_memories, **self.list_args(repo=OTHER))
        self.assertEqual((len(team.requests), default.requests), (2, []))
        self.assertEqual(team.requests[-1]["query"]["repo"], [OTHER])
        run_cli(agent_memory.list_memories, **self.list_args(repo=REPO))
        self.assertEqual(len(default.requests), 1)

    def test_a_subfolder_takes_its_repo_roots_remote_id(self):
        acme, other = self.stub(), self.stub()
        self.write_config("servers.toml", f"[servers.acme]\nurl = '{acme.url}'\n[servers.other]\nurl = '{other.url}'\n"
                          "[[routes]]\nrepo = 'github.com/acme/*'\nhome = 'acme'\n[[routes]]\nrepo = 'github.com/other/*'\nhome = 'other'\n")
        clone = Path(self.tmp.name) / "clone"
        (clone / "sub").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(clone)], check=True)
        subprocess.run(["git", "-C", str(clone), "remote", "add", "origin", "https://github.com/other/x.git"], check=True)
        (clone / ".agent-memory.toml").write_text('repo = "github.com/acme/x"\n')
        with mock.patch.object(os, "getcwd", return_value=str(clone / "sub")):
            run_cli(agent_memory.list_memories, **self.list_args())
        self.assertEqual((len(acme.requests), other.requests), (1, []))
        code, out = run_cli(agent_memory.route_show, target=str(clone / "sub"))
        self.assertTrue(out.startswith("github.com/acme/x matches github.com/acme/*"), out)

    def test_server_asks_that_server_by_name(self):
        acme, studio = self.stub(token="am_acme"), self.stub()
        self.write_config("servers.toml", f"[servers.acme]\nurl = '{acme.url}'\n[servers.studio]\nurl = '{studio.url}'\n"
                          "[[routes]]\nrepo = '*'\nhome = 'acme'\n")
        self.write_config("tokens", f"{acme.url} = am_acme\n")
        run_cli(agent_memory.list_memories, **self.list_args(server="studio"))
        self.assertEqual((len(studio.requests), acme.requests), (1, []))
        run_cli(agent_memory.list_memories, **self.list_args(server="acme"))
        self.assertEqual(acme.requests[-1]["headers"].get("Authorization"), "Bearer am_acme")
        with self.assertRaisesRegex(SystemExit, "no server named 'nope'"):
            run_cli(agent_memory.list_memories, **self.list_args(server="nope"))
        with self.assertRaisesRegex(SystemExit, "pass one"):
            run_cli(agent_memory.list_memories, **self.list_args(server="acme", database=REPO))

    def test_without_a_server_list_says_how_to_connect_and_never_reads_the_local_file(self):
        write_store(self.state / "data" / "memories.sqlite", fixture_rows(2))
        with self.assertRaisesRegex(SystemExit, "agent-memory connect --url"):
            run_cli(agent_memory.list_memories, **self.list_args())


@unittest.skipUnless(HAVE_STARLETTE, "needs the server extra (scripts/test-server)")
class MigrateIntoTheRealServerTest(HomeCase):
    """migrate against the real app, through Starlette's TestClient in place of urllib."""

    def setUp(self):
        super().setUp()
        from starlette.testclient import TestClient

        from agent_memory_server.app import create_app
        from agent_memory_server.embedding import Embedding
        from agent_memory_server.qdrant import Qdrant
        from agent_memory_server.settings import Settings
        from agent_memory_server.store import ServerStore
        from server_doubles import FakeQdrant, HashEmbedder

        quiet = logging.getLogger("httpx")
        self.addCleanup(quiet.setLevel, quiet.level)
        quiet.setLevel(logging.WARNING)
        data = Path(self.tmp.name) / "server"
        settings = Settings(data_dir=data, models_dir=data / "models", auth="off")
        self.server_store = ServerStore(settings.db_path)
        embedding = Embedding(self.server_store, HashEmbedder(), Qdrant("http://qdrant:6333", transport=FakeQdrant()))
        self.http = TestClient(create_app(settings, self.server_store, embedding, retry_seconds=0), base_url="http://127.0.0.1:8765")
        self.addCleanup(self.http.close)
        self.rows = fixture_rows()
        # A row kept before the review flow converted occurred_at to UTC.
        offset, stamp = self.rows[5]
        self.rows[5] = ({**offset, "occurred_at": "2026-11-20T11:00:00+01:00"}, stamp)
        no_time, stamp = self.rows[6]
        self.rows[6] = ({key: value for key, value in no_time.items() if key != "occurred_at"}, stamp)
        write_store(self.state / "data" / "memories.sqlite", self.rows, [(REPO, sha(1))])
        self.write_config("server", "url = http://127.0.0.1:8765\n")

    def opener(self, request, timeout):
        from urllib.error import HTTPError

        response = self.http.request(
            request.get_method(), request.full_url, content=request.data, headers=dict(request.header_items())
        )
        if response.status_code >= 400:
            raise HTTPError(request.full_url, response.status_code, response.reason_phrase, response.headers, io.BytesIO(response.content))
        return contextlib.closing(io.BytesIO(response.content))

    def client_for(self, url, token):
        return server_client.Client(url, token, opener=self.opener)

    def test_search_and_repos_through_the_real_app(self):
        code, out = migrate(client_for=self.client_for)
        self.assertEqual(code, 0, out)
        client = self.client_for("http://127.0.0.1:8765", None)
        repos = {row["repo"]: row["memories"] for row in client.repos()}
        self.assertEqual(sum(repos.values()), 86)
        self.assertIn(REPO, repos)
        found = client.search("a note", repo=REPO, limit=3)
        self.assertEqual(set(found), {"query", "filter", "results", "not_yet_searchable", "search_mode"})
        self.assertEqual(found["search_mode"], "hybrid")
        self.assertEqual(found["filter"], {"repo": REPO})
        self.assertEqual(len(found["results"]), 3)
        self.assertTrue(all(hit["repo"] == REPO and "score" in hit for hit in found["results"]))
        with self.assertRaises(server_client.ServerError) as caught:
            client.search("x", tool="git")
        self.assertEqual(caught.exception.status, 400)

    def test_migrate_verifies_against_the_real_server(self):
        code, out = migrate(client_for=self.client_for)
        self.assertEqual(code, 0, out)
        self.assertIn("verified: all 86 memories and 1 rejections are there", out)
        self.assertIn("the server holds 86 memories in all", out)
        self.assertEqual(self.server_store.get_memory("ana-decision-s5")["occurred_at"], "2026-11-20T10:00:00+00:00")
        self.assertIsNone(self.server_store.get_memory("miguel-change-s6")["occurred_at"])
        code, out = migrate(client_for=self.client_for)
        self.assertEqual(code, 0, out)
        self.assertIn("sent: 0 written, 86 already there or newer, 0 rejections new", out)
        # A newer note supersedes a migrated one on the server; a rerun keeps it and passes.
        newer = {
            "kind": "learning", "domain": "code", "text": "replaces s1", "repo": REPO, "tool": "git", "session_id": "late",
            "org": "Org", "team": "Team", "person": "ana", "occurred_at": "2026-11-21T10:00:00+00:00", "supersedes": "ana-learning-s1",
        }
        self.assertEqual(self.http.post("/v1/memories", json=newer).status_code, 201)
        self.assertEqual(self.server_store.get_memory("ana-learning-s1")["superseded_by"], "ana-learning-late")
        code, out = migrate(client_for=self.client_for)
        self.assertEqual(code, 0, out)
        self.assertIn("newer on the server, kept there: ana-learning-s1", out)


if __name__ == "__main__":
    unittest.main()

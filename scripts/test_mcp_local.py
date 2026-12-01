#!/usr/bin/env python3
"""agent-memory mcp: the local read-only MCP server over stdio. Standard library only.

Two StubServers stand in for the servers a repo reads, and every test has a
temporary HOME, so nothing reads the real ~/.config/agent-memory.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import mcp_local
from stub_server import StubServer

ACME = "github.com/acme/api"
STUDIO = "github.com/studio/web"


def row(document_id, repo, text, occurred_at, superseded_by=None, person="tester"):
    found = {
        "id": document_id,
        "kind": "learning",
        "domain": "code",
        "text": text,
        "repo": repo,
        "tool": "note",
        "session_id": document_id.rsplit("-", 1)[-1],
        "org": "Org",
        "team": "Team",
        "person": person,
        "occurred_at": occurred_at,
        "updated_at": occurred_at,
        "commits": [],
    }
    if superseded_by:
        found["superseded_by"] = superseded_by
    return found


class McpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home), "AGENT_MEMORY_DIR": str(Path(self.tmp.name) / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = self.home / ".config" / "agent-memory"
        self.config.mkdir(parents=True)
        # acme has auth on, studio has it off.
        self.acme = StubServer(token="am_acme_read")
        self.studio = StubServer()
        for stub in (self.acme, self.studio):
            self.addCleanup(stub.close)
        self.acme.rows = {
            document["id"]: document
            for document in (
                row("tester-learning-a1", ACME, "the deploy needs a token", "2026-11-20T10:00:00+00:00"),
                row("tester-learning-a2", ACME, "the deploy runs on monday", "2026-11-18T10:00:00+00:00"),
            )
        }
        self.studio.rows = {
            document["id"]: document
            for document in (
                row("tester-learning-s1", STUDIO, "the frontend caches the deploy token", "2026-11-21T10:00:00+00:00"),
                row("tester-learning-s2", STUDIO, "the frontend uses vite", "2026-11-19T10:00:00+00:00"),
            )
        }
        self.write_routes(star=False)
        self.write_read_tokens({self.acme.url: "am_acme_read"})
        self.clones = {}
        self.cwd = str(self.home)

    def write_routes(self, star):
        text = (
            f"[servers.acme]\nurl = '{self.acme.url}'\n[servers.studio]\nurl = '{self.studio.url}'\n"
            "[[routes]]\nrepo = 'github.com/acme/*'\nhome = 'acme'\nread = ['studio']\n"
            "[[routes]]\nrepo = 'github.com/studio/*'\nhome = 'studio'\n"
        )
        if star:
            text += "[[routes]]\nrepo = '*'\nhome = 'studio'\n"
        (self.config / "servers.toml").write_text(text)

    def write_read_tokens(self, tokens):
        found = {url: {"token": token, "token_id": f"t_{index}"} for index, (url, token) in enumerate(tokens.items())}
        (self.config / "read-tokens.json").write_text(json.dumps(found))

    def clone(self, remote):
        folder = Path(self.tmp.name) / remote.replace("/", "_")
        folder.mkdir(exist_ok=True)
        self.clones[str(folder)] = remote
        return str(folder)

    def git_remote(self, folder):
        return self.clones.get(str(folder), "")

    def run_lines(self, lines, environ=None):
        out = io.StringIO()
        mcp_local.serve(
            io.StringIO("".join(line + "\n" for line in lines)),
            out,
            git_remote=self.git_remote,
            version_of_cli="9.9.9",
            environ={"HOME": str(self.home), **(environ or {})},
            cwd=self.cwd,
            log=lambda line: None,
        )
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def call(self, name, arguments=None, environ=None, version="2025-06-18"):
        """(isError, structured answer or text) for one tools/call after initialize."""
        answers = self.run_lines(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": version}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}),
            ],
            environ,
        )
        result = answers[1]["result"]
        if result["isError"]:
            return True, result["content"][0]["text"]
        return False, result.get("structuredContent", json.loads(result["content"][0]["text"]))


class ProtocolTest(McpCase):
    def test_initialize_echoes_a_known_version_and_lists_four_read_only_tools(self):
        answers = self.run_lines(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}),
            ]
        )
        self.assertEqual([answer["id"] for answer in answers], [1, 2, 3], "a notification gets no answer")
        started = answers[0]["result"]
        self.assertEqual((started["protocolVersion"], started["serverInfo"]), ("2025-03-26", {"name": "agent-memory", "version": "9.9.9"}))
        self.assertEqual(started["capabilities"], {"tools": {"listChanged": False}})
        tools = answers[1]["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], ["search", "get", "list", "repos"])
        for tool in tools:
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertFalse(tool["annotations"]["destructiveHint"])
        self.assertEqual(answers[2]["result"], {})

    def test_an_unknown_version_gets_the_latest(self):
        answers = self.run_lines([json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2031-01-01"}})])
        self.assertEqual(answers[0]["result"]["protocolVersion"], mcp_local.LATEST)

    def test_discover_and_other_methods_are_not_found_so_a_client_falls_back(self):
        answers = self.run_lines(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "server/discover"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "resources/list"}),
            ]
        )
        self.assertEqual([answer["error"]["code"] for answer in answers], [-32601, -32601])

    def test_bad_input_gets_json_rpc_errors_and_the_server_goes_on(self):
        answers = self.run_lines(
            [
                "{not json",
                "[]",
                json.dumps({"id": 4, "method": "ping"}),
                json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "write", "arguments": {}}}),
                json.dumps({"jsonrpc": "2.0", "id": 6, "method": "ping"}),
            ]
        )
        self.assertEqual([answer.get("error", {}).get("code") for answer in answers], [-32700, -32600, -32600, -32602, None])
        self.assertEqual(answers[-1]["id"], 6)

    def test_a_batch_gets_one_array(self):
        answers = self.run_lines(
            [
                json.dumps(
                    [
                        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                        {"jsonrpc": "2.0", "method": "notifications/initialized"},
                        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                    ]
                )
            ]
        )
        self.assertEqual(answers, [[{"jsonrpc": "2.0", "id": 1, "result": {}}, {"jsonrpc": "2.0", "id": 2, "result": {}}]])

    def test_structured_content_only_from_2025_06_18(self):
        project = self.clone(ACME)
        for version, structured in (("2025-03-26", False), ("2025-06-18", True), ("2025-11-25", True)):
            with self.subTest(version=version):
                answers = self.run_lines(
                    [
                        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": version}}),
                        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "repos", "arguments": {"project": project}}}),
                    ]
                )
                self.assertEqual("structuredContent" in answers[1]["result"], structured)


class RobustnessTest(McpCase):
    def test_a_lone_surrogate_doesnt_end_the_server(self):
        answers = self.run_lines(
            [
                '{"jsonrpc":"2.0","id":"\\ud800","method":"\\ud800"}',
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search", "arguments": {"query": "deploy \ud83d", "project": ACME}}}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}),
            ]
        )
        self.assertEqual(answers[0]["error"]["code"], -32601)
        self.assertEqual(answers[-1], {"jsonrpc": "2.0", "id": 3, "result": {}})

    def test_one_servers_400_doesnt_throw_away_the_others(self):
        self.studio.fail_path["/v1/search"] = (400, {"error": "unknown filter: kind"})
        failed, found = self.call("search", {"query": "deploy", "project": ACME})
        self.assertFalse(failed, found)
        self.assertEqual({hit["server"] for hit in found["results"]}, {"acme"})
        self.assertEqual([(entry["server"], "unknown filter" in entry["error"]) for entry in found["unavailable"]], [("studio", True)])
        self.acme.fail_path["/v1/search"] = (400, {"error": "unknown filter: kind"})
        failed, said = self.call("search", {"query": "deploy", "project": ACME})
        self.assertTrue(failed)
        self.assertIn("unknown filter: kind", said)

    def test_a_silent_server_costs_one_budget_not_one_per_request(self):
        from stub_server import SilentServer

        silent = SilentServer()
        self.addCleanup(silent.close)
        (self.config / "servers.toml").write_text(
            f"[servers.acme]\nurl = '{self.acme.url}'\n[servers.quiet]\nurl = '{silent.url}'\n"
            "[[routes]]\nrepo = '*'\nhome = 'acme'\nread = ['quiet']\n"
        )
        with mock.patch.object(mcp_local, "CALL_BUDGET", 1.0), mock.patch.object(mcp_local, "SERVER_TIMEOUT", 5.0):
            started = time.monotonic()
            failed, found = self.call("list", {"limit": 3})
            took = time.monotonic() - started
        self.assertFalse(failed, found)
        self.assertLess(took, 3.0)
        self.assertEqual([entry["server"] for entry in found["unavailable"]], ["quiet"])


class ProjectTest(McpCase):
    def test_instructions_name_the_project_found_at_start(self):
        environ = {"CLAUDE_PROJECT_DIR": self.clone(ACME)}
        answers = self.run_lines([json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})], environ)
        said = answers[0]["result"]["instructions"]
        self.assertIn(f"This project is {ACME}. It reads: acme (home), studio.", said)
        self.assertLessEqual(len(said), 4096)

    def test_without_a_project_the_instructions_say_to_pass_one(self):
        answers = self.run_lines([json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})])
        said = answers[0]["result"]["instructions"]
        self.assertIn("Pass project on every call", said)
        self.assertIn("github.com/acme/* -> acme, studio", said)

    def test_each_way_of_finding_the_project(self):
        acme_clone, studio_clone = self.clone(ACME), self.clone(STUDIO)
        # The argument: a folder, or a remote id.
        self.assertEqual(self.call("repos", {"project": acme_clone})[1]["project"], ACME)
        self.assertEqual(self.call("repos", {"project": STUDIO})[1]["project"], STUDIO)
        # CLAUDE_PROJECT_DIR, which Claude Code sets.
        self.assertEqual(self.call("repos", environ={"CLAUDE_PROJECT_DIR": studio_clone})[1]["project"], STUDIO)
        # The argument wins over CLAUDE_PROJECT_DIR.
        self.assertEqual(self.call("repos", {"project": ACME}, environ={"CLAUDE_PROJECT_DIR": studio_clone})[1]["project"], ACME)
        # The working folder, as Codex starts the server in the thread's folder.
        self.cwd = acme_clone
        self.assertEqual(self.call("repos")[1]["project"], ACME)

    def test_the_home_folder_is_never_the_project(self):
        self.clones[str(self.home)] = ACME
        self.cwd = str(self.home)
        failed, said = self.call("repos")
        self.assertTrue(failed)
        self.assertIn("no project was found and there is no * route", said)
        self.assertIn("github.com/acme/* -> acme, studio", said)

    def test_without_a_project_the_star_route_is_asked(self):
        self.write_routes(star=True)
        failed, found = self.call("repos")
        self.assertFalse(failed, found)
        self.assertEqual((found["project"], [server["server"] for server in found["servers"]]), (None, ["studio"]))

    def test_a_bad_project_argument_says_so(self):
        self.assertIn("is a folder or a remote id", self.call("repos", {"project": "nonsense"})[1])
        self.assertIn("is a folder or a remote id", self.call("repos", {"project": "owner/name"})[1], "a remote id starts with its host")
        self.write_routes(star=True)
        for missing in ("/Users/someone/work/backend", "~/no/such/folder", "./backend"):
            with self.subTest(project=missing):
                failed, said = self.call("repos", {"project": missing})
                self.assertTrue(failed, "a folder that isn't here must not fall back to the * route")
                self.assertIn("there is no folder", said)
        no_origin = Path(self.tmp.name) / "no-origin"
        no_origin.mkdir()
        self.assertIn("has no origin remote", self.call("repos", {"project": str(no_origin)})[1])

    def test_no_servers_toml_names_connect_editor(self):
        (self.config / "servers.toml").unlink()
        for tool in ("search", "get", "list", "repos"):
            with self.subTest(tool=tool):
                failed, said = self.call(tool, {"query": "x", "document_id": "x", "project": ACME})
                self.assertTrue(failed)
                self.assertIn("run agent-memory connect --editor", said)

    def test_the_old_files_are_never_read(self):
        (self.config / "servers.toml").unlink()
        (self.config / "server").write_text(f"url = {self.acme.url}\ntoken = am_write_token\n")
        self.assertTrue(self.call("repos", {"project": ACME})[0])
        self.assertEqual(self.acme.requests, [])


class SearchTest(McpCase):
    def test_it_asks_the_read_set_and_names_each_hits_server(self):
        failed, found = self.call("search", {"query": "deploy", "project": ACME})
        self.assertFalse(failed, found)
        self.assertEqual(found["servers"], ["acme", "studio"])
        self.assertEqual({(hit["server"], hit["document_id"]) for hit in found["results"]}, {
            ("acme", "tester-learning-a1"), ("acme", "tester-learning-a2"), ("studio", "tester-learning-s1"),
        })
        self.assertEqual(found["unavailable"], [])
        # acme got its read token, studio (auth off) none.
        self.assertEqual(self.acme.requests[-1]["headers"]["Authorization"], "Bearer am_acme_read")
        self.assertNotIn("Authorization", self.studio.requests[-1]["headers"])

    def test_one_embedder_merges_by_score_and_two_interleave_by_rank(self):
        # Stub scores: 1 / (1 + where the word is). "the deploy ..." scores 0.25, "the frontend caches the deploy" lower.
        self.acme.embedder = self.studio.embedder = {"collection": "memories-same"}
        hits = self.call("search", {"query": "deploy", "project": ACME})[1]["results"]
        scores = [hit["score"] for hit in hits]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.studio.embedder = {"collection": "memories-other"}
        tools = mcp_local.Tools({"HOME": str(self.home)}, str(self.home), self.git_remote)
        hits = tools.search({"query": "deploy", "project": ACME})["results"]
        self.assertEqual([hit["server"] for hit in hits], ["acme", "studio", "acme"], "each server's best in turn")

    def test_a_server_down_is_listed_and_the_others_still_answer(self):
        self.studio.close()
        failed, found = self.call("search", {"query": "deploy", "project": ACME})
        self.assertFalse(failed, found)
        self.assertEqual({hit["server"] for hit in found["results"]}, {"acme"})
        self.assertEqual([entry["server"] for entry in found["unavailable"]], ["studio"])
        self.assertIn("did not answer", found["unavailable"][0]["error"])

    def test_a_missing_read_token_says_how_to_get_one(self):
        self.write_read_tokens({})
        failed, found = self.call("search", {"query": "deploy", "project": ACME})
        self.assertFalse(failed)
        (entry,) = found["unavailable"]
        self.assertEqual(entry["server"], "acme")
        self.assertIn("agent-memory connect --editor", entry["fix"])

    def test_a_server_older_than_the_search_route_says_to_upgrade_it(self):
        # A server from before 0.3.0 answers 404 to /v1/search and /v1/repos; list and get still work.
        for path in ("/v1/search", "/v1/repos"):
            self.studio.fail_path[path] = (404, {"error": "Not Found"})
        failed, found = self.call("search", {"query": "deploy", "project": ACME})
        self.assertFalse(failed, found)
        (entry,) = found["unavailable"]
        self.assertEqual(entry["server"], "studio")
        self.assertIn("agent-memory setup", entry["fix"])
        self.assertIn("older than this CLI", entry["fix"])
        failed, found = self.call("repos", {"project": ACME})
        self.assertFalse(failed, found)
        self.assertIn("older than this CLI", found["unavailable"][0]["fix"])
        self.acme.close()
        failed, said = self.call("search", {"query": "deploy", "project": ACME})
        self.assertTrue(failed)
        self.assertIn("Upgrade the server", said)

    def test_every_server_failing_is_an_error(self):
        self.acme.close()
        self.studio.close()
        failed, said = self.call("search", {"query": "deploy", "project": ACME})
        self.assertTrue(failed)
        self.assertIn("no server could search", said)

    def test_bad_arguments_are_errors(self):
        for arguments, said in (
            ({"project": ACME}, "query is blank"),
            ({"query": "x", "project": ACME, "limit": "many"}, "whole number"),
            ({"query": "x", "project": ACME, "repo": ["x"]}, "repo must be a string"),
        ):
            with self.subTest(arguments=arguments):
                failed, text = self.call("search", arguments)
                self.assertTrue(failed)
                self.assertIn(said, text)

    def test_a_supersede_moves_only_within_its_own_server(self):
        # The same ids on both servers: studio's supersede must not move acme's hit.
        self.acme.rows = {"x-learning-old": row("x-learning-old", ACME, "deploy old", "2026-11-01T00:00:00+00:00")}
        self.studio.rows = {
            "x-learning-old": row("x-learning-old", STUDIO, "deploy deploy old", "2026-11-01T00:00:00+00:00", superseded_by="x-learning-new"),
            "x-learning-new": row("x-learning-new", STUDIO, "the deploy new", "2026-11-02T00:00:00+00:00"),
        }
        self.acme.embedder = self.studio.embedder = {"collection": "memories-same"}
        hits = self.call("search", {"query": "deploy", "project": ACME})[1]["results"]
        order = [(hit["server"], hit["document_id"]) for hit in hits]
        self.assertLess(order.index(("studio", "x-learning-new")), order.index(("studio", "x-learning-old")))
        self.assertEqual(order[0], ("acme", "x-learning-old"), "acme's hit keeps its place")


class GetListReposTest(McpCase):
    def test_get_asks_home_first_then_the_rest_or_the_server_named(self):
        failed, found = self.call("get", {"document_id": "tester-learning-s1", "project": ACME})
        self.assertFalse(failed, found)
        self.assertEqual((found["server"], found["text"]), ("studio", "the frontend caches the deploy token"))
        failed, found = self.call("get", {"document_id": "tester-learning-a1", "server": "acme"})
        self.assertEqual(found["server"], "acme")
        self.assertIn("no approved memory nope on acme, studio", self.call("get", {"document_id": "nope", "project": ACME})[1])
        # Home down: the answer says it wasn't asked, rather than that the memory doesn't exist.
        self.acme.close()
        said = self.call("get", {"document_id": "tester-learning-a1", "project": ACME})[1]
        self.assertIn("no approved memory tester-learning-a1 on studio; not asked, so it may be there: acme:", said)
        self.assertEqual(self.call("get", {"document_id": "tester-learning-s1", "project": ACME})[1]["server"], "studio")
        self.assertIn("no server named 'web'", self.call("get", {"document_id": "x", "server": "web"})[1])

    def test_list_merges_newest_first_and_pages_across_servers(self):
        failed, found = self.call("list", {"project": ACME, "limit": 3})
        self.assertFalse(failed, found)
        self.assertEqual(
            [(row["server"], row["document_id"]) for row in found["memories"]],
            [("studio", "tester-learning-s1"), ("acme", "tester-learning-a1"), ("studio", "tester-learning-s2")],
        )
        self.assertEqual((found["limit"], found["offset"], found["next_offset"]), (3, 0, 3))
        found = self.call("list", {"project": ACME, "limit": 3, "offset": 3})[1]
        self.assertEqual([row["document_id"] for row in found["memories"]], ["tester-learning-a2"])
        self.assertIsNone(found["next_offset"])
        self.assertIn("at most 2000", self.call("list", {"project": ACME, "offset": 1990, "limit": 20})[1])

    def test_repos_lists_each_server_and_its_repos(self):
        found = self.call("repos", {"project": ACME})[1]
        self.assertEqual(
            [(server["server"], [entry["repo"] for entry in server["repos"]]) for server in found["servers"]],
            [("acme", [ACME]), ("studio", [STUDIO])],
        )


class CommandTest(McpCase):
    def test_a_subfolder_takes_its_repo_roots_override(self):
        (self.config / "servers.toml").write_text(
            f"[servers.acme]\nurl = '{self.acme.url}'\n[servers.studio]\nurl = '{self.studio.url}'\n"
            "[[routes]]\nrepo = 'github.com/acme/private-override'\nhome = 'studio'\n[[routes]]\nrepo = '*'\nhome = 'acme'\n"
        )
        clone = Path(self.tmp.name) / "clone"
        (clone / "src").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(clone)], check=True)
        subprocess.run(["git", "-C", str(clone), "remote", "add", "origin", "https://github.com/acme/api.git"], check=True)
        (clone / ".agent-memory.toml").write_text('repo = "github.com/acme/private-override"\n')
        env = dict(os.environ, HOME=str(self.home), AGENT_MEMORY_DIR=str(Path(self.tmp.name) / "state"))
        env.pop("CLAUDE_PROJECT_DIR", None)
        line = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "repos", "arguments": {"project": str(clone / "src")}}}
        done = subprocess.run(
            [sys.executable, str(SCRIPTS / "agent_memory.py"), "mcp"], input=json.dumps(line) + "\n",
            env=env, cwd=str(clone / "src"), capture_output=True, text=True, timeout=60,
        )
        found = json.loads(json.loads(done.stdout)["result"]["content"][0]["text"])
        self.assertEqual(found["project"], "github.com/acme/private-override")
        self.assertEqual([server["server"] for server in found["servers"]], ["studio"])

    def test_the_command_speaks_only_json_on_stdout_and_moves_no_state(self):
        state = Path(self.tmp.name) / "never-made"
        env = dict(os.environ, HOME=str(self.home), AGENT_MEMORY_DIR=str(state), PATH="/usr/bin:/bin")
        env.pop("CLAUDE_PROJECT_DIR", None)
        lines = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search", "arguments": {"query": "deploy", "project": ACME}}},
        ]
        done = subprocess.run(
            [sys.executable, str(SCRIPTS / "agent_memory.py"), "mcp"],
            input="".join(json.dumps(line) + "\n" for line in lines),
            env=env,
            cwd=str(self.home),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        answers = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual([answer["id"] for answer in answers], [1, 2])
        self.assertFalse(answers[1]["result"]["isError"], answers[1])
        self.assertFalse(state.exists(), "mcp doesn't run the state move every other command runs")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""connect --editor and uninstall: MCP entries in Claude Code, Cursor and Codex.

Standard library only. Every test has a temporary HOME, so the real
~/.claude.json, ~/.cursor, ~/.codex and Pi are never read or written. A stub
server on 127.0.0.1 (stub_server.py) plays the agent-memory server and mints
the editor tokens.
"""

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import agent_memory
import editors
import server_client
from stub_server import StubServer

WRITE_TOKEN = "am_laptop_write"
OTHER_TOKEN = "am_other_write"

CLAUDE_BEFORE = {
    "numStartups": 12,
    "oauthAccount": {"emailAddress": "someone@example.invalid"},
    "mcpServers": {"notes": {"type": "stdio", "command": "notes-mcp", "args": []}},
    "projects": {"/work/app": {"mcpServers": {"local-only": {"type": "http", "url": "http://localhost:9/mcp"}}}},
}
CURSOR_BEFORE = {"mcpServers": {"github": {"url": "https://api.example.invalid/mcp", "headers": {"X-Key": "keep"}}}}
CODEX_BEFORE = """# my Codex settings
model = "gpt-5"

[mcp_servers.docs]
command = "docs-mcp"
args = ["--fast"]

[mcp_servers.docs.env]
DOCS_HOME = "/tmp/docs"

[profiles.work]
model = "o3"
"""


def mode_bits(path):
    return stat.S_IMODE(path.stat().st_mode)


class Case(unittest.TestCase):
    token = WRITE_TOKEN

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.config = self.home / ".config" / "agent-memory"
        self.config.mkdir(parents=True)
        for patcher in (
            mock.patch.dict(os.environ, {"HOME": str(self.home), "AGENT_MEMORY_DIR": str(Path(self.tmp.name) / "state")}),
            mock.patch.object(agent_memory, "HOME", self.home),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.server = self.stub(token=self.token)
        server_client.write_config(self.server.url, self.token, "shared")

    def stub(self, **kwargs):
        server = StubServer(**kwargs)
        self.addCleanup(server.close)
        return server

    def run_cli(self, *argv, tty_answer=None):
        """Run agent-memory in-process. Returns (exit code, stdout)."""
        args = agent_memory.build_parser().parse_args(list(argv))
        out = io.StringIO()
        patches = [contextlib.redirect_stdout(out)]
        if tty_answer is not None:
            patches += [mock.patch("sys.stdin.isatty", return_value=True), mock.patch("builtins.input", return_value=tty_answer)]
        code = 0
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            try:
                result = args.func(args)
                code = 0 if result is None else result
            except SystemExit as error:
                code = error.code
                if isinstance(code, str):
                    out.write(code + "\n")
                    code = 1
        return code, out.getvalue()

    def seed(self):
        (self.home / ".claude.json").write_text(json.dumps(CLAUDE_BEFORE, indent=2), encoding="utf-8")
        (self.home / ".cursor").mkdir()
        (self.home / ".cursor" / "mcp.json").write_text(json.dumps(CURSOR_BEFORE), encoding="utf-8")
        (self.home / ".codex").mkdir()
        (self.home / ".codex" / "config.toml").write_text(CODEX_BEFORE, encoding="utf-8")

    def claude(self):
        return json.loads((self.home / ".claude.json").read_text(encoding="utf-8"))

    def cursor(self):
        return json.loads((self.home / ".cursor" / "mcp.json").read_text(encoding="utf-8"))

    def codex_text(self):
        return (self.home / ".codex" / "config.toml").read_text(encoding="utf-8")

    def codex(self):
        return tomllib.loads(self.codex_text())

    def files(self):
        """Every file under HOME with its bytes, for 'nothing was written'."""
        return {
            str(path.relative_to(self.home)): path.read_bytes()
            for path in sorted(self.home.rglob("*"))
            if path.is_file()
        }

    def tokens_in_files(self):
        found = []
        for servers in (self.claude()["mcpServers"], self.cursor()["mcpServers"]):
            for name, value in servers.items():
                if name.startswith("agent-memory") and value.get("headers"):
                    found.append(value["headers"]["Authorization"])
        for name, value in self.codex().get("mcp_servers", {}).items():
            if name.startswith("agent-memory") and value.get("http_headers"):
                found.append(value["http_headers"]["Authorization"])
        return found


def stdio(command):
    return {"command": command, "args": ["mcp"]}


class Base(Case):
    def command(self):
        return str(agent_memory.hook_bin())

    def read_tokens(self):
        path = self.config / "read-tokens.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def old_http_entries(self):
        """What the earlier connect --editor wrote: an HTTP entry per server, with a token minted per editor."""
        other = self.stub(token=OTHER_TOKEN)
        server_client.write_config(self.server.url, WRITE_TOKEN, "per-repo")
        server_client.map_repo("github.com/acme/api", other.url, OTHER_TOKEN)
        (self.home / ".cursor").mkdir(exist_ok=True)
        entries = {
            "agent-memory": {"url": self.server.url + "/mcp", "headers": {"Authorization": "Bearer am_old_default"}},
            "agent-memory-127-0-0-1": {"url": other.url + "/mcp", "headers": {"Authorization": "Bearer am_old_other"}},
        }
        (self.home / ".cursor" / "mcp.json").write_text(json.dumps({"mcpServers": {**CURSOR_BEFORE["mcpServers"], **entries}}))
        editors.write_record({"cursor": {
            "agent-memory": {"url": self.server.url + "/mcp", "token_id": "t_old1"},
            "agent-memory-127-0-0-1": {"url": other.url + "/mcp", "token_id": "t_old2"},
        }})
        return other


class MergeTest(Base):
    def test_it_writes_one_stdio_entry_without_touching_other_servers(self):
        self.seed()
        code, out = self.run_cli("connect", "--editor", "claude-code,cursor,codex", "--yes")
        self.assertEqual(code, 0, out)
        command = self.command()
        claude = self.claude()
        self.assertEqual({key: value for key, value in claude.items() if key != "mcpServers"},
                         {key: value for key, value in CLAUDE_BEFORE.items() if key != "mcpServers"})
        self.assertEqual(claude["mcpServers"]["notes"], CLAUDE_BEFORE["mcpServers"]["notes"])
        self.assertEqual(claude["mcpServers"]["agent-memory"], {"type": "stdio", **stdio(command)})
        cursor = self.cursor()
        self.assertEqual(cursor["mcpServers"]["github"], CURSOR_BEFORE["mcpServers"]["github"])
        self.assertEqual(cursor["mcpServers"]["agent-memory"], stdio(command))
        text = self.codex_text()
        self.assertTrue(text.startswith(CODEX_BEFORE.rstrip("\n")), text)
        codex = self.codex()
        before = tomllib.loads(CODEX_BEFORE)
        self.assertEqual((codex["mcp_servers"]["docs"], codex["profiles"]), (before["mcp_servers"]["docs"], before["profiles"]))
        self.assertEqual(codex["mcp_servers"]["agent-memory"], stdio(command), "no cwd: Codex starts it in the thread's folder")
        self.assertEqual(self.tokens_in_files(), [], "an editor file holds no token")
        # One read token for the server, shared by every editor, in read-tokens.json.
        self.assertEqual([body["label"] for body in self.server.posts("/v1/tokens")], ["agent-memory-mcp"])
        held = self.read_tokens()[self.server.url]
        self.assertEqual((held["token"], held["token_id"], held["minted"]), ("am_child1_agent-memory-mcp", "t_child1", True))
        self.assertEqual(mode_bits(self.config / "read-tokens.json"), 0o600)
        # agent-memory mcp reads servers.toml only, so the old server file moved first.
        self.assertIn("moved the CLI's config into", out)
        self.assertTrue((self.config / "servers.toml").exists())

    def test_new_files_are_created(self):
        code, out = self.run_cli("connect", "--editor", "cursor,codex", "--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(list(self.cursor()["mcpServers"]), ["agent-memory"])
        self.assertEqual(list(self.codex()["mcp_servers"]), ["agent-memory"])
        self.assertFalse((self.home / ".claude.json").exists())

    def test_running_it_again_keeps_the_read_token_and_one_entry(self):
        self.seed()
        self.assertEqual(self.run_cli("connect", "--editor", "cursor,codex", "--yes")[0], 0)
        first = self.read_tokens()
        code, out = self.run_cli("connect", "--editor", "cursor,codex", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("keeps its read token", out)
        self.assertEqual(self.read_tokens(), first)
        self.assertEqual(len(self.server.posts("/v1/tokens")), 1)
        self.assertEqual(sorted(self.cursor()["mcpServers"]), ["agent-memory", "github"])
        self.assertEqual(self.codex_text().count("[mcp_servers.agent-memory]"), 1)

    def test_a_revoked_read_token_is_minted_again(self):
        self.assertEqual(self.run_cli("connect", "--editor", "cursor", "--yes")[0], 0)
        self.server.revoked.append(self.read_tokens()[self.server.url]["token"])
        code, out = self.run_cli("connect", "--editor", "cursor", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("a new read-only token, label agent-memory-mcp", out)
        self.assertEqual(len(self.server.posts("/v1/tokens")), 2)

    def test_a_codex_entry_it_cant_edit_is_refused_and_nothing_is_written(self):
        self.seed()
        path = self.home / ".codex" / "config.toml"
        path.write_text(CODEX_BEFORE + '\n[mcp_servers]\nagent-memory = { url = "http://elsewhere/mcp" }\n', encoding="utf-8")
        before = self.files()
        code, out = self.run_cli("connect", "--editor", "cursor,codex", "--yes")
        self.assertNotEqual(code, 0)
        self.assertIn("can't edit", out)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.server.posts("/v1/tokens"), [])

    def test_comments_after_its_table_are_kept(self):
        path = self.home / ".codex" / "config.toml"
        self.assertEqual(self.run_cli("connect", "--editor", "codex", "--yes")[0], 0)
        middle = "# ---- work laptop ----\n# [profiles.old]\n# model = \"o1\"\n\n[profiles.work]\nmodel = \"o3\"\n"
        tail = "\n# disabled for now:\n# [mcp_servers.foo]\n# command = \"foo\"\n"
        path.write_text(path.read_text(encoding="utf-8") + "\n" + middle + tail, encoding="utf-8")
        self.assertEqual(self.run_cli("connect", "--editor", "codex", "--yes")[0], 0)
        self.assertIn(middle, self.codex_text())
        self.assertEqual(self.run_cli("uninstall")[0], 0)
        text = self.codex_text()
        self.assertIn(middle, text)
        self.assertIn(tail.strip("\n"), text)
        self.assertNotIn("[mcp_servers.agent-memory]", text)

    def test_broken_json_is_refused_before_anything_is_minted(self):
        (self.home / ".cursor").mkdir()
        (self.home / ".cursor" / "mcp.json").write_text("{not json", encoding="utf-8")
        code, out = self.run_cli("connect", "--editor", "claude-code,cursor", "--yes")
        self.assertNotEqual(code, 0)
        self.assertIn("not valid JSON", out)
        self.assertEqual(self.server.posts("/v1/tokens"), [])
        self.assertFalse((self.home / ".claude.json").exists())


class ReplaceHttpTest(Base):
    def test_the_old_http_entries_give_way_and_their_tokens_are_named_for_revoking(self):
        other = self.old_http_entries()
        code, out = self.run_cli("connect", "--editor", "cursor", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("agent-memory-127-0-0-1: removed, agent-memory mcp asks its server", out)
        servers = self.cursor()["mcpServers"]
        self.assertEqual(sorted(servers), ["agent-memory", "github"])
        self.assertEqual(servers["agent-memory"], stdio(self.command()))
        self.assertIn(f"on {self.server.url}: agent-memory-server token revoke t_old1", out)
        self.assertIn(f"on {other.url}: agent-memory-server token revoke t_old2", out)
        self.assertEqual(editors.read_record()["cursor"], {"agent-memory": stdio(self.command())})
        # Both servers got a read token for agent-memory mcp.
        self.assertEqual(sorted(self.read_tokens()), sorted([self.server.url, other.url]))

    def test_a_server_with_an_old_entry_that_doesnt_answer_writes_no_editor_file(self):
        other = self.old_http_entries()
        before = self.files()
        other.close()
        code, out = self.run_cli("connect", "--editor", "cursor", "--yes")
        self.assertNotEqual(code, 0)
        self.assertIn("no editor file was written", out)
        self.assertEqual(self.files(), before)

    def test_a_mint_that_fails_after_the_yes_writes_no_editor_file_and_keeps_the_others(self):
        other = self.old_http_entries()
        other.fail_path["/v1/tokens"] = (500, {"error": "boom"})
        before = self.cursor()
        code, out = self.run_cli("connect", "--editor", "cursor", "--yes")
        self.assertEqual(code, 1, out)
        self.assertIn("minting its read token failed", out)
        self.assertEqual(self.cursor(), before, "the old entries keep working")
        self.assertEqual(list(self.read_tokens()), [self.server.url], "the token that worked is saved")


class SkipTest(Base):
    """A server it can't have a token for, and whose old entry nothing would remove, doesn't hold up the others."""

    def other_server(self, **kwargs):
        other = self.stub(**kwargs)
        server_client.write_config(self.server.url, WRITE_TOKEN, "per-repo")
        server_client.map_repo("github.com/acme/api", other.url, kwargs.get("token"))
        return other

    def test_a_stopped_server_is_skipped_and_the_entry_is_written(self):
        # A second local stack with auth off, stopped: setup --name for a third one runs this.
        other = self.other_server(token=None)
        other.close()
        code, out = self.run_cli("connect", "--editor", "cursor", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn(f"({other.url}): skipped:", out)
        self.assertIn("shows a skipped server as unavailable", out)
        self.assertEqual(self.cursor()["mcpServers"]["agent-memory"], stdio(self.command()))
        self.assertEqual(list(self.read_tokens()), [self.server.url])

    def test_a_mint_that_fails_after_the_yes_skips_that_server(self):
        other = self.other_server(token=OTHER_TOKEN)
        other.fail_path["/v1/tokens"] = (500, {"error": "boom"})
        code, out = self.run_cli("connect", "--editor", "cursor", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn(f"({other.url}): skipped: minting its read token failed", out)
        self.assertEqual(self.cursor()["mcpServers"]["agent-memory"], stdio(self.command()))
        self.assertEqual(list(self.read_tokens()), [self.server.url])


class PrintTest(Base):
    def test_print_saves_read_tokens_and_writes_no_editor_file(self):
        self.seed()
        before = {name: data for name, data in self.files().items() if not name.startswith(".config")}
        code, out = self.run_cli("connect", "--editor", "claude-code,cursor,codex", "--print")
        self.assertEqual(code, 0, out)
        self.assertIn(f"claude mcp add --transport stdio --scope user agent-memory -- {self.command()} mcp", out)
        self.assertIn('"args": ["mcp"]', out)
        self.assertIn("[mcp_servers.agent-memory]", out)
        self.assertEqual({name: data for name, data in self.files().items() if not name.startswith(".config")}, before)
        self.assertIn(self.server.url, self.read_tokens())
        self.assertNotIn("am_child", out, "no token is printed")

    def test_print_writes_servers_toml_from_the_old_files(self):
        # setUp leaves only the old server file, and agent-memory mcp reads servers.toml alone.
        import mcp_local

        self.assertFalse(server_client.routes_path().exists())
        code, out = self.run_cli("connect", "--editor", "cursor", "--print")
        self.assertEqual(code, 0, out)
        self.assertEqual(list(mcp_local.read_routing().servers.values()), [self.server.url])
        self.assertIn(f"a new read-only token, label {agent_memory.MCP_LABEL}", out, "it says which servers get a token")

    def test_the_printed_claude_command_quotes_a_folder_with_a_space(self):
        command = Path("/Users/some one/.local/bin/agent-memory")
        with mock.patch.object(agent_memory, "hook_bin", return_value=command):
            code, out = self.run_cli("connect", "--editor", "claude-code", "--print")
        self.assertEqual(code, 0, out)
        self.assertIn("-- '/Users/some one/.local/bin/agent-memory' mcp", out)

    def test_no_answer_without_a_terminal_writes_and_mints_nothing(self):
        before = self.files()
        code, out = self.run_cli("connect", "--editor", "cursor")
        self.assertNotEqual(code, 0)
        self.assertIn("re-run in a terminal", out)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.server.posts("/v1/tokens"), [])

    def test_a_no_at_the_prompt_writes_and_mints_nothing(self):
        before = self.files()
        code, out = self.run_cli("connect", "--editor", "cursor", tty_answer="n")
        self.assertEqual(code, 0)
        self.assertIn("no token was minted", out)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.server.posts("/v1/tokens"), [])

    def test_a_yes_at_the_prompt_writes(self):
        self.assertEqual(self.run_cli("connect", "--editor", "cursor", tty_answer="y")[0], 0)
        self.assertEqual(self.cursor()["mcpServers"]["agent-memory"], stdio(self.command()))

    def test_pi_gets_no_entry(self):
        code, out = self.run_cli("connect", "--editor", "pi", "--yes")
        self.assertEqual(code, 0)
        self.assertIn("Pi gets no MCP registration", out)

    def test_unknown_editor_and_mixed_flags_are_refused(self):
        self.assertNotEqual(self.run_cli("connect", "--editor", "vim")[0], 0)
        code, out = self.run_cli("connect", "--editor", "cursor", "--url", "http://x.test")
        self.assertIn("run connect --url on its own first", out)


class TokenTest(Base):
    def test_the_read_token_is_never_the_write_token(self):
        self.assertEqual(self.run_cli("connect", "--editor", "cursor", "--yes")[0], 0)
        self.assertNotEqual(self.read_tokens()[self.server.url]["token"], WRITE_TOKEN)

    def test_a_server_that_hands_back_the_write_token_is_refused(self):
        with mock.patch.object(server_client.Client, "mint_token", return_value={"id": "t_x", "token": WRITE_TOKEN}):
            code, out = self.run_cli("connect", "--editor", "cursor", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("never holds", out)
        self.assertFalse((self.config / "read-tokens.json").exists())
        self.assertEqual(self.cursor()["mcpServers"]["agent-memory"], stdio(self.command()), "the entry holds no token")

    def test_a_token_that_cant_read_is_skipped_before_anything_is_minted(self):
        self.server.scopes = ["write"]
        code, out = self.run_cli("connect", "--editor", "cursor", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("skipped: its token can't read", out)
        self.assertEqual(self.server.posts("/v1/tokens"), [])
        self.assertFalse((self.config / "read-tokens.json").exists())

    def test_a_read_and_admin_token_is_never_stored(self):
        # migrate's token can't write a memory, but admin writes through /v1/admin/import.
        self.server.scopes = ["read", "admin"]
        code, out = self.run_cli("connect", "--editor", "cursor", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("skipped: your token for it has admin, read", out)
        self.assertNotIn("can only read", out)
        self.assertFalse((self.config / "read-tokens.json").exists())
        self.assertEqual(self.server.posts("/v1/tokens"), [])

    def test_a_stored_token_follows_the_clis_after_a_rotation(self):
        self.server.scopes = ["read"]
        self.assertEqual(self.run_cli("connect", "--editor", "cursor", "--yes")[0], 0)
        # connect swaps the CLI's token. The old one still answers until its owner revokes it.
        self.server.children["before"] = WRITE_TOKEN
        self.server.token = "am_rotated"
        server_client.save_token(self.server.url, "am_rotated")
        code, out = self.run_cli("connect", "--editor", "cursor", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("your token for it can only read", out)
        self.assertEqual(self.read_tokens()[self.server.url], {"token": "am_rotated", "token_id": None, "minted": False})

    def test_a_read_only_token_is_stored_as_it_is_and_never_revoked(self):
        # Another owner's server, where your token can only read.
        self.server.scopes = ["read"]
        code, out = self.run_cli("connect", "--editor", "cursor", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("your token for it can only read", out)
        self.assertEqual(self.read_tokens()[self.server.url], {"token": WRITE_TOKEN, "token_id": None, "minted": False})
        self.assertEqual(self.server.posts("/v1/tokens"), [])
        code, out = self.run_cli("uninstall")
        self.assertNotIn("token revoke", out)


class AuthOffTest(Base):
    token = None

    def test_auth_off_needs_no_read_token(self):
        code, out = self.run_cli("connect", "--editor", "cursor", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("auth is off, so it needs no token", out)
        self.assertFalse((self.config / "read-tokens.json").exists())
        self.assertEqual(self.cursor()["mcpServers"]["agent-memory"], stdio(self.command()))


class UninstallTest(Base):
    def test_uninstall_removes_its_entry_and_read_tokens(self):
        self.seed()
        self.assertEqual(self.run_cli("connect", "--editor", "claude-code,cursor,codex", "--yes")[0], 0)
        cursor = self.cursor()
        cursor["mcpServers"]["later"] = {"url": "https://later.example.invalid/mcp"}
        (self.home / ".cursor" / "mcp.json").write_text(json.dumps(cursor), encoding="utf-8")
        code, out = self.run_cli("uninstall")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.claude(), CLAUDE_BEFORE)
        self.assertEqual(self.cursor(), {"mcpServers": {**CURSOR_BEFORE["mcpServers"], "later": {"url": "https://later.example.invalid/mcp"}}})
        self.assertEqual(self.codex_text().rstrip("\n"), CODEX_BEFORE.rstrip("\n"))
        self.assertFalse(editors.record_path().exists())
        self.assertFalse((self.config / "read-tokens.json").exists())
        self.assertIn(f"on {self.server.url}: agent-memory-server token revoke t_child1", out)

    def test_an_entry_changed_by_hand_is_kept(self):
        self.assertEqual(self.run_cli("connect", "--editor", "cursor,codex", "--yes")[0], 0)
        cursor = self.cursor()
        cursor["mcpServers"]["agent-memory"]["command"] = "/opt/mine/agent-memory"
        (self.home / ".cursor" / "mcp.json").write_text(json.dumps(cursor), encoding="utf-8")
        self.assertEqual(self.run_cli("uninstall")[0], 0)
        self.assertEqual(self.cursor()["mcpServers"]["agent-memory"]["command"], "/opt/mine/agent-memory")
        self.assertNotIn("agent-memory", self.codex().get("mcp_servers", {}))

    def test_uninstall_with_nothing_recorded_touches_no_editor_file(self):
        self.seed()
        before = self.files()
        self.assertEqual(self.run_cli("uninstall")[0], 0)
        self.assertEqual(self.files(), before)


class RepointTest(Base):
    def test_install_points_the_stdio_entries_at_a_moved_command(self):
        self.seed()
        self.assertEqual(self.run_cli("connect", "--editor", "claude-code,cursor,codex", "--yes")[0], 0)
        moved = "/opt/homebrew/bin/agent-memory"
        done, failed = editors.repoint_stdio(self.home, moved)
        self.assertEqual(failed, [])
        self.assertEqual(sorted(tool for tool, _path, _names in done), ["claude-code", "codex", "cursor"])
        self.assertEqual(self.cursor()["mcpServers"]["agent-memory"], stdio(moved))
        self.assertEqual(self.codex()["mcp_servers"]["agent-memory"], stdio(moved))
        self.assertEqual(self.claude()["mcpServers"]["agent-memory"]["command"], moved)
        self.assertEqual(editors.read_record()["cursor"]["agent-memory"], stdio(moved))
        self.assertEqual(editors.repoint_stdio(self.home, moved), ([], []), "nothing left to move")

    def test_an_entry_changed_by_hand_isnt_repointed(self):
        self.assertEqual(self.run_cli("connect", "--editor", "cursor", "--yes")[0], 0)
        cursor = self.cursor()
        cursor["mcpServers"]["agent-memory"]["args"] = ["mcp", "--verbose"]
        (self.home / ".cursor" / "mcp.json").write_text(json.dumps(cursor), encoding="utf-8")
        self.assertEqual(editors.repoint_stdio(self.home, "/elsewhere/agent-memory"), ([], []))

    def break_codex(self):
        self.seed()
        self.assertEqual(self.run_cli("connect", "--editor", "claude-code,cursor,codex", "--yes")[0], 0)
        (self.home / ".codex" / "config.toml").write_text("this is [not toml\n", encoding="utf-8")

    def test_a_file_that_fails_leaves_the_others_moved_and_recorded(self):
        self.break_codex()
        moved = "/opt/homebrew/bin/agent-memory"
        done, failed = editors.repoint_stdio(self.home, moved)
        self.assertEqual(sorted(tool for tool, _path, _names in done), ["claude-code", "cursor"])
        self.assertEqual([tool for tool, _error in failed], ["codex"])
        record = editors.read_record()
        self.assertEqual(record["claude-code"]["agent-memory"], stdio(moved))
        self.assertEqual(record["codex"]["agent-memory"], stdio(self.command()), "codex's entry didn't move, and its record says so")
        self.assertEqual(editors.ours("claude-code", self.home, record), ["agent-memory"], "uninstall still owns the moved entry")

    def test_install_names_the_entries_it_moves_and_the_file_it_couldnt(self):
        self.break_codex()
        moved = Path("/opt/homebrew/bin/agent-memory")
        with mock.patch.object(agent_memory, "hook_bin", return_value=moved), mock.patch.object(
            agent_memory, "present_tools", return_value=["cursor"]
        ):
            code, out = self.run_cli("install", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn(f"The MCP entry agent-memory that connect --editor wrote in ~/.cursor/mcp.json runs {moved} too.", out)
        self.assertIn("pointed the MCP entry agent-memory in cursor", out)
        self.assertIn("the MCP entry in codex was left as it was", out)
        self.assertEqual(self.cursor()["mcpServers"]["agent-memory"], stdio(str(moved)))

    def test_install_doesnt_mention_an_entry_it_never_wrote(self):
        with mock.patch.object(agent_memory, "present_tools", return_value=["cursor"]):
            code, out = self.run_cli("install", "--yes")
        self.assertEqual(code, 0, out)
        self.assertNotIn("MCP entry", out)


class CommandTest(Base):
    def test_a_command_outside_the_bmp_is_written_as_valid_toml(self):
        command = Path("/Users/someone/\U0001f9e0/bin/agent-memory")
        self.seed()
        with mock.patch.object(agent_memory, "hook_bin", return_value=command):
            code, out = self.run_cli("connect", "--editor", "claude-code,cursor,codex", "--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.codex()["mcp_servers"]["agent-memory"], stdio(str(command)))
        self.assertEqual(self.claude()["mcpServers"]["agent-memory"]["command"], str(command))


class SymlinkTest(Base):
    def test_a_symlinked_file_stays_a_symlink(self):
        dotfiles = Path(self.tmp.name) / "dotfiles"
        dotfiles.mkdir()
        (dotfiles / "mcp.json").write_text(json.dumps(CURSOR_BEFORE), encoding="utf-8")
        (self.home / ".cursor").mkdir()
        (self.home / ".cursor" / "mcp.json").symlink_to(dotfiles / "mcp.json")
        self.assertEqual(self.run_cli("connect", "--editor", "cursor", "--yes")[0], 0)
        self.assertTrue((self.home / ".cursor" / "mcp.json").is_symlink())
        self.assertIn("agent-memory", json.loads((dotfiles / "mcp.json").read_text(encoding="utf-8"))["mcpServers"])


class NamesTest(unittest.TestCase):
    def test_names_for_hosts(self):
        names = editors.entry_names(
            ["http://127.0.0.1:8765", "https://memory.acme.internal", "http://127.0.0.1:9000", "https://memory.acme.internal/b"]
        )
        self.assertEqual(names["http://127.0.0.1:8765"], "agent-memory")
        self.assertEqual(len(set(names.values())), 4)


if __name__ == "__main__":
    unittest.main()

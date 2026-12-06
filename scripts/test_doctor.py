#!/usr/bin/env python3
"""Tests for the read-only `agent-memory doctor` diagnostic command."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import agent_memory  # noqa: E402
import editors  # noqa: E402
import outbox  # noqa: E402
import server_client  # noqa: E402


class DoctorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.store = self.root / "store"
        self.store.mkdir()
        self.config = self.root / "config"
        self.config.mkdir()
        env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "AGENT_MEMORY_DIR": str(self.store),
                "XDG_CONFIG_HOME": str(self.config),
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        home_patch = mock.patch.object(agent_memory.runtime, "HOME", self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)

    def run_doctor(self, *extra):
        parser = agent_memory.build_parser()
        args = parser.parse_args(["doctor", *extra])
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = args.func(args)
        return code, out.getvalue(), err.getvalue()

    def test_healthy_solo_setup_passes(self):
        server_client.add_default_server("http://127.0.0.1:8765")
        agent_memory.write_identity("personal", "solo", "miguel")
        fake_bin = self.root / "agent-memory"
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        agent_memory.write_claude(self.home, fake_bin)

        class FakeClient:
            def __init__(self, url, token=None, timeout=2.0):
                self.url = url

            def health(self):
                return {"status": "ok", "version": agent_memory.cli_version()}

            def whoami(self):
                return {"auth": "off"}

        with (
            mock.patch.object(server_client, "Client", FakeClient),
            mock.patch.object(agent_memory.editor_hooks, "present_tools", return_value=["claude-code"]),
            mock.patch.object(editors, "current_entries", return_value={editors.DEFAULT_NAME: {"command": str(fake_bin)}}),
        ):
            code, out, _ = self.run_doctor()
            self.assertEqual(code, 0, out)
            self.assertIn("All checks passed.", out)

            code_j, out_j, _ = self.run_doctor("--json")
            self.assertEqual(code_j, 0)
            data = json.loads(out_j)
            self.assertTrue(data["ok"])
            self.assertEqual(data["issues"], [])

    def test_auth_on_server_and_pi_only_pass_without_local_identity(self):
        server_client.add_default_server("https://memory.acme.test")
        fake_bin = self.root / "agent-memory"
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        agent_memory.write_pi(self.home, fake_bin)

        class AuthOnClient:
            def __init__(self, url, token=None, timeout=2.0):
                self.url = url

            def health(self):
                return {"status": "ok", "version": agent_memory.cli_version()}

            def whoami(self):
                return {"auth": "on", "person": "miguel"}

        with (
            mock.patch.object(server_client, "Client", AuthOnClient),
            mock.patch.object(agent_memory.editor_hooks, "present_tools", return_value=["pi"]),
        ):
            code, out, _ = self.run_doctor()
        self.assertEqual(code, 0, out)
        self.assertIn("MCP: n/a", out)

    def test_auth_failure_corrupt_editor_config_and_broken_hook_binary(self):
        server_client.add_default_server("https://memory.acme.test")
        # Hook points to a binary that no longer exists.
        agent_memory.write_claude(self.home, self.root / "deleted-agent-memory")

        class BadAuthClient:
            def __init__(self, url, token=None, timeout=2.0):
                self.url = url

            def health(self):
                return {"status": "ok", "version": agent_memory.cli_version()}

            def whoami(self):
                raise server_client.ServerError("GET", self.url + "/v1/whoami", 401, {"error": "revoked"})

        with (
            mock.patch.object(server_client, "Client", BadAuthClient),
            mock.patch.object(agent_memory.editor_hooks, "present_tools", return_value=["claude-code"]),
            mock.patch.object(editors, "current_entries", side_effect=editors.EditorError("bad json in ~/.claude.json")),
        ):
            code, out, _ = self.run_doctor()
        self.assertEqual(code, 1)
        self.assertIn("auth failed", out)
        self.assertNotIn("ok (v", out)
        self.assertIn("missing binary", out)
        self.assertIn("bad json in ~/.claude.json", out)

    def test_doctor_main_does_not_call_move_old_state(self):
        with (
            mock.patch.object(sys, "argv", ["agent-memory", "doctor"]),
            mock.patch.object(agent_memory.runtime, "move_old_state", side_effect=AssertionError("must stay read-only")),
            mock.patch.object(agent_memory.editor_hooks, "present_tools", return_value=[]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as ctx:
                agent_memory.main()
            self.assertEqual(ctx.exception.code, 1)

    def test_flags_missing_identity_hooks_mcp_and_failed_outbox(self):
        server_client.add_default_server("http://127.0.0.1:8765")
        # Create one failed outbox item.
        failed_dir = outbox.failed_root(self.store)
        failed_dir.mkdir(parents=True, exist_ok=True)
        (failed_dir / "item.json").write_text('{"op": "memory", "status": 409}\n', encoding="utf-8")

        class FakeClient:
            def __init__(self, url, token=None, timeout=2.0):
                self.url = url

            def health(self):
                return {"status": "ok", "version": "0.1.0"}

            def whoami(self):
                return {"auth": "off"}

        with (
            mock.patch.object(server_client, "Client", FakeClient),
            mock.patch.object(agent_memory.editor_hooks, "present_tools", return_value=["claude-code"]),
            mock.patch.object(editors, "current_entries", return_value={}),
        ):
            code, out, _ = self.run_doctor("--json")

        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        joined = "\n".join(data["issues"])
        self.assertIn("agent-memory identity", joined)
        self.assertIn("agent-memory install", joined)
        self.assertIn("agent-memory connect --editor claude-code", joined)
        self.assertIn("outbox/failed/", joined)
        self.assertIn("0.1.0", joined)
        # Strictly read-only: identity file was never created.
        self.assertFalse(agent_memory.identity_path().exists())

    def test_no_server_configured_exits_1_with_hint(self):
        with mock.patch.object(agent_memory.editor_hooks, "present_tools", return_value=[]):
            code, out, _ = self.run_doctor()
        self.assertEqual(code, 1)
        self.assertIn("agent-memory setup", out)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Tests for `agent-memory identity` and the solo identity prompt during `agent-memory setup`."""

import argparse
import contextlib
import io
import json
import os
import stat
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
import server_setup  # noqa: E402


class IdentityCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        env_patch = mock.patch.dict(os.environ, {"HOME": str(self.home), "USER": "Miguel Porcar"})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        home_patch = mock.patch.object(agent_memory.runtime, "HOME", self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)

    def run_cli(self, argv):
        parser = agent_memory.build_parser()
        args = parser.parse_args(argv)
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = args.func(args)
        return code, out.getvalue(), err.getvalue()

    def test_suggest_identity_slugifies_git_name_or_user(self):
        with mock.patch.object(agent_memory.runtime, "run", return_value="José García"):
            self.assertEqual(
                agent_memory.suggest_identity(),
                {"org": "personal", "team": "solo", "person": "jose-garcia"},
            )
        with mock.patch.object(agent_memory.runtime, "run", return_value=""):
            self.assertEqual(
                agent_memory.suggest_identity(),
                {"org": "personal", "team": "solo", "person": "miguel-porcar"},
            )
        # Non-ASCII-only git user.name falls back to $USER instead of "me".
        with mock.patch.object(agent_memory.runtime, "run", return_value="日本語"):
            self.assertEqual(
                agent_memory.suggest_identity(),
                {"org": "personal", "team": "solo", "person": "miguel-porcar"},
            )

    def test_show_empty_then_set_and_partial_update(self):
        with mock.patch.object(agent_memory.runtime, "run", return_value="Miguel"):
            code, out, _ = self.run_cli(["identity"])
        self.assertEqual(code, 0)
        self.assertIn("(not set)", out)
        self.assertIn("agent-memory identity --org personal --team solo --person miguel", out)

        code, out, _ = self.run_cli(["identity", "--org", "acme", "--team", "core", "--person", "miguel"])
        self.assertEqual(code, 0)
        self.assertIn("org=acme, team=core, person=miguel", out)
        path = agent_memory.identity_path()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

        # Partial update keeps the other fields intact.
        code, out, _ = self.run_cli(["identity", "--team", "platform", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertTrue(data["complete"])
        self.assertEqual((data["org"], data["team"], data["person"]), ("acme", "platform", "miguel"))

    def test_rejects_invalid_person_or_missing_fields(self):
        with self.assertRaises(SystemExit) as ctx:
            self.run_cli(["identity", "--org", "acme"])
        self.assertIn("required", str(ctx.exception))

        with self.assertRaises(SystemExit) as ctx:
            self.run_cli(["identity", "--org", "acme", "--team", "core", "--person", "bad/name"])
        self.assertIn("single path segment", str(ctx.exception))


class SetupIdentityOfferTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        home_patch = mock.patch.object(agent_memory.runtime, "HOME", self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)

    def _deps(self, *, interactive=True, answers=()):
        it = iter(answers)
        lines = []
        deps = server_setup.Deps(
            version="0.4.0",
            interactive=lambda: interactive,
            ask=lambda _prompt: next(it),
            read_identity=agent_memory.read_identity,
            write_identity=agent_memory.write_identity,
            suggest_identity=lambda: {"org": "personal", "team": "solo", "person": "miguel"},
            out=lambda line="", file=None: lines.append(line),
        )
        return deps, lines

    def test_enter_saves_suggested_defaults(self):
        deps, lines = self._deps(interactive=True, answers=[""])
        server_setup.offer_identity(argparse.Namespace(no_input=False), deps)
        self.assertEqual(agent_memory.read_identity(), {"org": "personal", "team": "solo", "person": "miguel"})
        self.assertTrue(any("Saved local identity" in line for line in lines))

    def test_edit_prompts_for_custom_values(self):
        deps, _ = self._deps(interactive=True, answers=["edit", "roune", "eng", "m"])
        server_setup.offer_identity(argparse.Namespace(no_input=False), deps)
        self.assertEqual(agent_memory.read_identity(), {"org": "roune", "team": "eng", "person": "m"})

    def test_decline_and_no_input_leave_file_absent(self):
        deps, lines = self._deps(interactive=True, answers=["n"])
        server_setup.offer_identity(argparse.Namespace(no_input=False), deps)
        self.assertFalse(agent_memory.identity_path().exists())
        self.assertTrue(any("agent-memory identity" in line for line in lines))

        deps2, lines2 = self._deps(interactive=True, answers=[])
        server_setup.offer_identity(argparse.Namespace(no_input=True), deps2)
        self.assertFalse(agent_memory.identity_path().exists())
        self.assertTrue(any("agent-memory identity" in line for line in lines2))

    def test_complete_identity_is_untouched_without_prompting(self):
        agent_memory.write_identity("acme", "core", "dev")
        asked = []
        deps = server_setup.Deps(
            version="0.4.0",
            interactive=lambda: True,
            ask=lambda prompt: asked.append(prompt) or "",
            read_identity=agent_memory.read_identity,
            write_identity=agent_memory.write_identity,
            suggest_identity=lambda: {"org": "personal", "team": "solo", "person": "miguel"},
            out=lambda *a, **kw: None,
        )
        server_setup.offer_identity(argparse.Namespace(no_input=False), deps)
        self.assertEqual(asked, [])
        self.assertEqual(agent_memory.read_identity(), {"org": "acme", "team": "core", "person": "dev"})


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Tests for CLI inbox inspection, bulk prune, and batched delivery.reject_bundles."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import agent_memory  # noqa: E402
import outbox  # noqa: E402
import server_client  # noqa: E402


SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40


class DurationAndFilterTest(unittest.TestCase):
    def test_parse_duration(self):
        self.assertEqual(agent_memory.parse_duration("7d"), timedelta(days=7))
        self.assertEqual(agent_memory.parse_duration("24H"), timedelta(hours=24))
        for bad in ("", "0d", "-3d", "5m", "7days", "abc", "999999999999d"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    agent_memory.parse_duration(bad)

    def test_bundle_time_handles_calendar_overflow(self):
        self.assertIsNone(agent_memory.bundle_time({"ended_at": "0001-01-01T00:00:00+05:00"}))

    def test_filter_bundles(self):
        now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
        old_git = {
            "tool": "git",
            "session_id": "g1",
            "repo": "/tmp/alpha",
            "ended_at": "2026-11-20T12:00:00+00:00",
            "land": {"remote_repo": "github.com/acme/alpha"},
        }
        new_session = {
            "tool": "claude-code",
            "session_id": "s1",
            "repo": "/tmp/beta",
            "ended_at": "2026-12-06T10:00:00+00:00",
            "land": {"remote_repo": "github.com/acme/beta"},
            "hidden": {"label": "No files touched", "why": "none", "keep": "agent-memory keep s1"},
        }
        items = [old_git, new_session]
        self.assertEqual(
            [b["session_id"] for b in agent_memory.filter_bundles(items, older_than=timedelta(days=7), now=now)],
            ["g1"],
        )
        self.assertEqual(
            [b["session_id"] for b in agent_memory.filter_bundles(items, unlanded_only=True, now=now)],
            ["s1"],
        )
        self.assertEqual(
            [b["session_id"] for b in agent_memory.filter_bundles(items, tool="claude-code", now=now)],
            ["s1"],
        )
        self.assertEqual(
            [b["session_id"] for b in agent_memory.filter_bundles(items, repo_filter="acme/alpha", now=now)],
            ["g1"],
        )
        self.assertEqual(
            [b["session_id"] for b in agent_memory.filter_bundles(items, repo_filter="github.com/acme/*", now=now)],
            ["g1", "s1"],
        )
        self.assertEqual(
            [b["session_id"] for b in agent_memory.filter_bundles(items, repo_filter="beta", now=now)],
            ["s1"],
        )


class TriageCommandsTest(unittest.TestCase):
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

    def write_bundle(self, tool, session_id, *, ended_at, pinned=False, remote="github.com/acme/alpha", commits=None, draft_text="", msg=""):
        bundle = {
            "tool": tool,
            "session_id": session_id,
            "repo": str(self.root / "missing-repo"),
            "started_at": ended_at,
            "ended_at": ended_at,
            "pinned": pinned,
            "last_assistant_message": msg,
            "git": {"paths": []},
            "land": {"remote_repo": remote, "commits": commits or []},
        }
        if draft_text:
            bundle["draft"] = {"kind": "change" if commits else "learning", "domain": "code", "text": draft_text}
        folder = self.store / "inbox" / tool / session_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "bundle.json").write_text(json.dumps(bundle), encoding="utf-8")
        return bundle

    def run_cli(self, argv):
        parser = agent_memory.build_parser()
        args = parser.parse_args(argv)
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = args.func(args)
        return code, out.getvalue(), err.getvalue()

    def test_reject_bundles_batches_git_rejections_per_server_and_repo(self):
        server_client.add_default_server("http://127.0.0.1:8765")
        g1 = self.write_bundle(
            "git",
            "g1",
            ended_at="2026-11-01T00:00:00+00:00",
            pinned=True,
            commits=[{"sha": SHA_A, "subject": "first"}],
        )
        g2 = self.write_bundle(
            "git",
            "g2",
            ended_at="2026-11-02T00:00:00+00:00",
            pinned=True,
            commits=[{"sha": SHA_B, "subject": "second"}, {"sha": SHA_A, "subject": "dup"}],
        )
        s1 = self.write_bundle("claude-code", "s1", ended_at="2026-11-03T00:00:00+00:00", pinned=False)

        calls = []

        def fake_deliver(url, op, body, **kwargs):
            calls.append((url, op, body))
            return "sent", {}

        with mock.patch.object(agent_memory.delivery, "deliver", side_effect=fake_deliver):
            report = agent_memory.reject_bundles([g1, g2, s1])

        self.assertEqual(report, {"rejected": 3, "queued": 0, "failed": []})
        # One batched rejection call containing both deduplicated SHAs.
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], "rejection")
        self.assertEqual(calls[0][2], {"repo": "github.com/acme/alpha", "shas": [SHA_A, SHA_B]})
        self.assertEqual(agent_memory.bundles(), [])

    def test_reject_bundles_keeps_refused_git_and_deletes_sessions(self):
        server_client.add_default_server("http://127.0.0.1:8765")
        g1 = self.write_bundle(
            "git",
            "g1",
            ended_at="2026-11-01T00:00:00+00:00",
            pinned=True,
            commits=[{"sha": SHA_C, "subject": "blocked"}],
        )
        s1 = self.write_bundle("claude-code", "s1", ended_at="2026-11-03T00:00:00+00:00", pinned=False)

        err = server_client.ServerError("POST", "http://127.0.0.1:8765/v1/rejections", 403, {"error": "forbidden"})
        with mock.patch.object(agent_memory.delivery, "deliver", side_effect=agent_memory.Refused(err)):
            report = agent_memory.reject_bundles([g1, s1])

        self.assertEqual(report["rejected"], 1)
        self.assertEqual(len(report["failed"]), 1)
        # g1 stayed on disk; s1 was deleted locally.
        self.assertEqual([b["session_id"] for b in agent_memory.bundles()], ["g1"])

    def test_reject_bundles_queues_when_offline(self):
        server_client.add_default_server("http://127.0.0.1:8765")
        g1 = self.write_bundle(
            "git",
            "g1",
            ended_at="2026-11-01T00:00:00+00:00",
            pinned=True,
            commits=[{"sha": SHA_A, "subject": "offline"}],
        )
        with mock.patch.object(agent_memory.delivery, "deliver", return_value=("queued", "server down")):
            report = agent_memory.reject_bundles([g1])
        self.assertEqual(report, {"rejected": 1, "queued": 1, "failed": []})
        self.assertEqual(agent_memory.bundles(), [])

    def test_inbox_command_text_and_json(self):
        old = (datetime.now(timezone.utc) - timedelta(days=10)).replace(microsecond=0).isoformat()
        recent = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(microsecond=0).isoformat()
        self.write_bundle("git", "g-old", ended_at=old, pinned=True, remote="github.com/acme/alpha", draft_text="Fix login")
        self.write_bundle("claude-code", "s-new", ended_at=recent, pinned=False, remote="github.com/acme/beta", msg="Checked logs")

        code, out, _ = self.run_cli(["inbox"])
        self.assertEqual(code, 0)
        self.assertIn("Queue: 1 | Hidden: 1 | Total: 2", out)
        self.assertIn("acme/alpha", out)
        self.assertIn("acme/beta", out)
        self.assertIn("Fix login", out)

        code, out, _ = self.run_cli(["inbox", "--unlanded", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["counts"], {"queue": 1, "hidden": 1, "total": 2})
        self.assertEqual(data["matched"], 1)
        self.assertEqual(data["bundles"][0]["session_id"], "s-new")
        self.assertEqual(data["bundles"][0]["status"], "hidden")

    def test_prune_requires_filter_or_all(self):
        with self.assertRaises(SystemExit) as ctx:
            self.run_cli(["prune"])
        self.assertIn("at least one filter", str(ctx.exception))

    def test_prune_dry_run_and_yes(self):
        old = (datetime.now(timezone.utc) - timedelta(days=10)).replace(microsecond=0).isoformat()
        recent = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(microsecond=0).isoformat()
        self.write_bundle("claude-code", "old-qa", ended_at=old, pinned=False, msg="old question")
        self.write_bundle("claude-code", "new-qa", ended_at=recent, pinned=False, msg="new question")

        code, out, _ = self.run_cli(["prune", "--older-than", "7d", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("Dry run: nothing was rejected.", out)
        self.assertEqual(len(agent_memory.bundles()), 2)

        # Without --yes on non-TTY, refuses.
        with mock.patch("sys.stdin.isatty", return_value=False):
            with self.assertRaises(SystemExit) as ctx:
                self.run_cli(["prune", "--older-than", "7d"])
            self.assertIn("--yes", str(ctx.exception))

        # With --yes, prunes only the old session without needing a server.
        code, out, _ = self.run_cli(["prune", "--older-than", "7d", "--yes"])
        self.assertEqual(code, 0)
        self.assertIn("Rejected 1 bundle(s).", out)
        self.assertEqual([b["session_id"] for b in agent_memory.bundles()], ["new-qa"])

    def test_prune_interactive_confirm_no_and_yes(self):
        old = (datetime.now(timezone.utc) - timedelta(days=10)).replace(microsecond=0).isoformat()
        self.write_bundle("claude-code", "old-qa", ended_at=old, pinned=False)

        with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("builtins.input", return_value="n"):
            code, out, _ = self.run_cli(["prune", "--unlanded"])
        self.assertEqual(code, 0)
        self.assertIn("Nothing was rejected.", out)
        self.assertEqual(len(agent_memory.bundles()), 1)

        with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("builtins.input", return_value="y"):
            code, out, _ = self.run_cli(["prune", "--unlanded"])
        self.assertEqual(code, 0)
        self.assertIn("Rejected 1 bundle(s).", out)
        self.assertEqual(agent_memory.bundles(), [])

    def test_reject_bundles_chunks_over_status_batch_limit(self):
        server_client.add_default_server("http://127.0.0.1:8765")
        # 1,100 unique SHAs across 2 bundles must be chunked into <= STATUS_BATCH (500) per POST.
        shas1 = [f"{i:040x}" for i in range(600)]
        shas2 = [f"{i:040x}" for i in range(600, 1100)]
        g1 = self.write_bundle(
            "git", "g-big-1", ended_at="2026-11-01T00:00:00+00:00", pinned=True,
            commits=[{"sha": s, "subject": "c"} for s in shas1],
        )
        g2 = self.write_bundle(
            "git", "g-big-2", ended_at="2026-11-02T00:00:00+00:00", pinned=True,
            commits=[{"sha": s, "subject": "c"} for s in shas2],
        )
        batches = []

        def fake_deliver(url, op, body, **kwargs):
            batches.append(len(body["shas"]))
            return "sent", {}

        with mock.patch.object(agent_memory.delivery, "deliver", side_effect=fake_deliver):
            report = agent_memory.reject_bundles([g1, g2])
        self.assertEqual(report, {"rejected": 2, "queued": 0, "failed": []})
        self.assertEqual(batches, [500, 500, 100])
        self.assertEqual(agent_memory.bundles(), [])

    def test_prune_all_and_missing_server_exits_1(self):
        # No server configured: git bundle fails, session bundle still gets deleted, exit code 1.
        self.write_bundle(
            "git", "g-noserver", ended_at="2026-11-01T00:00:00+00:00", pinned=True,
            commits=[{"sha": SHA_A, "subject": "x"}],
        )
        self.write_bundle("claude-code", "s-ok", ended_at="2026-11-01T00:00:00+00:00", pinned=False)
        code, out, err = self.run_cli(["prune", "--all", "--yes"])
        self.assertEqual(code, 1)
        self.assertIn("Rejected 1 bundle(s).", out)
        self.assertIn("git:g-noserver", err)
        self.assertEqual([b["session_id"] for b in agent_memory.bundles()], ["g-noserver"])


if __name__ == "__main__":
    unittest.main()

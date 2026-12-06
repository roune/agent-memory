#!/usr/bin/env python3
"""Capture and review-page fixes from the v0.1.0 battle test (findings 6, 7, 9 and 12).

Transcripts here are small synthetic fixtures, never real sessions.
"""

import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "agent_memory"
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))


def load_module(name):
    import agent_memory

    return agent_memory


def write_jsonl(path, entries):
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")


def parse(text):
    return datetime.fromisoformat(text)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.store = self.root / "store"
        self.store.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        for command in (
            ["git", "init", "-q", "-b", "main"],
            ["git", "config", "user.email", "t@e.st"],
            ["git", "config", "user.name", "Tester"],
            ["git", "commit", "-q", "--allow-empty", "-m", "init"],
            ["git", "remote", "add", "origin", "git@github.com:example/proj.git"],
        ):
            subprocess.run(command, cwd=self.repo, check=True, capture_output=True)

    def env(self):
        env = os.environ.copy()
        env["HOME"] = str(self.home)
        env["AGENT_MEMORY_DIR"] = str(self.store)
        env["BROWSER"] = "true"
        return env


class CaptureDatesTest(Base):
    """Finding 6: a late capture keeps the session's own times."""

    def capture(self, tool, event, payload):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "capture", "--tool", tool, "--event", event],
            cwd=self.repo,
            env=self.env(),
            input=json.dumps(payload),
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.store / "capture.log"
        self.assertFalse(log.is_file() and "failed" in log.read_text(), log.read_text() if log.is_file() else "")
        session = payload.get("session_id") or payload["conversation_id"]
        return json.loads((self.store / "inbox" / tool / session / "bundle.json").read_text())

    def test_claude_code_session_end_reads_the_transcript_times(self):
        transcript = self.root / "old.jsonl"
        write_jsonl(
            transcript,
            [
                {"type": "derived-from", "sessionId": "s1"},
                {"type": "queue-operation", "timestamp": "2026-10-01T09:00:05.100Z"},
                {"type": "user", "timestamp": "2026-10-01T09:00:06.000Z", "message": {"content": "SECRET-PROMPT"}},
                # Lines are not strictly in order: the earliest wins.
                {"type": "attachment", "timestamp": "2026-10-01T09:00:04.900Z"},
                {"type": "assistant", "timestamp": "2026-10-01T11:30:00.500Z", "message": {"content": "SECRET-REPLY"}},
                {"type": "custom-title", "customTitle": "x"},
            ],
        )
        bundle = self.capture(
            "claude-code",
            "SessionEnd",
            {"session_id": "s1", "cwd": str(self.repo), "transcript_path": str(transcript), "hook_event_name": "SessionEnd"},
        )
        self.assertEqual(bundle["started_at"], "2026-10-01T09:00:04+00:00")
        self.assertEqual(bundle["ended_at"], "2026-10-01T11:30:00+00:00")
        # Only the times are read: the transcript's text stays in the copy, out of bundle.json.
        raw = (self.store / "inbox" / "claude-code" / "s1" / "bundle.json").read_text()
        self.assertNotIn("SECRET", raw)

    def test_codex_rollout_uses_top_level_timestamps_only(self):
        transcript = self.root / "rollout.jsonl"
        write_jsonl(
            transcript,
            [
                {
                    "timestamp": "2026-09-14T08:00:00.000Z",
                    "type": "session_meta",
                    "payload": {"timestamp": "1999-01-01T00:00:00Z"},
                },
                {"timestamp": "2026-09-14T08:45:10.250+02:00", "type": "response_item", "payload": {}},
            ],
        )
        bundle = self.capture(
            "codex",
            "session-end",
            {"session_id": "c1", "cwd": str(self.repo), "transcript_path": str(transcript)},
        )
        # The second line is earlier once its +02:00 offset is applied.
        self.assertEqual(bundle["started_at"], "2026-09-14T06:45:10+00:00")
        self.assertEqual(bundle["ended_at"], "2026-09-14T08:00:00+00:00")

    def test_cursor_transcript_without_times_falls_back_to_now(self):
        transcript = self.root / "cursor.jsonl"
        write_jsonl(
            transcript,
            [
                {"role": "user", "message": {"content": "hi"}},
                {"role": "assistant", "message": {"content": "hello"}},
                {"type": "status", "status": "completed"},
            ],
        )
        before = datetime.now(timezone.utc) - timedelta(seconds=2)
        bundle = self.capture(
            "cursor",
            "sessionEnd",
            {"conversation_id": "k1", "workspace_roots": [str(self.repo)], "transcript_path": str(transcript)},
        )
        after = datetime.now(timezone.utc) + timedelta(seconds=2)
        for key in ("started_at", "ended_at"):
            self.assertTrue(before <= parse(bundle[key]) <= after, bundle[key])

    def test_a_later_capture_without_the_transcript_reads_the_copy(self):
        transcript = self.root / "old.jsonl"
        write_jsonl(
            transcript,
            [
                {"type": "user", "timestamp": "2026-08-01T10:00:00Z"},
                {"type": "assistant", "timestamp": "2026-08-01T10:20:00Z"},
            ],
        )
        payload = {"session_id": "s2", "cwd": str(self.repo), "transcript_path": str(transcript)}
        self.capture("claude-code", "Stop", payload)
        transcript.unlink()
        bundle = self.capture("claude-code", "SessionEnd", payload)
        self.assertEqual(bundle["started_at"], "2026-08-01T10:00:00+00:00")
        self.assertEqual(bundle["ended_at"], "2026-08-01T10:20:00+00:00")

    def test_a_large_transcript_is_read_at_its_head_and_tail(self):
        from unittest import mock

        module = load_module("agent_memory_times_test")
        path = self.root / "big.jsonl"
        pad = [{"type": "progress", "pad": "x" * 40} for _ in range(20)]
        # A time in the middle, outside both windows, would change the answer if it were read.
        write_jsonl(
            path,
            [{"type": "user", "timestamp": "2026-07-01T00:00:00Z"}]
            + pad
            + [{"type": "user", "timestamp": "2020-01-01T00:00:00Z"}]
            + pad
            + [{"type": "assistant", "timestamp": "2026-07-01T05:00:00Z"}],
        )
        with mock.patch.object(module.session_capture, "TRANSCRIPT_TIME_WINDOW", 256):
            self.assertGreater(path.stat().st_size, 2 * module.session_capture.TRANSCRIPT_TIME_WINDOW)
            self.assertEqual(
                module.transcript_times(path),
                ("2026-07-01T00:00:00+00:00", "2026-07-01T05:00:00+00:00"),
            )

    def test_a_huge_last_line_widens_the_tail_window(self):
        from unittest import mock

        module = load_module("agent_memory_huge_line_test")
        path = self.root / "huge.jsonl"
        pad = [{"type": "progress", "pad": "x" * 40} for _ in range(10)]
        write_jsonl(
            path,
            [{"type": "user", "timestamp": "2026-07-01T00:00:00Z"}]
            + pad
            + [{"type": "assistant", "timestamp": "2026-07-01T05:00:00Z", "result": "y" * 900}],
        )
        with mock.patch.object(module.session_capture, "TRANSCRIPT_TIME_WINDOW", 256):
            self.assertGreater(path.stat().st_size, 2 * module.session_capture.TRANSCRIPT_TIME_WINDOW)
            self.assertEqual(
                module.transcript_times(path),
                ("2026-07-01T00:00:00+00:00", "2026-07-01T05:00:00+00:00"),
            )

    def test_auto_approve_keeps_to_the_first_capture_not_the_transcript_start(self):
        """A resumed transcript can start long before this session id was first seen."""
        (self.repo / ".agent-memory.toml").write_text("auto_approve = true\n", encoding="utf-8")
        transcript = self.root / "resumed.jsonl"
        write_jsonl(
            transcript,
            [
                {"type": "user", "timestamp": "2026-01-01T00:00:00Z"},
                {"type": "assistant", "timestamp": "2026-01-01T00:10:00Z"},
            ],
        )
        payload = {"session_id": "r1", "cwd": str(self.repo), "transcript_path": str(transcript)}
        first = self.capture("claude-code", "Stop", payload)
        self.assertEqual(first["started_at"], "2026-01-01T00:00:00+00:00")
        # Someone else's commit, after the transcript's start but before this session ran.
        env = dict(os.environ, GIT_AUTHOR_DATE="2026-03-01T00:00:00Z", GIT_COMMITTER_DATE="2026-03-01T00:00:00Z")
        (self.repo / "other.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "add", "other.txt"], cwd=self.repo, check=True, env=env)
        subprocess.run(["git", "commit", "-q", "-m", "not this session"], cwd=self.repo, check=True, env=env)
        ended = self.capture("claude-code", "SessionEnd", payload)
        self.assertIn("HEAD is older than this session", (self.store / "capture.log").read_text())
        self.assertNotIn("draft", ended)
        self.assertGreater(parse(ended["captured_at"]), datetime(2026, 1, 2, tzinfo=timezone.utc))
        self.assertEqual(ended["captured_at"], first["captured_at"])

    def test_the_start_is_never_after_the_end(self):
        module = load_module("agent_memory_session_times_test")
        end = "2026-07-01T05:00:00+00:00"
        # Only the end was read (a first line too long for the window): no later start.
        self.assertEqual(module.session_times(None, end, {}), (end, end))
        self.assertEqual(
            module.session_times(None, end, {"started_at": "2026-07-01T01:00:00+00:00"}),
            ("2026-07-01T01:00:00+00:00", end),
        )
        self.assertEqual(module.session_times(None, end, {"started_at": "garbage"}), ("garbage", end))

    def test_unreadable_or_odd_lines_give_no_times(self):
        module = load_module("agent_memory_odd_times_test")
        path = self.root / "odd.jsonl"
        path.write_text(
            'not json\n[1, 2]\n{"timestamp": 5}\n{"timestamp": "yesterday"}\n{"timestamp": "2026-01-01T00:00:00"}\n',
            encoding="utf-8",
        )
        self.assertEqual(module.transcript_times(path), (None, None))
        self.assertEqual(module.transcript_times(self.root / "missing.jsonl"), (None, None))

    def test_paths_accumulate_across_stop_and_commit_before_session_end(self):
        """A session that edits a file, gets captured on Stop, then commits before SessionEnd keeps its paths."""
        transcript = self.root / "work.jsonl"
        write_jsonl(
            transcript,
            [
                {"type": "user", "timestamp": "2026-10-01T09:00:00Z"},
                {"type": "assistant", "timestamp": "2026-10-01T09:05:00Z"},
            ],
        )
        payload = {"session_id": "s-accum", "cwd": str(self.repo), "transcript_path": str(transcript)}
        (self.repo / "feature.py").write_text("x = 1\n", encoding="utf-8")
        first = self.capture("claude-code", "Stop", payload)
        self.assertIn("feature.py", first["git"]["paths"])
        # Now commit the file and also add a second file in the same commit; working tree is clean on SessionEnd.
        (self.repo / "extra.py").write_text("y = 2\n", encoding="utf-8")
        subprocess.run(["git", "add", "feature.py", "extra.py"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-q", "-m", "add feature"], cwd=self.repo, check=True, capture_output=True)
        ended = self.capture("claude-code", "SessionEnd", payload)
        self.assertEqual(ended["git"]["status"], "")
        self.assertIn("feature.py", ended["git"]["paths"])
        self.assertIn("extra.py", ended["git"]["paths"])

    def test_single_turn_commit_before_first_capture_records_committed_paths(self):
        """A session that edits and commits before its first Stop hook still captures the committed file paths."""
        env = dict(os.environ, GIT_AUTHOR_DATE="2026-10-02T10:05:00Z", GIT_COMMITTER_DATE="2026-10-02T10:05:00Z")
        (self.repo / "one_turn.py").write_text("z = 3\n", encoding="utf-8")
        subprocess.run(["git", "add", "one_turn.py"], cwd=self.repo, check=True, env=env, capture_output=True)
        subprocess.run(["git", "commit", "-q", "-m", "one turn"], cwd=self.repo, check=True, env=env, capture_output=True)
        transcript = self.root / "oneturn.jsonl"
        write_jsonl(
            transcript,
            [
                {"type": "user", "timestamp": "2026-10-02T10:00:00Z"},
                {"type": "assistant", "timestamp": "2026-10-02T10:10:00Z"},
            ],
        )
        bundle = self.capture(
            "claude-code",
            "SessionEnd",
            {"session_id": "s-one", "cwd": str(self.repo), "transcript_path": str(transcript)},
        )
        self.assertEqual(bundle["git"]["paths"], ["one_turn.py"])

    def test_checkout_during_read_only_session_does_not_add_paths(self):
        """Switching branches during a read-only Q&A session must not attribute old branch files to the session."""
        old_env = dict(os.environ, GIT_AUTHOR_DATE="2025-01-01T00:00:00Z", GIT_COMMITTER_DATE="2025-01-01T00:00:00Z")
        subprocess.run(["git", "checkout", "-q", "-b", "other"], cwd=self.repo, check=True, capture_output=True)
        (self.repo / "unrelated.py").write_text("old = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "unrelated.py"], cwd=self.repo, check=True, env=old_env, capture_output=True)
        subprocess.run(["git", "commit", "-q", "-m", "old commit"], cwd=self.repo, check=True, env=old_env, capture_output=True)
        subprocess.run(["git", "checkout", "-q", "main"], cwd=self.repo, check=True, capture_output=True)

        transcript = self.root / "qa.jsonl"
        write_jsonl(
            transcript,
            [
                {"type": "user", "timestamp": "2026-10-03T10:00:00Z"},
                {"type": "assistant", "timestamp": "2026-10-03T10:05:00Z"},
            ],
        )
        payload = {"session_id": "s-qa-co", "cwd": str(self.repo), "transcript_path": str(transcript)}
        self.capture("claude-code", "Stop", payload)
        subprocess.run(["git", "checkout", "-q", "other"], cwd=self.repo, check=True, capture_output=True)
        ended = self.capture("claude-code", "SessionEnd", payload)
        self.assertEqual(ended["git"]["paths"], [])

    def test_non_ascii_committed_path_is_unquoted_and_lands(self):
        """Non-ASCII filenames must not be C-quoted by git so landed() matches them."""
        env = dict(os.environ, GIT_AUTHOR_DATE="2026-10-04T10:05:00Z", GIT_COMMITTER_DATE="2026-10-04T10:05:00Z")
        (self.repo / "café.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "café.py"], cwd=self.repo, check=True, env=env, capture_output=True)
        subprocess.run(["git", "commit", "-q", "-m", "add cafe\n\nFull body line."], cwd=self.repo, check=True, env=env, capture_output=True)
        transcript = self.root / "cafe.jsonl"
        write_jsonl(
            transcript,
            [
                {"type": "user", "timestamp": "2026-10-04T10:00:00Z"},
                {"type": "assistant", "timestamp": "2026-10-04T10:10:00Z"},
            ],
        )
        bundle = self.capture(
            "claude-code",
            "SessionEnd",
            {"session_id": "s-cafe", "cwd": str(self.repo), "transcript_path": str(transcript)},
        )
        self.assertEqual(bundle["git"]["paths"], ["café.py"])
        module = load_module("agent_memory_cafe_test")
        commits = module.candidate_commits(bundle)
        self.assertEqual(len(commits), 1)
        self.assertEqual(commits[0]["subject"], "add cafe")
        self.assertIn("Full body line.", commits[0]["body"])
        self.assertEqual(len(module.landed(bundle)), 1)


class ReviewPageTest(Base):
    def page(self, item):
        from unittest import mock

        module = load_module("agent_memory_page_test")
        os.environ["AGENT_MEMORY_DIR"] = str(self.store)
        with mock.patch.object(module.runtime, "HOME", self.home):
            page = module.render_page([item], True)
        # The Approve form: on All inbox it posts to /approve?all=1.
        return module, page, page.split('<form id="approve-', 1)[1].split("</form>", 1)[0]

    def item(self, **extra):
        item = {
            "session_id": "s1",
            "tool": "claude-code",
            "repo": str(self.repo),
            "started_at": "2026-11-01T00:00:00+00:00",
            "ended_at": "2026-11-01T01:00:00+00:00",
            "draft": {"kind": "learning", "domain": "code", "text": "short"},
            "last_assistant_message": "",
        }
        item.update(extra)
        return item

    def setUp(self):
        super().setUp()
        saved = os.environ.get("AGENT_MEMORY_DIR")
        self.addCleanup(
            lambda: os.environ.pop("AGENT_MEMORY_DIR", None)
            if saved is None
            else os.environ.__setitem__("AGENT_MEMORY_DIR", saved)
        )

    # Finding 7
    def test_a_session_bundle_prefills_the_remote_repo_id_from_origin(self):
        _, _, form = self.page(self.item())
        self.assertIn('name="remote_repo" type="text" value="github.com/example/proj"', form)

    def test_the_land_remote_repo_still_wins(self):
        _, _, form = self.page(self.item(land={"remote_repo": "github.com/other/repo"}))
        self.assertIn('name="remote_repo" type="text" value="github.com/other/repo"', form)

    def test_a_deleted_repo_leaves_the_field_empty(self):
        _, _, form = self.page(self.item(repo=str(self.root / "gone")))
        self.assertIn('name="remote_repo" type="text" value=""', form)

    # Finding 9
    def test_the_long_text_note_is_on_every_form_and_hidden_while_short(self):
        module, page, form = self.page(self.item())
        self.assertIn("This text is long", form)
        self.assertIn('data-long-note aria-live="polite" hidden>', form)
        self.assertIn(f'data-long-chars="{module.LONG_TEXT_CHARS}"', form)
        # The script that follows the textarea is review.js, which the page links.
        self.assertIn('<script src="/assets/review.js?v=', page)
        script = (ROOT / "scripts" / "agent_memory_assets" / "review.js").read_text(encoding="utf-8")
        self.assertIn('querySelectorAll("textarea[data-long-chars]")', script)
        self.assertIn('addEventListener("input"', script)

    def test_a_long_draft_shows_the_note_without_js(self):
        module = load_module("agent_memory_long_test")
        text = "x" * (module.LONG_TEXT_CHARS + 1)
        _, _, form = self.page(self.item(draft={"kind": "learning", "domain": "code", "text": text}))
        self.assertIn('data-long-note aria-live="polite">This text is long', form)


class ReviewQueueGitCallsTest(Base):
    """The page's queue runs git once per repo and per unpinned bundle, never once per commit.

    35 land bundles took about 23 s per load when offered() checked every
    commit since each bundle's start with git merge-base.
    """

    BUNDLES = 12

    def setUp(self):
        super().setUp()
        saved = os.environ.get("AGENT_MEMORY_DIR")
        self.addCleanup(
            lambda: os.environ.pop("AGENT_MEMORY_DIR", None)
            if saved is None
            else os.environ.__setitem__("AGENT_MEMORY_DIR", saved)
        )
        os.environ["AGENT_MEMORY_DIR"] = str(self.store)
        # init is dated 1999 and main's other commits 2001; a commit made in 2005 is only on feature.
        env = dict(os.environ, GIT_AUTHOR_DATE="1999-01-01T00:00:00+00:00", GIT_COMMITTER_DATE="1999-01-01T00:00:00+00:00")
        subprocess.run(
            ["git", "commit", "-q", "--amend", "--allow-empty", "--no-edit", "--reset-author"],
            cwd=self.repo, env=env, check=True, capture_output=True,
        )
        for index in range(self.BUNDLES):
            self.commit(f"landed {index}", "2001-01-01T00:00:00+00:00")
        self.git("checkout", "-q", "-b", "feature")
        self.commit("only on feature", "2005-01-01T00:00:00+00:00")
        self.git("checkout", "-q", "main")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def commit(self, message, when, filename="app.py"):
        env = dict(os.environ, GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
        target = self.repo / filename
        target.write_text(f"{message}\n", encoding="utf-8")
        subprocess.run(["git", "add", filename], cwd=self.repo, env=env, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", message], cwd=self.repo, env=env, check=True, capture_output=True
        )

    def file(self, session_id, pinned, started_at="2000-01-01T00:00:00+00:00", paths=("app.py",)):
        bundle = {
            "tool": "claude-code",
            "session_id": session_id,
            "repo": str(self.repo),
            "started_at": started_at,
            "ended_at": started_at,
            "pinned": pinned,
            "git": {"paths": list(paths)},
            "draft": {"kind": "learning", "domain": "code", "text": "t"},
        }
        folder = self.store / "inbox" / "claude-code" / session_id
        folder.mkdir(parents=True)
        (folder / "bundle.json").write_text(json.dumps(bundle), encoding="utf-8")

    def offered(self, include_all=False):
        from unittest import mock

        module = load_module("agent_memory_queue_git_calls_test")
        calls = []
        real = module.runtime.git

        def counting(command, cwd):
            calls.append(command[1] if command[0] == "git" else command[0])
            return real(command, cwd)

        with mock.patch.object(module.runtime, "git", counting):
            items = module.offered(include_all)
        return sorted(item["session_id"] for item in items), calls

    def test_pinned_bundles_need_no_git(self):
        for index in range(self.BUNDLES):
            self.file(f"s{index:02}", pinned=True)
        shown, calls = self.offered()
        self.assertEqual(len(shown), self.BUNDLES)
        self.assertEqual(calls, [])
        self.assertEqual(self.offered(include_all=True)[1], [])

    def test_unpinned_bundles_run_one_log_each_and_one_branch_lookup(self):
        for index in range(self.BUNDLES):
            self.file(f"s{index:02}", pinned=False)
        # Nothing has landed on main since this one started, so the default queue hides it.
        self.file("later", pinned=False, started_at="2010-01-01T00:00:00+00:00")
        shown, calls = self.offered()
        self.assertEqual(shown, [f"s{index:02}" for index in range(self.BUNDLES)])
        self.assertEqual(calls.count("log"), self.BUNDLES + 1)
        self.assertNotIn("merge-base", calls)
        # default_branch, once for the repo: symbolic-ref (no origin/HEAD here), then show-ref.
        self.assertEqual(len(calls) - calls.count("log"), 2)
        self.assertEqual(sorted(self.offered(include_all=True)[0]), sorted(shown + ["later"]))

    def test_all_inbox_runs_the_same_git_as_the_queue(self):
        # All inbox shows the bundles the queue hides, with why: the reason comes from the same log, not more git.
        for index in range(self.BUNDLES):
            self.file(f"s{index:02}", pinned=False)
        self.file("later", pinned=False, started_at="2010-01-01T00:00:00+00:00")
        _, queue = self.offered()
        shown, everything = self.offered(include_all=True)
        self.assertEqual(len(shown), self.BUNDLES + 1)
        self.assertEqual(sorted(everything), sorted(queue))

    def test_all_inbox_says_why_the_queue_hides_a_bundle_and_counts_both_tabs(self):
        self.file("pinned", pinned=True)
        self.file("landed", pinned=False)
        self.file("later", pinned=False, started_at="2010-01-01T00:00:00+00:00")
        module = load_module("agent_memory_hidden_reason_test")
        counts = {}
        items = {item["session_id"]: item for item in module.offered(True, counts)}
        self.assertEqual(counts, {"queue": 2, "all": 3})
        self.assertNotIn("hidden", items["pinned"])
        self.assertNotIn("hidden", items["landed"])
        hidden = items["later"]["hidden"]
        self.assertEqual(hidden["label"], "Not on main yet")
        self.assertEqual(hidden["keep"], "agent-memory keep later --tool claude-code")
        # The queue page counts the same, and shows no hidden bundle.
        counts = {}
        self.assertEqual(sorted(item["session_id"] for item in module.offered(False, counts)), ["landed", "pinned"])
        self.assertEqual(counts, {"queue": 2, "all": 3})

    def test_the_badge_names_the_branch_without_origin(self):
        # default_branch() names origin/HEAD's target, origin/main.
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.file("later", pinned=False, started_at="2010-01-01T00:00:00+00:00")
        module = load_module("agent_memory_hidden_branch_test")
        [item] = module.offered(True)
        self.assertEqual(module.default_branch(str(self.repo)), "origin/main")
        self.assertEqual(item["hidden"]["label"], "Not on main yet")

    def test_a_bundle_whose_repo_is_gone_says_so(self):
        self.file("gone", pinned=False)
        path = self.store / "inbox" / "claude-code" / "gone" / "bundle.json"
        bundle = json.loads(path.read_text(encoding="utf-8"))
        bundle["repo"] = str(self.root / "deleted")
        path.write_text(json.dumps(bundle), encoding="utf-8")
        module = load_module("agent_memory_hidden_gone_test")
        [item] = module.offered(True)
        self.assertEqual(item["hidden"]["label"], "Repo folder missing")
        self.assertIn(str(self.root / "deleted"), item["hidden"]["why"])

    def test_a_commit_only_on_another_branch_does_not_land(self):
        # Started after main's last commit and before the feature commit.
        self.file("feature-only", pinned=False, started_at="2003-01-01T00:00:00+00:00")
        shown, _calls = self.offered()
        self.assertEqual(shown, [])
        module = load_module("agent_memory_feature_only_test")
        [bundle] = module.bundles()
        self.assertEqual(module.landed(bundle), [])
        self.assertEqual([c["subject"] for c in module.candidate_commits(bundle)], ["only on feature"])

    def test_read_only_session_with_no_paths_stays_out_of_queue_without_git(self):
        # Even though main has commits after 2000-01-01, a session that touched no files stays hidden.
        self.file("qa-only", pinned=False, started_at="2000-01-01T00:00:00+00:00", paths=())
        shown, calls = self.offered()
        self.assertEqual(shown, [])
        self.assertEqual(calls, [])
        module = load_module("agent_memory_readonly_hidden_test")
        counts = {}
        [item] = module.offered(True, counts)
        self.assertEqual(counts, {"queue": 0, "all": 1})
        self.assertEqual(item["hidden"]["label"], "No files touched")
        self.assertIn("didn't modify any files", item["hidden"]["why"])
        self.assertEqual(item["hidden"]["keep"], "agent-memory keep qa-only --tool claude-code")


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class ReviewStopTest(Base):
    """Finding 12: kill <pid> runs the cleanup, so review.json goes."""

    def start(self):
        state = self.store / "review.json"
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "review", "--port", str(free_port())],
            env=self.env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        def reap():
            if process.poll() is None:
                process.kill()
            process.communicate()

        self.addCleanup(reap)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if state.is_file():
                try:
                    pid = json.loads(state.read_text()).get("pid")
                except ValueError:
                    pid = None
                if pid == process.pid:
                    # Once the page answers, serve_forever is running.
                    port = json.loads(state.read_text())["port"]
                    try:
                        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                        return process, state
                    except OSError:
                        pass
            if process.poll() is not None:
                self.fail(process.stderr.read())
            time.sleep(0.05)
        self.fail("review page did not start")

    def stop_with(self, signum):
        process, state = self.start()
        process.send_signal(signum)
        _, err = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 128 + signum, err)
        self.assertFalse(state.exists())

    def test_sigterm_removes_review_json(self):
        self.stop_with(signal.SIGTERM)

    def test_sighup_removes_review_json(self):
        if signal.getsignal(signal.SIGHUP) == signal.SIG_IGN:
            self.skipTest("SIGHUP is ignored here (nohup), and the page keeps it ignored")
        self.stop_with(signal.SIGHUP)

    def test_a_newer_pages_review_json_is_left(self):
        module = load_module("agent_memory_state_test")
        state = self.store / "review.json"
        state.write_text(json.dumps({"pid": os.getpid() + 1, "port": 1}), encoding="utf-8")
        module.drop_review_state(state)
        self.assertTrue(state.exists())
        state.write_text(json.dumps({"pid": os.getpid(), "port": 1}), encoding="utf-8")
        module.drop_review_state(state)
        self.assertFalse(state.exists())

    def test_a_half_written_review_json_is_dropped(self):
        module = load_module("agent_memory_bad_state_test")
        state = self.store / "review.json"
        state.write_text('{"pid": ', encoding="utf-8")
        module.drop_review_state(state)
        self.assertFalse(state.exists())


if __name__ == "__main__":
    unittest.main()

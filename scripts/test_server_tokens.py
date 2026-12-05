#!/usr/bin/env python3
"""Tokens and identity, without Starlette: auth.py, the token table, and `agent-memory-server token`.

test_server_app.py covers the same rules over HTTP when the server extra is installed.
"""

import io
import logging
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import store_core
from agent_memory_server import auth, cli
from agent_memory_server.store import ServerStore


class TokenCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.saved = {name: os.environ.get(name) for name in ("HOME", "AGENT_MEMORY_DIR")}
        os.environ["HOME"] = str(Path(self.tmp.name) / "no-such-home")
        self.addCleanup(self._restore)
        quiet = logging.NullHandler()
        logging.getLogger("agent_memory_server").addHandler(quiet)
        self.addCleanup(logging.getLogger("agent_memory_server").removeHandler, quiet)
        self.data = Path(self.tmp.name) / "data"
        self.store = ServerStore(self.data / "memories.sqlite")

    def _restore(self):
        for name, value in self.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def mint(self, person="miguel", scopes=("read", "write"), **extra):
        return self.store.create_token(person, "Acme", "Platform", scopes, **extra)


class SecretsTest(TokenCase):
    def test_only_the_hash_is_stored(self):
        token_id, secret = self.mint()
        self.assertTrue(secret.startswith("am_"))
        self.assertGreater(len(secret), 40)
        connection = sqlite3.connect(self.store.path)
        try:
            dump = "\n".join(connection.iterdump())
        finally:
            connection.close()
        self.assertNotIn(secret, dump)
        self.assertNotIn(secret[3:], dump)
        self.assertIn(auth.hash_secret(secret), dump)
        self.assertEqual(self.store.token_for_secret(secret)["id"], token_id)
        self.assertIsNone(self.store.token_for_secret(secret + "x"))

    def test_labels_are_one_line_and_short(self):
        self.assertEqual(auth.clean_label("  laptop  "), "laptop")
        self.assertEqual(auth.clean_label(""), "")
        self.assertEqual(auth.clean_label("x" * 64), "x" * 64)
        for bad in ("a\nb", "a\tb", "a\rb", "a\u2028b", "x" * 65, 7):
            with self.assertRaises(ValueError):
                auth.clean_label(bad)
        with self.assertRaises(ValueError):
            auth.clean_label("  ", required=True)

    def test_scopes_and_bearer_parsing(self):
        self.assertEqual(auth.parse_scopes("write, READ"), ("read", "write"))
        for bad in ("", "root", "read,owner"):
            with self.assertRaises(ValueError):
                auth.parse_scopes(bad)
        self.assertEqual(auth.bearer("Bearer am_x"), "am_x")
        self.assertEqual(auth.bearer("bearer   am_x "), "am_x")
        for header in (None, "", "Basic am_x", "Bearer", "am_x"):
            self.assertIsNone(auth.bearer(header))


class RevokeTest(TokenCase):
    def test_a_revoked_token_and_its_children_stop_working(self):
        parent_id, parent = self.mint()
        child_id, child = self.mint(scopes=("read",), label="cursor", parent_id=parent_id)
        grandchild_id, grandchild = self.mint(scopes=("read",), label="x", parent_id=child_id)
        self.assertIsNotNone(self.store.token_for_secret(child))
        self.assertEqual(self.store.revoke_token(parent_id), 3)
        for secret in (parent, child, grandchild):
            self.assertIsNone(self.store.token_for_secret(secret))
        self.assertEqual(self.store.revoke_token(parent_id), 0)

    def test_a_child_of_a_revoked_parent_is_refused_even_if_not_marked(self):
        parent_id, _ = self.mint()
        _, child = self.mint(scopes=("read",), label="cursor", parent_id=parent_id)
        connection = sqlite3.connect(self.store.path)
        connection.execute("UPDATE token SET revoked_at = '2026-11-22T00:00:00+00:00' WHERE id = ?", (parent_id,))
        connection.commit()
        connection.close()
        self.assertIsNone(self.store.token_for_secret(child))

    def test_the_same_child_label_replaces_the_earlier_token(self):
        parent_id, _ = self.mint()
        _, first = self.mint(scopes=("read",), label="claude-code", parent_id=parent_id)
        _, other = self.mint(scopes=("read",), label="cursor", parent_id=parent_id)
        _, second = self.mint(scopes=("read",), label="claude-code", parent_id=parent_id)
        self.assertIsNone(self.store.token_for_secret(first))
        self.assertIsNotNone(self.store.token_for_secret(second))
        self.assertIsNotNone(self.store.token_for_secret(other))

    def test_a_second_top_level_token_for_a_person_needs_same_person(self):
        self.mint()
        with self.assertRaisesRegex(auth.AuthError, "miguel already has an active token"):
            self.mint()
        self.mint(same_person=True)
        self.mint(person="ana")


PAST = "2000-01-01T00:00:00+00:00"
FUTURE = "2999-01-01T00:00:00+00:00"


class ExpiryTest(TokenCase):
    """S1 of docs/sso-plan.md: expires_at, resource, source and last_used_at."""

    def test_lifetimes(self):
        self.assertEqual(auth.parse_lifetime("12h"), timedelta(hours=12))
        self.assertEqual(auth.parse_lifetime(" 90D "), timedelta(days=90))
        self.assertIsNone(auth.parse_lifetime("never"))
        self.assertEqual(auth.parse_lifetime("36500d"), timedelta(days=36500))
        self.assertEqual(auth.parse_lifetime("876000h"), timedelta(hours=876000))
        for bad in ("", "0d", "-1d", "1w", "1.5d", "d", "90", "36501d", "876001h", "9999999999d", "999999999999h", "forever"):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                auth.parse_lifetime(bad)
        start = datetime(2026, 12, 5, 10, 0, 0, 999, tzinfo=timezone.utc)
        self.assertEqual(auth.expires_after(timedelta(days=1), start), "2026-12-06T10:00:00+00:00")
        self.assertIsNone(auth.expires_after(None, start))

    def test_resources_match_on_a_path_segment_boundary(self):
        self.assertTrue(auth.resource_allows(None, "/v1/memories"))
        self.assertTrue(auth.resource_allows("/", "/v1/memories"))
        self.assertTrue(auth.resource_allows("/mcp", "/mcp"))
        self.assertTrue(auth.resource_allows("/mcp", "/mcp/x"))
        for path in ("/mcpx", "/v1/memories", "/", "/mc"):
            with self.subTest(path=path):
                self.assertFalse(auth.resource_allows("/mcp", path))
        self.assertEqual(auth.clean_resource("/mcp/"), "/mcp")
        self.assertEqual(auth.clean_resource("/"), "/")
        for bad in ("mcp", "https://x/mcp", "/mcp?x=1", "/mcp#f", "/a/../b", "/a/./b", "/a b", 7):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                auth.clean_resource(bad)

    def test_an_expired_token_is_found_only_for_the_request_check(self):
        token_id, secret = self.mint(expires_at=PAST)
        self.assertIsNone(self.store.token_for_secret(secret))
        row = self.store.token_for_secret(secret, include_expired=True)
        self.assertEqual(row["id"], token_id)
        with self.assertRaises(auth.AuthError) as raised:
            auth.check_live(row)
        self.assertEqual((raised.exception.status, raised.exception.code), (401, "expired"))
        self.assertIn("2000-01-01T00:00:00+00:00", str(raised.exception))
        self.assertIn("ask whoever gave it to you", str(raised.exception))
        for source, advice in (("signin", "agent-memory login"), ("setup", "setup-token"), ("oauth", "MCP client")):
            with self.subTest(source=source):
                with self.assertRaisesRegex(auth.AuthError, advice):
                    auth.check_live({**row, "source": source})
                with self.assertRaisesRegex(auth.AuthError, advice):
                    auth.check_live({**row, "source": "child", "parent_source": source})
        _, live = self.mint(person="ana", expires_at=FUTURE)
        auth.check_live(self.store.token_for_secret(live))

    def test_a_child_ends_when_its_parent_does(self):
        parent_id, _ = self.mint(expires_at=PAST)
        _, child = self.mint(scopes=("read",), label="cursor", parent_id=parent_id)
        self.assertIsNone(self.store.token_for_secret(child))
        row = self.store.token_for_secret(child, include_expired=True)
        self.assertEqual(row["source"], "child")
        with self.assertRaises(auth.AuthError) as raised:
            auth.check_live(row)
        self.assertEqual(raised.exception.code, "expired")
        soon_id, _ = self.mint(person="ana", expires_at=FUTURE)
        _, later_child = self.mint(person="ana", scopes=("read",), label="x", parent_id=soon_id, expires_at="3999-01-01T00:00:00+00:00")
        self.assertEqual(auth.Caller.from_row(self.store.token_for_secret(later_child)).expires_at, FUTURE)

    def test_an_expired_token_doesnt_hold_its_persons_name(self):
        self.mint(person="bo", expires_at=PAST)
        self.assertEqual(self.store.count_active_tokens(), 0)
        self.mint(person="bo")
        self.assertEqual(self.store.count_active_tokens(), 1)
        with self.assertRaises(auth.AuthError) as raised:
            self.mint(person="bo")
        self.assertEqual(raised.exception.status, 409)

    def test_recording_a_use_gives_up_quickly_on_a_locked_file(self):
        _, secret = self.mint()
        token_id = self.store.token_for_secret(secret)["id"]
        holder = sqlite3.connect(self.store.path, isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        try:
            started = datetime.now(timezone.utc)
            with self.assertRaises(store_core.StoreError):
                self.store.token_used(token_id)
            self.assertLess((datetime.now(timezone.utc) - started).total_seconds(), 2)
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        self.assertTrue(self.store.token_used(token_id))

    def test_a_token_used_outside_its_resource_is_refused(self):
        _, secret = self.mint(resource="/mcp")
        row = self.store.token_for_secret(secret)
        auth.check_resource(row, "/mcp")
        with self.assertRaises(auth.AuthError) as raised:
            auth.check_resource(row, "/v1/memories")
        self.assertEqual((raised.exception.status, raised.exception.code), (401, "resource"))
        self.assertIn("/mcp", str(raised.exception))
        with self.assertRaises(ValueError):
            self.mint(person="ana", resource="mcp")
        with self.assertRaises(ValueError):
            self.mint(person="ana", source="google")

    def test_last_used_moves_at_most_once_an_hour(self):
        token_id, secret = self.mint()
        self.assertIsNone(self.store.token_for_secret(secret)["last_used_at"])
        self.assertTrue(self.store.token_used(token_id, now="2026-12-05T10:00:00+00:00"))
        self.assertFalse(self.store.token_used(token_id, now="2026-12-05T10:59:59+00:00"))
        self.assertEqual(self.store.token_for_secret(secret)["last_used_at"], "2026-12-05T10:00:00+00:00")
        self.assertTrue(self.store.token_used(token_id, now="2026-12-05T11:00:00+00:00"))
        self.assertEqual(self.store.token_for_secret(secret)["last_used_at"], "2026-12-05T11:00:00+00:00")
        self.assertTrue(auth.needs_touch(None))
        now = datetime(2026, 12, 5, 11, 30, tzinfo=timezone.utc)
        self.assertFalse(auth.needs_touch("2026-12-05T11:00:00+00:00", now))
        self.assertTrue(auth.needs_touch("2026-12-05T10:30:00+00:00", now))

    def test_revoking_a_person_revokes_all_their_tokens(self):
        first_id, first = self.mint()
        _, second = self.mint(same_person=True)
        _, child = self.mint(scopes=("read",), label="cursor", parent_id=first_id)
        _, other = self.mint(person="ana")
        self.assertEqual(self.store.revoke_person("miguel"), 3)
        for secret in (first, second, child):
            self.assertIsNone(self.store.token_for_secret(secret))
        self.assertIsNotNone(self.store.token_for_secret(other))
        self.assertEqual(self.store.revoke_person("miguel"), 0)

    def test_a_v3_file_keeps_every_token_working(self):
        path = self.data / "v3.sqlite"
        path.parent.mkdir(parents=True, exist_ok=True)
        old_schema = store_core.SCHEMA
        for name, _ in store_core.TOKEN_COLUMNS_V5:
            old_schema = re.sub(rf",\n  {name} [^\n]*?(?=,?\n)", "", old_schema)
        self.assertNotIn("expires_at", old_schema)
        connection = sqlite3.connect(path)
        connection.executescript(old_schema)
        connection.executemany(
            """
            INSERT INTO token (id, hash, parent_id, label, person, org, team, scopes, created_at)
            VALUES (?, ?, ?, ?, 'miguel', 'Acme', 'Platform', ?, '2026-11-22T00:00:00+00:00')
            """,
            [
                ("t_parent", auth.hash_secret("am_parent"), None, "laptop", '["read", "write"]'),
                ("t_child", auth.hash_secret("am_child"), "t_parent", "cursor", '["read"]'),
            ],
        )
        connection.execute("PRAGMA user_version=3")
        connection.commit()
        connection.close()
        store = ServerStore(path)
        parent = store.token_for_secret("am_parent")
        child = store.token_for_secret("am_child")
        self.assertEqual((parent["source"], parent["expires_at"], parent["resource"]), ("manual", None, None))
        self.assertEqual(child["source"], "child")
        auth.check_live(parent)
        auth.check_live(child)
        auth.check_resource(child, "/v1/memories")
        connection = sqlite3.connect(path)
        try:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 5)
        finally:
            connection.close()


class IdentityTest(unittest.TestCase):
    caller = auth.Caller(
        token_id="t_1",
        person="miguel",
        org="Acme",
        team="Platform",
        allowed_orgs=("Acme EU",),
        allowed_teams=("Infra",),
        scopes=("read", "write"),
    )

    def test_the_token_pins_person_and_fills_org_and_team(self):
        pinned = auth.pin_identity(self.caller, {"text": "x"})
        self.assertEqual((pinned["person"], pinned["org"], pinned["team"]), ("miguel", "Acme", "Platform"))
        self.assertEqual(auth.pin_identity(self.caller, {"person": "miguel"})["person"], "miguel")
        with self.assertRaises(auth.AuthError) as raised:
            auth.pin_identity(self.caller, {"person": "ana"})
        self.assertEqual((raised.exception.status, raised.exception.code), (403, "identity"))
        self.assertIn("writes as miguel", str(raised.exception))

    def test_org_and_team_only_from_the_tokens_lists(self):
        allowed = auth.pin_identity(self.caller, {"org": "Acme EU", "team": "Infra"})
        self.assertEqual((allowed["org"], allowed["team"]), ("Acme EU", "Infra"))
        for body, message in (({"org": "Other"}, "org 'Other'"), ({"team": "Sales"}, "team 'Sales'")):
            with self.assertRaisesRegex(auth.AuthError, message) as raised:
                auth.pin_identity(self.caller, body)
            self.assertEqual(raised.exception.code, "identity")

    def test_with_auth_off_the_body_is_used(self):
        body = {"person": "anyone", "org": "Any", "team": "Any"}
        self.assertEqual(auth.pin_identity(auth.Caller.local(), body), body)

    def test_scopes_are_not_implied(self):
        writer = auth.Caller(token_id="t", person="p", org="o", team="t", scopes=("write",))
        writer.require("write")
        for scope in ("read", "admin"):
            with self.assertRaises(auth.AuthError) as raised:
                writer.require(scope)
            self.assertEqual(raised.exception.status, 403)


class TokenCommandTest(TokenCase):
    def run_cli(self, *argv):
        out, err = [], io.StringIO()
        code = cli.run(
            ["token", *argv],
            environ={"AGENT_MEMORY_SERVER_DATA": str(self.data), "AGENT_MEMORY_EMBEDDER": "openai"},
            out=out.append,
            err=err,
        )
        return code, out, err.getvalue()

    def test_create_prints_the_secret_once_and_list_never_does(self):
        code, out, _ = self.run_cli(
            "create", "--person", "miguel", "--org", "Acme", "--team", "Platform",
            "--scopes", "read,write", "--allow-team", "Infra", "--label", "laptop",
        )
        self.assertEqual(code, 0)
        secret = out[1]
        self.assertTrue(secret.startswith("am_"))
        token_id = out[0].split()[1]
        caller = auth.Caller.from_row(self.store.token_for_secret(secret))
        self.assertEqual((caller.person, caller.scopes, caller.allowed_teams), ("miguel", ("read", "write"), ("Infra",)))
        code, listed, _ = self.run_cli("list")
        self.assertEqual(code, 0)
        self.assertIn(token_id, listed[0])
        self.assertIn("[laptop]", listed[0])
        self.assertNotIn(secret, "\n".join(listed))
        self.assertNotIn(auth.hash_secret(secret), "\n".join(listed))

    def test_create_refuses_bad_input_and_an_existing_person(self):
        base = ("create", "--person", "miguel", "--org", "Acme", "--team", "Platform")
        self.assertEqual(self.run_cli(*base)[0], 0)
        code, _, err = self.run_cli(*base)
        self.assertEqual(code, 1)
        self.assertIn("--same-person", err)
        self.assertEqual(self.run_cli(*base, "--same-person")[0], 0)
        self.assertIn("unknown scope", self.run_cli(*base, "--scopes", "root")[2])
        self.assertIn("single path segment", self.run_cli("create", "--person", "a/b", "--org", "A", "--team", "T")[2])
        self.assertIn("line breaks", self.run_cli(*base, "--same-person", "--label", "a\nb")[2])
        self.assertIn("at most 64", self.run_cli(*base, "--same-person", "--label", "x" * 65)[2])

    def test_revoke(self):
        _, out, _ = self.run_cli("create", "--person", "miguel", "--org", "Acme", "--team", "Platform")
        token_id = out[0].split()[1]
        self.assertEqual(self.run_cli("revoke", token_id)[:2], (0, ["revoked 1 token"]))
        self.assertEqual(self.run_cli("revoke", token_id)[0], 1)
        self.assertIn("revoked", self.run_cli("list")[1][0])

    def test_create_with_an_expiry_and_list_it(self):
        base = ("create", "--person", "miguel", "--org", "Acme", "--team", "Platform", "--label", "ci")
        code, out, _ = self.run_cli(*base, "--expires", "90d")
        self.assertEqual(code, 0)
        self.assertIn(", expires 2", out[0])
        expires = self.store.token_for_secret(out[1])["expires_at"]
        self.assertGreater(auth.parse_time(expires), datetime.now(timezone.utc) + timedelta(days=89))
        code, out, _ = self.run_cli("create", "--person", "ana", "--org", "Acme", "--team", "Platform")
        self.assertIn("no expiry", out[0])
        self.assertIsNone(self.store.token_for_secret(out[1])["expires_at"])
        code, _, err = self.run_cli("create", "--person", "bo", "--org", "Acme", "--team", "Platform", "--expires", "1w")
        self.assertEqual(code, 1)
        self.assertIn("<n>h, <n>d or never", err)
        _, listed, _ = self.run_cli("list")
        line = {row.split()[1]: row for row in listed}
        self.assertRegex(line["miguel"], r"\[ci\]  manual  expires 2\S+  never used  active$")
        self.assertRegex(line["ana"], r"manual  no expiry  never used  active$")

    def test_list_shows_expired_children_resources_and_last_use(self):
        parent_id, _ = self.mint(expires_at=PAST)
        child_id, _ = self.mint(scopes=("read",), label="cursor", parent_id=parent_id)
        token_id, _ = self.mint(person="ana", resource="/mcp", source="oauth")
        self.store.token_used(token_id, now="2026-12-05T10:00:00+00:00")
        _, listed, _ = self.run_cli("list")
        # Rows made in the same second sort by id, so find each by its id.
        line = {row.split()[0]: row for row in listed}
        self.assertTrue(line[parent_id].endswith("expired 2000-01-01T00:00:00+00:00"))
        self.assertIn(f"child child of {parent_id}  expires 2000-01-01T00:00:00+00:00", line[child_id])
        self.assertTrue(line[child_id].endswith("expired 2000-01-01T00:00:00+00:00"))
        self.assertIn("oauth for /mcp  no expiry  used 2026-12-05T10:00:00+00:00  active", line[token_id])

    def test_revoke_a_person(self):
        base = ("create", "--org", "Acme", "--team", "Platform")
        self.run_cli(*base, "--person", "miguel")
        self.run_cli(*base, "--person", "miguel", "--same-person")
        self.run_cli(*base, "--person", "ana")
        self.assertEqual(self.run_cli("revoke", "--person", "miguel")[:2], (0, ["revoked 2 tokens"]))
        code, _, err = self.run_cli("revoke", "--person", "miguel")
        self.assertEqual(code, 1)
        self.assertIn("no active token for miguel", err)
        self.assertEqual(self.run_cli("revoke")[0], 2)
        self.assertEqual(self.run_cli("revoke", "t_x", "--person", "ana")[0], 2)
        self.assertEqual(sum(1 for line in self.run_cli("list")[1] if line.endswith("active")), 1)

    def test_token_commands_need_no_embedder(self):
        # AGENT_MEMORY_EMBEDDER=openai would stop serve and reindex; token doesn't load a model.
        self.assertEqual(self.run_cli("list")[:2], (0, ["no tokens"]))


if __name__ == "__main__":
    unittest.main()

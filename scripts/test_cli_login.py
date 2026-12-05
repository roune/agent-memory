#!/usr/bin/env python3
"""agent-memory login, logout and setup-token, and connect --sign-in (docs/sso-plan.md, C1).

Standard library only. The stub server plays an agent-memory server with
sign-in on: its authorize endpoint signs the person in at once and answers
with the code. A fake browser follows that answer to the CLI's loopback
listener, or, for --no-browser, reads the code page and pastes its text.
"""

import contextlib
import io
import os
import re
import sys
import tempfile
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import mcp_local
import server_client
import signin_client
from agent_memory import cli
from stub_server import StubServer


class LoginCase(unittest.TestCase):
    """A temporary HOME, a stub server with sign-in, and a browser that does what the person would."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        state = Path(self.tmp.name) / "state"
        self.home.mkdir()
        state.mkdir()
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home), "AGENT_MEMORY_DIR": str(state)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = self.home / ".config" / "agent-memory"
        self.stub = self.make_stub()
        self.opened = []
        for target, value in (("has_browser", lambda: True), ("webbrowser.open", self.browser)):
            patch = mock.patch(f"signin_client.{target}", value)
            patch.start()
            self.addCleanup(patch.stop)

    def make_stub(self, **kwargs):
        stub = StubServer(token="am_manual", **kwargs)
        stub.signin = True
        self.addCleanup(stub.close)
        return stub

    def browser(self, address):
        """The person's browser: the server signs them in, and its redirect lands on the CLI's listener."""
        self.opened.append(address)
        with urllib.request.urlopen(address, timeout=5) as response:
            response.read()
        return True

    def run_cli(self, *argv, paste=False):
        """(exit code, stdout, stderr) of agent-memory <argv>. paste: answer the code prompt as the person would."""
        out, err = io.StringIO(), io.StringIO()

        def person_pastes(prompt):
            address = re.search(r"^(http://\S+/oauth/authorize\?\S+)$", out.getvalue() + err.getvalue(), re.M).group(1)
            with urllib.request.urlopen(address, timeout=5) as response:
                page = response.read().decode()
            return re.search(r'<p class="code">([^<]*)</p>', page).group(1)

        args = cli.build_parser().parse_args(list(argv))
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            stack.enter_context(mock.patch("builtins.input", person_pastes if paste else self.no_prompt))
            code = args.func(args)
        return code, out.getvalue(), err.getvalue()

    def no_prompt(self, prompt):
        raise AssertionError(f"asked {prompt!r} without --no-browser")

    def asked(self):
        """The last authorize request's parameters."""
        return self.stub.authorizations[-1]

    def sign_in_state(self):
        return signin_client.read_state()

    def connect_signed_in(self, *extra):
        code, out, err = self.run_cli("connect", "--url", self.stub.url, "--sign-in", *extra)
        self.assertEqual(code, 0, out + err)
        return out

    def give_read_child(self, token):
        """read-tokens.json holds a read-only child of token, as connect --editor leaves it."""
        minted = server_client.Client(self.stub.url, token).mint_token("agent-memory-mcp")
        mcp_local.save_read_tokens({self.stub.url: {"token": minted["token"], "token_id": minted["id"], "minted": True}})
        return minted["token"]


class SignInFlowTest(LoginCase):
    def test_connect_sign_in_with_the_browser(self):
        out = self.connect_signed_in()
        token = server_client.read_tokens()[self.stub.url]
        self.assertTrue(token.startswith("am_signin"))
        self.assertNotIn(token, (self.config / "servers.toml").read_text())
        asked = self.asked()
        self.assertEqual(asked["client_id"], "agent-memory-cli")
        self.assertRegex(asked["redirect_uri"], r"^http://127\.0\.0\.1:\d+/callback$")
        self.assertEqual((asked["code_challenge_method"], asked["resource"], asked["scope"]), ("S256", self.stub.url, "read write"))
        self.assertNotIn("lifetime", asked)
        self.assertNotIn(token, self.opened[0], "the token never travels in a URL")
        self.assertIn(f"signed in to default ({self.stub.url}) as tester in Org, team Team, member; read and write, until ", out)
        entry = self.sign_in_state()[self.stub.url]
        self.assertEqual((entry["token_id"], entry["source"]), ("t_signin1", "signin"))
        self.assertNotIn("lifetime", entry)

    def test_a_pasted_code_with_no_browser(self):
        code, out, err = self.run_cli("connect", "--url", self.stub.url, "--sign-in", "--no-browser", paste=True)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.asked()["redirect_uri"], self.stub.url + "/oauth/code")
        self.assertEqual(self.opened, [], "no browser opens with --no-browser")
        self.assertTrue(server_client.read_tokens()[self.stub.url].startswith("am_signin"))

    def test_a_pasted_code_for_another_sign_in_is_refused(self):
        def wrong(prompt):
            return "code_x#not-this-state"

        args = cli.build_parser().parse_args(["connect", "--url", self.stub.url, "--sign-in", "--no-browser"])
        with contextlib.redirect_stdout(io.StringIO()), mock.patch("builtins.input", wrong):
            with self.assertRaisesRegex(SystemExit, "isn't the code for this sign-in"):
                args.func(args)
        self.assertFalse((self.config / "tokens").exists())

    def test_a_wrong_state_or_issuer_or_an_error_is_refused_and_nothing_is_written(self):
        for changes, words in (
            ({"state": "another"}, "another state"),
            ({"iss": "https://evil.example"}, "another issuer"),
            ({"error": "access_denied", "error_description": "a reader can't write"}, "didn't finish: a reader can't write"),
        ):
            with self.subTest(changes=changes):
                self.stub.authorize_changes = changes
                with self.assertRaisesRegex(SystemExit, words):
                    self.run_cli("connect", "--url", self.stub.url, "--sign-in")
                self.assertFalse((self.config / "tokens").exists())
                self.assertEqual(self.stub.signed_in, {})

    def test_an_issuer_or_endpoint_on_another_origin_is_refused(self):
        for changes, words in (
            ({"issuer": "https://evil.example"}, "on another origin"),
            ({"token_endpoint": "https://evil.example/oauth/token"}, "token_endpoint isn't on the server itself"),
            ({"code_challenge_methods_supported": ["plain"]}, "doesn't offer PKCE"),
        ):
            with self.subTest(changes=changes):
                self.stub.metadata_changes = changes
                with self.assertRaisesRegex(SystemExit, words):
                    self.run_cli("connect", "--url", self.stub.url, "--sign-in")
                self.assertEqual(self.stub.authorizations, [], "the browser never opens")

    def test_a_server_without_sign_in(self):
        self.stub.signin = False
        with self.assertRaisesRegex(SystemExit, "has no sign-in"):
            self.run_cli("connect", "--url", self.stub.url, "--sign-in")

    def test_connect_without_a_token_names_sign_in(self):
        with self.assertRaisesRegex(SystemExit, "has sign-in: add --sign-in"):
            self.run_cli("connect", "--url", self.stub.url)

    def test_sign_in_and_token_stdin_dont_go_together(self):
        with self.assertRaisesRegex(SystemExit, "don't go together"):
            self.run_cli("connect", "--url", self.stub.url, "--sign-in", "--token-stdin")
        with self.assertRaisesRegex(SystemExit, "go with --sign-in"):
            self.run_cli("connect", "--url", self.stub.url, "--lifetime", "30d")

    def test_server_add_sign_in(self):
        self.connect_signed_in()
        other = self.make_stub()
        code, out, err = self.run_cli("server", "add", "acme", "--url", other.url, "--sign-in")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(server_client.read_routing().servers["acme"], other.url)
        self.assertTrue(server_client.read_tokens()[other.url].startswith("am_signin"))
        self.assertIn(f"signed in to acme ({other.url})", out)


class LoginTest(LoginCase):
    def test_the_lifetime_is_remembered_per_server(self):
        self.connect_signed_in("--lifetime", "30d")
        self.assertEqual(self.asked()["lifetime"], "30d")
        self.assertEqual(self.sign_in_state()[self.stub.url]["lifetime"], "30d")
        code, out, err = self.run_cli("login")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.asked()["lifetime"], "30d")
        self.run_cli("login", "--lifetime", "Never")
        self.assertEqual(self.asked()["lifetime"], "never")
        self.assertEqual(self.sign_in_state()[self.stub.url]["lifetime"], "never")
        self.assertIsNone(self.sign_in_state()[self.stub.url]["expires_at"])
        with self.assertRaisesRegex(SystemExit, "a lifetime is"):
            self.run_cli("login", "--lifetime", "soon")

    def test_login_revokes_the_earlier_sign_in_token_and_replaces_the_read_child(self):
        self.connect_signed_in()
        first = server_client.read_tokens()[self.stub.url]
        child = self.give_read_child(first)
        code, out, err = self.run_cli("login")
        self.assertEqual(code, 0, out + err)
        second = server_client.read_tokens()[self.stub.url]
        self.assertNotEqual(first, second)
        self.assertIn(first, self.stub.revoked)
        self.assertIn(child, self.stub.revoked)
        held = mcp_local.read_token_entries()[self.stub.url]
        self.assertNotEqual(held["token"], child)
        self.assertTrue(held["minted"])
        self.assertIn("read token for default is replaced", out)
        # The new child works; the old one doesn't.
        self.assertEqual(server_client.Client(self.stub.url, held["token"]).whoami()["person"], "tester")
        with self.assertRaises(server_client.ServerError):
            server_client.Client(self.stub.url, child).whoami()

    def test_login_over_a_hand_made_token_keeps_it_and_says_so(self):
        self.stub.token_source = "manual"
        with mock.patch.object(sys, "stdin", io.StringIO("am_manual\n")):
            code, out, err = self.run_cli("connect", "--url", self.stub.url, "--token-stdin")
        self.assertEqual(code, 0, out + err)
        code, out, err = self.run_cli("login")
        self.assertEqual(code, 0, out + err)
        self.assertIn("the manual token this replaces", out)
        self.assertIn("still works until it is revoked", out)
        self.assertNotIn("am_manual", self.stub.revoked)
        self.assertTrue(server_client.read_tokens()[self.stub.url].startswith("am_signin"))

    def test_login_names_a_server_that_isnt_configured(self):
        self.connect_signed_in()
        with self.assertRaisesRegex(SystemExit, "there is no server 'nowhere'"):
            self.run_cli("login", "nowhere")


class SetupTokenTest(LoginCase):
    def test_setup_token_prints_a_token_and_writes_nothing(self):
        code, out, err = self.run_cli("setup-token", self.stub.url)
        self.assertEqual(code, 0, err)
        token = out.strip()
        self.assertEqual(out, token + "\n", "stdout holds the token alone, for a pipe")
        self.assertTrue(token.startswith("am_signin"))
        self.assertIn("isn't saved anywhere", err)
        self.assertEqual((self.asked()["purpose"], self.asked()["scope"]), ("setup", "read"))
        self.assertNotIn("lifetime", self.asked(), "the server's setup default (a year) applies")
        self.assertEqual(self.stub.signed_in[token]["source"], "setup")
        self.assertFalse(self.config.exists() and any(self.config.iterdir()), "nothing is written")

    def test_write_and_a_lifetime(self):
        code, out, err = self.run_cli("setup-token", self.stub.url, "--write", "--lifetime", "30d")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.asked()["scope"], self.asked()["lifetime"]), ("read write", "30d"))


class LogoutTest(LoginCase):
    def test_logout_revokes_the_token_and_its_child_and_removes_both(self):
        self.connect_signed_in("--lifetime", "7d")
        token = server_client.read_tokens()[self.stub.url]
        child = self.give_read_child(token)
        code, out, err = self.run_cli("logout")
        self.assertEqual(code, 0, out + err)
        self.assertIn(token, self.stub.revoked)
        self.assertIn(child, self.stub.revoked)
        self.assertNotIn(self.stub.url, server_client.read_tokens())
        self.assertEqual(mcp_local.read_token_entries(), {})
        self.assertEqual(self.sign_in_state(), {self.stub.url: {"lifetime": "7d"}}, "the lifetime chosen is kept")
        self.assertIn(f"signed out of default ({self.stub.url})", out)
        self.assertIn("revoked its read-only token and the token", out)
        code, out, err = self.run_cli("logout")
        self.assertIn("no token is saved", out)


class EndingTest(LoginCase):
    def test_a_warning_before_the_end_in_server_list(self):
        self.connect_signed_in("--lifetime", "2d")
        code, out, err = self.run_cli("server", "list")
        self.assertEqual(code, 0, out + err)
        self.assertIn("token until ", out)
        self.assertRegex(err, r"your sign-in to default \(.*\) ends on \d{4}-\d\d-\d\d: run agent-memory login to renew it")

    def test_no_warning_far_from_the_end_and_none_for_no_end(self):
        self.connect_signed_in("--lifetime", "90d")
        self.assertEqual(signin_client.ending({self.stub.url: "default"}), [])
        self.run_cli("login", "--lifetime", "never")
        self.assertEqual(signin_client.ending({self.stub.url: "default"}), [])
        code, out, err = self.run_cli("server", "list")
        self.assertIn("token with no end date", out)

    def test_an_ended_sign_in_names_the_command(self):
        ended = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        signin_client.write_state({"https://acme.example": {"expires_at": ended, "source": "signin"}})
        lines = signin_client.ending({"https://acme.example": "acme"})
        self.assertEqual(len(lines), 1)
        self.assertIn("ended on", lines[0])
        self.assertIn("run agent-memory login acme", lines[0])

    def test_an_expired_token_names_login(self):
        # The server's own words say how to renew; the CLI passes them on.
        said = "this token expired at 2026-01-01T00:00:00+00:00; sign in again with agent-memory login"
        error = server_client.ServerError(401, said, {"error": said, "code": "expired"})
        self.assertEqual(server_client.explain(error), said + ".")
        other = server_client.ServerError(401, "unknown or revoked token", {"error": "unknown or revoked token"})
        self.assertIn("Run agent-memory login", server_client.explain(other))


class SignInStateTest(LoginCase):
    def test_sign_in_json_is_private_and_survives_a_bad_file(self):
        self.connect_signed_in()
        path = self.config / signin_client.STATE_FILE
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.write_text("not json", encoding="utf-8")
        self.assertEqual(signin_client.read_state(), {})
        self.assertEqual(signin_client.ending({self.stub.url: "default"}), [])


if __name__ == "__main__":
    unittest.main()

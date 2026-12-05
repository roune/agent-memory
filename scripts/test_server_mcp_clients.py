#!/usr/bin/env python3
"""MCP clients (docs/sso-plan.md, S3b): refresh tokens, registration, registered and blocked clients.

Needs the server extra (scripts/test-server); under the plain python3 these
tests are skipped. They build on test_server_mcp_auth's McpCase: the fake
provider, and a local server standing in for the apps' hosts.
"""

import asyncio
import base64
import html
import re
import sys
import unittest
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from agent_memory_server import clients, grants, members
from test_server_mcp_auth import APP, APP_REDIRECT, HAVE_SERVER, MCP, PUBLIC, McpCase, query_of

if HAVE_SERVER:
    from agent_memory_server import cli


class ClientCase(McpCase):
    def refresh(self, refresh_token, client_id=APP, **extra):
        data = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh_token, **extra}
        return self.client.post("/oauth/token", data={k: v for k, v in data.items() if v is not None})

    def run_host(self, *argv):
        lines = []
        environ = {
            "AGENT_MEMORY_SERVER_DATA": str(self.settings.db_path.parent),
            "AGENT_MEMORY_PUBLIC_URL": PUBLIC,
        }
        code = cli.run(list(argv), environ=environ, out=lines.append)
        return code, lines

    def answer_with(self, page, lifetime, action="allow"):
        data = {name: html.unescape(value) for name, value in re.findall(r'name="(pending|value|step)" value="([^"]+)"', page.text)}
        data.update(action=action, lifetime=lifetime)
        return self.client.post("/oauth/consent", data=data, headers={"Origin": PUBLIC})


@unittest.skipUnless(HAVE_SERVER, "needs the server extra (scripts/test-server)")
class RefreshTest(ClientCase):
    def test_rotation(self):
        first = self.token()
        self.assertTrue(first["refresh_token"].startswith("amr_"))
        second = self.refresh(first["refresh_token"])
        self.assertEqual(second.status_code, 200, second.text)
        second = second.json()
        self.assertNotEqual(second["refresh_token"], first["refresh_token"])
        self.assertEqual(second["scope"], "read")
        self.assertTrue(3500 < second["expires_in"] <= 3600)
        self.assertEqual(self.mcp(second["access_token"]).status_code, 200)
        third = self.refresh(second["refresh_token"])
        self.assertEqual(third.status_code, 200, third.text)
        # One audit row for the sign-in's first token; refreshes add none.
        created = self.sql("SELECT * FROM audit WHERE action = 'token_created'")
        self.assertEqual(len(created), 1)

    def test_a_reused_refresh_token_revokes_its_family_and_its_access_tokens(self):
        first = self.token()
        second = self.refresh(first["refresh_token"]).json()
        reused = self.refresh(first["refresh_token"])
        self.assertEqual(reused.json()["error"], "invalid_grant")
        self.assertIn("already used", reused.json()["error_description"])
        self.assertEqual(self.refresh(second["refresh_token"]).json()["error"], "invalid_grant")
        self.assertEqual(self.mcp(first["access_token"]).status_code, 401)
        self.assertEqual(self.mcp(second["access_token"]).status_code, 401)
        self.assertIn("refresh_reused", [row["action"] for row in self.sql("SELECT action FROM audit")])

    def test_a_refresh_after_the_member_is_removed(self):
        first = self.token()
        members.remove(self.store, "alice", "miguel")
        self.assertEqual(self.refresh(first["refresh_token"]).json()["error"], "invalid_grant")

    def test_a_refresh_after_signing_out_everywhere(self):
        first = self.token()
        members.sign_out_everywhere(self.store, "alice", "miguel")
        self.assertEqual(self.refresh(first["refresh_token"]).json()["error"], "invalid_grant")

    def test_a_refresh_after_the_client_is_blocked(self):
        first = self.token()
        clients.set_status(self.store, APP, "blocked", "miguel")
        refused = self.refresh(first["refresh_token"])
        self.assertEqual((refused.status_code, refused.json()["error"]), (401, "invalid_client"))
        self.assertEqual(self.mcp(first["access_token"]).status_code, 401)

    def test_a_refresh_after_the_grant_is_withdrawn(self):
        first = self.token()
        grants.withdraw(self.store, self.sql("SELECT id FROM oauth_grant")[0]["id"], "alice")
        self.assertEqual(self.refresh(first["refresh_token"]).json()["error"], "invalid_grant")

    def test_a_family_ends_at_the_lifetime_chosen_on_the_consent_page(self):
        page = self.authorize()
        self.assertIn('name="lifetime"', page.text)
        self.assertIn('<option value="30d" selected>', page.text)
        code = self.code(self.at_provider(self.where(self.answer_with(page, "1h"))))
        body = self.exchange(code).json()
        self.assertLessEqual(body["expires_in"], 3600)
        self.assertEqual(self.sql("SELECT lifetime FROM oauth_grant")[0]["lifetime"], "1h")
        self.sql_write("UPDATE refresh_token SET ends_at = '2000-01-01T00:00:00+00:00'")
        ended = self.refresh(body["refresh_token"]).json()
        self.assertEqual(ended["error"], "invalid_grant")
        self.assertIn("ended", ended["error_description"])

    def test_a_remembered_grant_keeps_its_lifetime(self):
        page = self.authorize()
        self.code(self.at_provider(self.where(self.answer_with(page, "7d"))))
        again = self.authorize()
        self.assertEqual(again.status_code, 302)
        self.exchange(query_of(again.headers["location"])["code"])
        from datetime import datetime

        rows = self.sql("SELECT ends_at, created_at FROM refresh_token")
        self.assertEqual(len(rows), 1)
        days = (datetime.fromisoformat(rows[0]["ends_at"]) - datetime.fromisoformat(rows[0]["created_at"])).total_seconds() / 86400
        self.assertAlmostEqual(days, 7, places=2)

    def test_never_has_no_end(self):
        page = self.authorize()
        body = self.exchange(self.code(self.at_provider(self.where(self.answer_with(page, "never"))))).json()
        self.assertIsNone(self.sql("SELECT ends_at FROM refresh_token")[0]["ends_at"])
        self.assertEqual(self.refresh(body["refresh_token"]).status_code, 200)

    def test_a_bad_lifetime_is_refused(self):
        self.assertEqual(self.answer_with(self.authorize(), "soon").status_code, 400)

    def test_a_wrong_scope_or_resource_doesnt_spend_the_refresh_token(self):
        first = self.token()
        self.assertEqual(self.refresh(first["refresh_token"], scope="write").json()["error"], "invalid_scope")
        self.assertEqual(self.refresh(first["refresh_token"], resource=PUBLIC).json()["error"], "invalid_target")
        self.assertEqual(self.refresh(first["refresh_token"], resource=MCP).status_code, 200)

    def test_revoking_a_refresh_token_ends_its_family(self):
        first = self.token()
        self.assertEqual(self.client.post("/oauth/revoke", data={"token": first["refresh_token"]}).status_code, 200)
        self.assertEqual(self.refresh(first["refresh_token"]).json()["error"], "invalid_grant")
        self.assertEqual(self.mcp(first["access_token"]).status_code, 401)

    def test_another_clients_refresh_token_is_unknown(self):
        first = self.token()
        self.assertEqual(self.refresh(first["refresh_token"], client_id="https://other.example/client.json").json()["error"], "invalid_grant")
        self.assertEqual(self.refresh(first["refresh_token"]).status_code, 200)

    def test_the_cli_gets_no_refresh_token_or_refresh_grant(self):
        refused = self.refresh("amr_x", client_id="agent-memory-cli")
        self.assertEqual(refused.json()["error"], "unsupported_grant_type")

    def test_ended_access_tokens_are_deleted_after_a_day(self):
        first = self.token()
        self.sql_write("UPDATE token SET expires_at = '2000-01-01T00:00:00+00:00' WHERE source = 'oauth'")
        self.refresh(first["refresh_token"])
        rows = self.sql("SELECT expires_at FROM token WHERE source = 'oauth'")
        self.assertEqual(len(rows), 1)
        self.assertGreater(rows[0]["expires_at"], "2001")

    def while_made(self, step):
        """Run step() right after the access token of the next request is made, before it is answered."""
        made = self.store.create_token

        def then(*args, **kwargs):
            found = made(*args, **kwargs)
            self.store.create_token = made
            step()
            return found

        self.store.create_token = then
        self.addCleanup(setattr, self.store, "create_token", made)

    def live_refresh_tokens(self):
        return self.sql("SELECT * FROM refresh_token WHERE revoked_at IS NULL AND rotated_at IS NULL")

    def test_a_sign_out_while_a_refresh_is_made_ends_it(self):
        first = self.token()
        self.while_made(lambda: members.sign_out_everywhere(self.store, "alice", "alice"))
        refused = self.refresh(first["refresh_token"])
        self.assertEqual(refused.json()["error"], "invalid_grant")
        self.assertIn("revoked while the token was being made", refused.json()["error_description"])
        self.assertEqual(self.live_refresh_tokens(), [])
        self.assertEqual(self.sql("SELECT * FROM token WHERE source = 'oauth' AND revoked_at IS NULL"), [])

    def test_a_withdrawal_while_a_refresh_is_made_ends_it(self):
        first = self.token()
        grant_id = self.sql("SELECT id FROM oauth_grant")[0]["id"]
        self.while_made(lambda: grants.withdraw(self.store, grant_id, "alice"))
        refused = self.refresh(first["refresh_token"])
        self.assertEqual(refused.json()["error"], "invalid_grant")
        self.assertEqual(self.live_refresh_tokens(), [])
        self.assertEqual(self.sql("SELECT * FROM token WHERE source = 'oauth' AND revoked_at IS NULL"), [])

    def test_a_sign_out_while_a_code_is_exchanged_starts_no_family(self):
        code = self.first_time()
        self.while_made(lambda: members.sign_out_everywhere(self.store, "alice", "alice"))
        refused = self.exchange(code)
        self.assertEqual(refused.json()["error"], "invalid_grant")
        self.assertEqual(self.sql("SELECT * FROM refresh_token"), [])

    def test_two_refreshes_with_one_token_at_once_end_the_family(self):
        first = self.token()

        def other_request_spends_it():
            row, reason = grants.check_refresh(self.store, first["refresh_token"], APP)
            self.assertIsNone(reason)
            self.sql_write(f"UPDATE refresh_token SET rotated_at = '2030-01-01T00:00:00+00:00' WHERE hash = '{row['hash']}'")

        self.while_made(other_request_spends_it)
        refused = self.refresh(first["refresh_token"])
        self.assertIn("already used", refused.json()["error_description"])
        self.assertEqual(self.live_refresh_tokens(), [])
        self.assertIn("refresh_reused", [row["action"] for row in self.sql("SELECT action FROM audit")])

    def test_a_refresh_that_fails_before_its_token_is_spent_can_be_tried_again(self):
        from store_core import StoreError

        first = self.token()
        made = self.store.create_token

        def busy(*args, **kwargs):
            self.store.create_token = made
            raise StoreError("database is locked")

        self.store.create_token = busy
        self.addCleanup(setattr, self.store, "create_token", made)
        failed = self.refresh(first["refresh_token"])
        self.assertEqual(failed.status_code, 500, failed.text)
        again = self.refresh(first["refresh_token"])
        self.assertEqual(again.status_code, 200, again.text)

    def test_a_reuse_after_the_rotated_token_was_swept(self):
        first = self.token()
        second = self.refresh(first["refresh_token"]).json()
        self.sql_write("DELETE FROM refresh_token WHERE rotated_at IS NOT NULL")
        reused = self.refresh(first["refresh_token"])
        self.assertIn("already used", reused.json()["error_description"])
        self.assertEqual(self.refresh(second["refresh_token"]).json()["error"], "invalid_grant")
        self.assertEqual(self.mcp(second["access_token"]).status_code, 401)
        # A made-up token naming no live family is just unknown, and ends nothing.
        made_up = "amr_" + "0" * grants.FAMILY_HEX + "_x"
        self.assertIn("unknown", self.refresh(made_up).json()["error_description"])

    def test_token_revoke_person_ends_their_refresh_tokens(self):
        first = self.token()
        code, lines = self.run_host("token", "revoke", "--person", "alice")
        self.assertEqual(code, 0, lines)
        self.assertEqual(self.refresh(first["refresh_token"]).json()["error"], "invalid_grant")
        self.assertEqual(self.live_refresh_tokens(), [])

    def test_revoke_checks_whose_token_it_is(self):
        first = self.token()
        other = "https://other.example/client.json"
        for token in (first["refresh_token"], first["access_token"]):
            refused = self.client.post("/oauth/revoke", data={"token": token, "client_id": other})
            self.assertEqual((refused.status_code, refused.json()["error"]), (401, "invalid_client"))
        self.assertEqual(self.mcp(first["access_token"]).status_code, 200)
        self.assertEqual(self.client.post("/oauth/revoke", data={"token": first["refresh_token"], "client_id": APP}).status_code, 200)
        self.assertEqual(self.mcp(first["access_token"]).status_code, 401)

    def sql_write(self, query):
        import sqlite3

        connection = sqlite3.connect(self.store.path)
        try:
            with connection:
                connection.execute(query)
        finally:
            connection.close()


@unittest.skipUnless(HAVE_SERVER, "needs the server extra (scripts/test-server)")
class RegistrationTest(ClientCase):
    def register(self, **metadata):
        body = {"client_name": "Self Registered", "redirect_uris": [APP_REDIRECT], "token_endpoint_auth_method": "none", **metadata}
        return self.client.post("/oauth/register", json={k: v for k, v in body.items() if v is not None})

    def test_refused_while_off(self):
        refused = self.register()
        self.assertEqual((refused.status_code, refused.json()["error"]), (403, "access_denied"))
        self.assertNotIn("registration_endpoint", self.client.get("/.well-known/oauth-authorization-server").json())

    def test_accepted_when_on_and_the_client_signs_in(self):
        members.set_setting(self.store, "registration", "on", "miguel")
        metadata = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertEqual(metadata["registration_endpoint"], PUBLIC + "/oauth/register")
        made = self.register()
        self.assertEqual(made.status_code, 201, made.text)
        client_id = made.json()["client_id"]
        self.assertTrue(client_id.startswith("amd_"))
        self.assertEqual(made.json()["token_endpoint_auth_method"], "none")
        page = self.authorize(client_id=client_id)
        self.assertIn("registered itself", page.text)
        self.assertIn("Self Registered", page.text)
        code = self.code(self.at_provider(self.where(self.answer(page))))
        body = self.exchange(code, client_id=client_id).json()
        self.assertEqual(self.mcp(body["access_token"]).status_code, 200)
        self.assertEqual(self.refresh(body["refresh_token"], client_id=client_id).status_code, 200)

    def test_a_confidential_registration_is_refused(self):
        members.set_setting(self.store, "registration", "on", "miguel")
        refused = self.register(token_endpoint_auth_method="client_secret_basic")
        self.assertEqual((refused.status_code, refused.json()["error"]), (400, "invalid_client_metadata"))

    def test_bad_redirect_uris_are_refused(self):
        members.set_setting(self.store, "registration", "on", "miguel")
        for uris in (["javascript:alert(1)"], [PUBLIC + "/oauth/code"], ["http://app.example/cb"], []):
            with self.subTest(uris=uris):
                self.assertEqual(self.register(redirect_uris=uris).json()["error"], "invalid_redirect_uri")

    def test_the_rate_limit(self):
        members.set_setting(self.store, "registration", "on", "miguel")
        for _ in range(10):
            self.assertEqual(self.register().status_code, 201)
        limited = self.register()
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.headers["retry-after"], "60")

    def test_a_registration_no_token_used_within_a_week_is_dropped(self):
        members.set_setting(self.store, "registration", "on", "miguel")
        old = self.register().json()["client_id"]
        used = self.register().json()["client_id"]
        clients.used(self.store, used)
        import sqlite3

        connection = sqlite3.connect(self.store.path)
        with connection:
            connection.execute("UPDATE oauth_client SET created_at = '2000-01-01T00:00:00+00:00'")
        connection.close()
        listed = [row["client_id"] for row in clients.list_clients(self.store)]
        self.assertNotIn(old, listed)
        self.assertIn(used, listed)

    def test_the_sdk_registers_itself(self):
        import httpx2
        from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider, TokenStorage
        from mcp.shared.auth import OAuthClientMetadata

        members.set_setting(self.store, "registration", "on", "miguel")

        class Memory(TokenStorage):
            tokens = client_info = None

            async def get_tokens(self):
                return self.tokens

            async def set_tokens(self, tokens):
                self.tokens = tokens

            async def get_client_info(self):
                return self.client_info

            async def set_client_info(self, client_info):
                self.client_info = client_info

        opened = {}
        test = self

        async def redirect_handler(url):
            opened["url"] = url

        async def callback_handler():
            parts = urlsplit(opened["url"])
            page = await asyncio.to_thread(test.client.get, parts.path + "?" + parts.query)
            back = await asyncio.to_thread(test.at_provider, test.where(await asyncio.to_thread(test.answer, page)))
            answer = query_of(test.where(back))
            return AuthorizationCodeResult(code=answer["code"], state=answer["state"], iss=answer.get("iss"))

        storage = Memory()
        auth = OAuthClientProvider(
            server_url=MCP,
            client_metadata=OAuthClientMetadata(
                redirect_uris=[APP_REDIRECT],
                client_name="SDK Client",
                token_endpoint_auth_method="none",
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
            ),
            storage=storage,
            redirect_handler=redirect_handler,
            callback_handler=callback_handler,
        )
        inner = self.app.app

        async def run():
            async with inner.router.lifespan_context(inner):
                async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app), base_url=PUBLIC, auth=auth) as http:
                    return await http.post(
                        "/mcp",
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
                        },
                        headers={"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"},
                    )

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(storage.client_info.client_id.startswith("amd_"))
        self.assertTrue(storage.tokens.refresh_token.startswith("amr_"))


@unittest.skipUnless(HAVE_SERVER, "needs the server extra (scripts/test-server)")
class RegisteredClientTest(ClientCase):
    def test_a_confidential_client_with_its_secret(self):
        code, lines = self.run_host("client", "add", "--name", "Team Editor", "--redirect-uri", APP_REDIRECT, "--confidential")
        self.assertEqual(code, 0, lines)
        client_id = lines[0].split()[-1]
        secret = lines[1].split()[-1]
        self.assertTrue(secret.startswith("amcs_"))
        self.assertNotIn(secret, str(self.sql("SELECT * FROM oauth_client")))
        page = self.authorize(client_id=client_id)
        self.assertIn("An owner registered this app", page.text)
        code_value = self.code(self.at_provider(self.where(self.answer(page))))
        refused = self.exchange(code_value, client_id=client_id)
        self.assertEqual((refused.status_code, refused.json()["error"]), (401, "invalid_client"))
        wrong = self.exchange(code_value, client_id=client_id, client_secret="amcs_wrong")
        self.assertEqual((wrong.status_code, wrong.json()["error"]), (401, "invalid_client"))
        basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
        data = {
            "grant_type": "authorization_code",
            "code": code_value,
            "redirect_uri": APP_REDIRECT,
            "code_verifier": self.verifier,
            "resource": MCP,
        }
        made = self.client.post("/oauth/token", data=data, headers={"Authorization": f"Basic {basic}"})
        self.assertEqual(made.status_code, 200, made.text)
        again = self.refresh(made.json()["refresh_token"], client_id=client_id, client_secret=secret)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(self.refresh(again.json()["refresh_token"], client_id=client_id).json()["error"], "invalid_client")
        # Revoking a confidential client's token takes its credentials.
        refused = self.client.post("/oauth/revoke", data={"token": again.json()["refresh_token"]})
        self.assertEqual((refused.status_code, refused.json()["error"]), (401, "invalid_client"))
        revoked = self.client.post(
            "/oauth/revoke", data={"token": again.json()["refresh_token"], "client_id": client_id, "client_secret": secret}
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)

    def test_basic_credentials_are_form_encoded(self):
        code, lines = self.run_host(
            "client", "add", "--name", "Team Editor", "--redirect-uri", APP_REDIRECT, "--confidential", "--client-id", "team:editor.v2"
        )
        self.assertEqual(code, 0, lines)
        secret = lines[1].split()[-1]
        page = self.authorize(client_id="team:editor.v2")
        code_value = self.code(self.at_provider(self.where(self.answer(page))))
        # RFC 6749 2.3.1: each part form-encoded, then base64; ':' in the client ID must be encoded.
        encoded = "".join(f"%{byte:02X}" for byte in secret.encode())
        basic = base64.b64encode(f"team%3Aeditor.v2:{encoded}".encode()).decode()
        data = {
            "grant_type": "authorization_code",
            "code": code_value,
            "redirect_uri": APP_REDIRECT,
            "code_verifier": self.verifier,
            "resource": MCP,
        }
        made = self.client.post("/oauth/token", data=data, headers={"Authorization": f"Basic {basic}"})
        self.assertEqual(made.status_code, 200, made.text)

    def test_a_public_client_with_a_pre_set_client_id(self):
        code, lines = self.run_host("client", "add", "--name", "Cursor", "--redirect-uri", APP_REDIRECT, "--client-id", "cursor-acme")
        self.assertEqual((code, lines), (0, ["registered cursor-acme"]))
        page = self.authorize(client_id="cursor-acme")
        body = self.exchange(self.code(self.at_provider(self.where(self.answer(page)))), client_id="cursor-acme").json()
        self.assertEqual(self.mcp(body["access_token"]).status_code, 200)
        self.assertEqual(
            self.exchange("x", client_id="cursor-acme", client_secret="anything").json()["error"], "invalid_client"
        )

    def test_add_refuses_what_it_should(self):
        for argv, words in (
            (("--redirect-uri", PUBLIC + "/oauth/code"), "on this server"),
            (("--redirect-uri", APP_REDIRECT, "--client-id", "https://x.example/c.json"), "client ID"),
            (("--redirect-uri", APP_REDIRECT, "--client-id", "agent-memory-cli"), "client ID"),
            (("--redirect-uri", "javascript:x"), "javascript"),
        ):
            with self.subTest(argv=argv):
                errors = []
                code = cli.run(
                    ["client", "add", "--name", "X", *argv],
                    environ={"AGENT_MEMORY_SERVER_DATA": str(self.settings.db_path.parent), "AGENT_MEMORY_PUBLIC_URL": PUBLIC},
                    out=errors.append,
                    err=_Lines(errors),
                )
                self.assertEqual(code, 1)
                self.assertIn(words, " ".join(errors))
        self.run_host("client", "add", "--name", "A", "--redirect-uri", APP_REDIRECT, "--client-id", "dup")
        self.assertEqual(self.run_host("client", "add", "--name", "A", "--redirect-uri", APP_REDIRECT, "--client-id", "dup")[0], 1)

    def test_list_and_remove(self):
        self.run_host("client", "add", "--name", "Cursor", "--redirect-uri", APP_REDIRECT, "--client-id", "cursor-acme")
        page = self.authorize(client_id="cursor-acme")
        body = self.exchange(self.code(self.at_provider(self.where(self.answer(page)))), client_id="cursor-acme").json()
        self.client.cookies.clear()
        self.token()
        code, lines = self.run_host("client", "list")
        self.assertEqual(code, 0)
        listed = "\n".join(lines)
        self.assertIn("cursor-acme  registered  'Cursor'  allowed  1 approved", listed)
        self.assertIn(f"{APP}  document  'Example App'", listed)
        self.assertEqual(self.run_host("client", "remove", "--client-id", "cursor-acme")[0], 0)
        self.assertEqual(self.mcp(body["access_token"]).status_code, 401)
        self.assertEqual(self.authorize(client_id="cursor-acme").status_code, 400)
        self.assertEqual(self.run_host("client", "remove", "--client-id", APP)[0], 1)


class _Lines:
    def __init__(self, lines):
        self.lines = lines

    def write(self, text):
        if text.strip():
            self.lines.append(text)

    def flush(self):
        pass


@unittest.skipUnless(HAVE_SERVER, "needs the server extra (scripts/test-server)")
class BlockedClientTest(ClientCase):
    def test_a_blocked_client_is_refused_and_its_tokens_end(self):
        first = self.token()
        code, lines = self.run_host("client", "block", "--client-id", APP)
        self.assertEqual(code, 0, lines)
        self.assertIn("1 grant(s) withdrawn", lines[0])
        self.assertEqual(self.mcp(first["access_token"]).status_code, 401)
        page = self.authorize()
        self.assertEqual(page.status_code, 403)
        self.assertIn("blocked", page.text)
        self.assertEqual(self.sql("SELECT * FROM oauth_grant WHERE withdrawn_at IS NULL"), [])
        self.assertEqual(self.run_host("client", "allow", "--client-id", APP)[0], 0)
        self.assertEqual(self.authorize().status_code, 200)

    def test_with_only_allowed_clients_an_unknown_client_gets_no_consent_page(self):
        members.set_setting(self.store, "mcp_clients", "allowed", "miguel")
        page = self.authorize()
        self.assertEqual(page.status_code, 403)
        self.assertIn("isn&#x27;t one yet", page.text)
        self.assertIn(APP, page.text)
        self.assertNotIn("Allow", page.text)
        self.assertEqual(self.fake.authorize_requests, [])
        # The client was recorded, so an admin can allow it.
        self.assertEqual(self.sql("SELECT kind, status FROM oauth_client"), [{"kind": "document", "status": ""}])
        self.run_host("client", "allow", "--client-id", APP)
        self.assertIn("Allow", self.authorize().text)

    def test_with_only_allowed_clients_a_registered_one_works(self):
        members.set_setting(self.store, "mcp_clients", "allowed", "miguel")
        self.run_host("client", "add", "--name", "Cursor", "--redirect-uri", APP_REDIRECT, "--client-id", "cursor-acme")
        self.assertEqual(self.authorize(client_id="cursor-acme").status_code, 200)

    def test_a_metadata_document_client_can_be_allowed_before_it_asks(self):
        members.set_setting(self.store, "mcp_clients", "allowed", "miguel")
        self.assertEqual(self.run_host("client", "allow", "--client-id", APP)[0], 0)
        page = self.authorize()
        self.assertEqual(page.status_code, 200)
        self.assertIn("Allow", page.text)
        self.assertEqual(self.sql("SELECT kind, status FROM oauth_client"), [{"kind": "document", "status": "allowed"}])

    def test_a_metadata_document_client_can_be_blocked_before_it_asks(self):
        self.assertEqual(self.run_host("client", "block", "--client-id", "https://other.example/client.json")[0], 0)
        page = self.authorize(client_id="https://other.example/client.json")
        self.assertEqual(page.status_code, 403)


if __name__ == "__main__":
    unittest.main()

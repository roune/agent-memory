#!/usr/bin/env python3
"""Okta zero-touch (docs/sso-plan.md, S5): an ID-JAG traded at /oauth/token for a read token for /mcp.

Needs the server extra (scripts/test-server); under the plain python3 these
tests are skipped. The ID-JAGs are signed by test_server_mcp_auth's fake
provider, the same one sign-in trusts.
"""

import sqlite3
import sys
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from agent_memory_server import clients, grants, members
from agent_memory_server.settings import Settings
from server_doubles import CLIENT_ID, ISSUER
from test_server_mcp_auth import APP, APP_REDIRECT, HAVE_SERVER, MCP, PUBLIC
from test_server_mcp_clients import ClientCase

if HAVE_SERVER:
    from starlette.testclient import TestClient

    from agent_memory_server import oidc
    from agent_memory_server.app import create_app
    from agent_memory_server.embedding import Embedding
    from agent_memory_server.qdrant import Qdrant
    from server_doubles import FakeQdrant, HashEmbedder

JWT_BEARER = "urn:ietf:params:oauth:grant-type:jwt-bearer"


@unittest.skipUnless(HAVE_SERVER, "needs the server extra (scripts/test-server)")
class AssertionTest(ClientCase):
    def setUp(self):
        super().setUp()
        self.environ = {
            "AGENT_MEMORY_SERVER_DATA": str(self.settings.db_path.parent),
            "AGENT_MEMORY_PUBLIC_URL": PUBLIC,
            "AGENT_MEMORY_OIDC_ISSUER": ISSUER,
            "AGENT_MEMORY_OIDC_CLIENT_ID": CLIENT_ID,
            "AGENT_MEMORY_OIDC_CLIENT_SECRET_FILE": self.settings.oidc_client_secret_file,
            "AGENT_MEMORY_EMA_ISSUER": ISSUER,
        }
        self.settings = Settings.from_env(self.environ)
        provider = oidc.Provider(ISSUER, CLIENT_ID, fetch=self.fake.fetch)
        embedding = Embedding(self.store, HashEmbedder(), Qdrant("http://qdrant:6333", transport=FakeQdrant()))
        self.app = create_app(self.settings, self.store, embedding, retry_seconds=0, provider=provider, documents=self.documents)
        self.client = TestClient(self.app, base_url=PUBLIC, follow_redirects=False)
        # Alice signed in once in the browser, which bound her provider account.
        members.admit(self.store, {"email": "alice@acme.test", "email_verified": True, "sub": "sub-alice"}, ISSUER)
        code, lines = self.run_host("client", "add", "--name", "Agent Platform", "--redirect-uri", APP_REDIRECT, "--confidential")
        self.assertEqual(code, 0, lines)
        self.platform, self.platform_secret = lines[0].split()[-1], lines[1].split()[-1]

    def id_jag(self, kid="k1", headers=None, **claims):
        now = int(time.time())
        body = {
            "aud": PUBLIC,
            "resource": MCP,
            "client_id": self.platform,
            "jti": uuid.uuid4().hex,
            "exp": now + 300,
            "nonce": None,
            "email": None,
            "email_verified": None,
            **claims,
        }
        return self.fake.id_token(kid=kid, headers={"typ": "oauth-id-jag+jwt", **(headers or {})}, **body)

    def present(self, assertion, client_id=None, secret=None, **extra):
        data = {
            "grant_type": JWT_BEARER,
            "assertion": assertion,
            "client_id": client_id or self.platform,
            "client_secret": self.platform_secret if secret is None else secret,
            **extra,
        }
        return self.client.post("/oauth/token", data={k: v for k, v in data.items() if v})

    def refused(self, response, error="invalid_grant", words=""):
        self.assertEqual(response.json().get("error"), error, response.text)
        self.assertIn(words, response.json().get("error_description", ""))
        self.assertNotIn("access_token", response.json())

    def test_a_valid_id_jag_from_a_confidential_registered_client(self):
        answer = self.present(self.id_jag(), resource=MCP, scope="read write")
        self.assertEqual(answer.status_code, 200, answer.text)
        body = answer.json()
        self.assertEqual((body["token_type"], body["scope"]), ("Bearer", "read"))
        self.assertNotIn("refresh_token", body, "the client asks the provider for a new ID-JAG instead")
        self.assertTrue(3500 < body["expires_in"] <= 3600)
        self.assertEqual(self.mcp(body["access_token"]).status_code, 200)
        row = self.sql("SELECT person, source, resource, scopes FROM token WHERE revoked_at IS NULL AND source = 'oauth'")[0]
        self.assertEqual((row["person"], row["source"], row["resource"]), ("alice", "oauth", "/mcp"))
        # A token for /mcp only: the /v1 API refuses it.
        whoami = self.client.get("/v1/whoami", headers={"Authorization": f"Bearer {body['access_token']}"})
        self.assertEqual(whoami.status_code, 401)

    def test_the_metadata_advertises_the_id_jag_profile(self):
        found = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertIn(JWT_BEARER, found["grant_types_supported"])
        self.assertEqual(found["authorization_grant_profiles_supported"], ["urn:ietf:params:oauth:grant-profile:id-jag"])

    def test_wrong_claims_are_refused(self):
        for claims, headers, words in (
            ({"aud": "https://other.example"}, None, "(aud)"),
            ({"aud": [PUBLIC, "https://other.example"]}, None, "(aud)"),
            ({"resource": PUBLIC}, None, "another resource"),
            ({"client_id": "someone-else"}, None, "(client_id)"),
            ({"iss": "https://evil.example"}, None, "another issuer"),
            ({}, {"typ": "JWT"}, "typ"),
            ({"sub": None}, None, "has no sub"),
            ({"jti": None}, None, "has no jti"),
            ({"exp": int(time.time()) - 600}, None, "expired"),
            ({"exp": int(time.time()) + 7200}, None, "lasts longer than 10 minutes"),
            ({"scope": "openid"}, None, "doesn't grant read"),
        ):
            with self.subTest(claims=claims, headers=headers):
                answer = self.present(self.id_jag(headers=headers, **claims))
                self.refused(answer, "invalid_scope" if "scope" in claims else "invalid_grant", words)
        reasons = [row["detail"] for row in self.sql("SELECT detail FROM audit WHERE action = 'id_jag_refused'")]
        self.assertEqual(len(reasons), 11)

    def test_the_specs_leeway_on_typ_and_resource(self):
        for claims, headers in (
            ({}, {"typ": "application/oauth-id-jag+jwt"}),
            ({"resource": None}, None),
            ({"resource": [MCP]}, None),
            ({"resource": MCP + "/"}, None),
        ):
            with self.subTest(claims=claims, headers=headers):
                answer = self.present(self.id_jag(headers=headers, **claims))
                self.assertEqual(answer.status_code, 200, answer.text)
        self.refused(self.present(self.id_jag(resource=[PUBLIC])), words="another resource")
        self.refused(self.present(self.id_jag(client_id=None)), words="has no client_id")

    def test_an_exchange_adds_no_audit_row_and_sweeps_old_tokens(self):
        before = len(self.sql("SELECT id FROM audit"))
        first = self.present(self.id_jag())
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(len(self.sql("SELECT id FROM audit")), before, "one an hour per person would fill the log")
        old = self.sql("SELECT id FROM token WHERE source = 'oauth'")[0]["id"]
        connection = sqlite3.connect(self.store.path)
        with connection:
            connection.execute("UPDATE token SET expires_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (old,))
        connection.close()
        self.assertEqual(self.present(self.id_jag()).status_code, 200)
        self.assertEqual(self.sql("SELECT id FROM token WHERE id = ?", old), [])
        self.assertEqual(self.sql("SELECT token_id FROM assertion_token WHERE token_id = ?", old), [])

    def test_a_block_or_a_removal_during_the_exchange_leaves_no_token(self):
        found = members.member_by_identity

        def then(change):
            def checked(*args):
                answer = found(*args)
                change()
                return answer

            return checked

        for change, error, words in (
            (lambda: clients.set_status(self.store, self.platform, "blocked", "miguel"), "unauthorized_client", "blocked"),
            (lambda: members.remove(self.store, "alice", "miguel"), "invalid_grant", "signed out or removed"),
        ):
            with self.subTest(words=words), mock.patch.object(members, "member_by_identity", then(change)):
                self.refused(self.present(self.id_jag()), error, words)
            self.assertEqual(self.sql("SELECT id FROM token WHERE source = 'oauth' AND revoked_at IS NULL"), [])
            clients.set_status(self.store, self.platform, "allowed", "miguel")

    def test_a_replay_at_the_same_moment_gives_one_token(self):
        made = [self.store.create_token("alice", "Acme", "Platform", ("read",), source="oauth", audit=False)[0] for _ in range(6)]
        answers = []
        start = threading.Barrier(len(made))

        def spend(token_id):
            start.wait()
            answers.append(grants.spend_assertion(self.store, "same-jti", "2999-01-01T00:00:00+00:00", token_id, self.platform, "alice"))

        threads = [threading.Thread(target=spend, args=(token_id,)) for token_id in made]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(answers, key=str), [None] + ["replay"] * 5)
        self.assertEqual(len(self.sql("SELECT id FROM token WHERE source = 'oauth' AND revoked_at IS NULL")), 1)

    def test_another_signer_is_refused(self):
        from cryptography.hazmat.primitives.asymmetric import rsa

        stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.refused(self.present(self.fake.id_token(signing_key=stranger, headers={"typ": "oauth-id-jag+jwt"}, aud=PUBLIC, resource=MCP, client_id=self.platform, jti="j", nonce=None)), words="signature")

    def test_a_replayed_jti_is_refused_and_its_token_revoked(self):
        assertion = self.id_jag()
        first = self.present(assertion)
        self.assertEqual(first.status_code, 200, first.text)
        self.refused(self.present(assertion), words="already used")
        self.assertEqual(len(self.sql("SELECT id FROM token WHERE source = 'oauth' AND revoked_at IS NULL")), 1)
        self.assertEqual(self.mcp(first.json()["access_token"]).status_code, 200, "the first token still works")

    def test_a_sub_that_never_signed_in(self):
        self.refused(self.present(self.id_jag(sub="sub-nobody")), words="sign in once in the browser")

    def test_a_retired_binding(self):
        members.rebind(self.store, "alice@acme.test")
        self.refused(self.present(self.id_jag()), words="replaced by another")

    def test_a_removed_member(self):
        first = self.present(self.id_jag()).json()["access_token"]
        members.remove(self.store, "alice", "miguel")
        self.refused(self.present(self.id_jag()), words="not an active member")
        self.assertEqual(self.mcp(first).status_code, 401, "removing her ended the token she had")

    def test_a_public_client_is_refused(self):
        assertion = self.id_jag(client_id=APP)
        answer = self.client.post("/oauth/token", data={"grant_type": JWT_BEARER, "assertion": assertion, "client_id": APP})
        self.refused(answer, "unauthorized_client", "confidential client")
        code, lines = self.run_host("client", "add", "--name", "Public Tool", "--redirect-uri", APP_REDIRECT)
        public = lines[0].split()[-1]
        answer = self.client.post(
            "/oauth/token", data={"grant_type": JWT_BEARER, "assertion": self.id_jag(client_id=public), "client_id": public}
        )
        self.refused(answer, "unauthorized_client", "confidential client")

    def test_a_wrong_secret_is_refused(self):
        answer = self.present(self.id_jag(), secret="amcs_wrong")
        self.assertEqual((answer.status_code, answer.json()["error"]), (401, "invalid_client"))

    def test_a_blocked_client_is_refused_and_its_tokens_end(self):
        first = self.present(self.id_jag()).json()
        clients.set_status(self.store, self.platform, "blocked", "miguel")
        answer = self.present(self.id_jag())
        self.assertEqual((answer.status_code, answer.json()["error"]), (401, "invalid_client"))
        self.assertEqual(self.mcp(first["access_token"]).status_code, 401)

    def test_only_the_client_revokes_its_token(self):
        token = self.present(self.id_jag()).json()["access_token"]
        self.client.post("/oauth/revoke", data={"token": token, "client_id": "agent-memory-cli"})
        self.assertEqual(self.mcp(token).status_code, 200, "another client can't revoke it")
        self.client.post("/oauth/revoke", data={"token": token})
        self.assertEqual(self.mcp(token).status_code, 200, "nor a request that names no client")
        self.client.post("/oauth/revoke", data={"token": token, "client_id": self.platform, "client_secret": self.platform_secret})
        self.assertEqual(self.mcp(token).status_code, 401)

    def test_off_without_the_ema_issuer(self):
        settings = Settings.from_env({name: value for name, value in self.environ.items() if name != "AGENT_MEMORY_EMA_ISSUER"})
        provider = oidc.Provider(ISSUER, CLIENT_ID, fetch=self.fake.fetch)
        embedding = Embedding(self.store, HashEmbedder(), Qdrant("http://qdrant:6333", transport=FakeQdrant()))
        app = create_app(settings, self.store, embedding, retry_seconds=0, provider=provider, documents=self.documents)
        client = TestClient(app, base_url=PUBLIC, follow_redirects=False)
        found = client.get("/.well-known/oauth-authorization-server").json()
        self.assertNotIn(JWT_BEARER, found["grant_types_supported"])
        self.assertNotIn("authorization_grant_profiles_supported", found)
        data = {"grant_type": JWT_BEARER, "assertion": self.id_jag(), "client_id": self.platform, "client_secret": self.platform_secret}
        self.assertEqual(client.post("/oauth/token", data=data).json()["error"], "unsupported_grant_type")


class StartTest(unittest.TestCase):
    def test_an_ema_issuer_that_isnt_the_oidc_issuer_is_refused_at_start(self):
        base = {
            "AGENT_MEMORY_PUBLIC_URL": PUBLIC,
            "AGENT_MEMORY_OIDC_ISSUER": ISSUER,
            "AGENT_MEMORY_OIDC_CLIENT_ID": CLIENT_ID,
            "AGENT_MEMORY_OIDC_CLIENT_SECRET_FILE": __file__,
        }
        other = Settings.from_env({**base, "AGENT_MEMORY_EMA_ISSUER": "https://acme.okta.com"})
        self.assertIn(
            f"AGENT_MEMORY_EMA_ISSUER must equal AGENT_MEMORY_OIDC_ISSUER ({ISSUER}), not https://acme.okta.com",
            other.signin_problems(),
        )
        self.assertEqual(Settings.from_env({**base, "AGENT_MEMORY_EMA_ISSUER": ISSUER}).signin_problems(), [])
        alone = Settings.from_env({"AGENT_MEMORY_EMA_ISSUER": ISSUER})
        self.assertEqual(alone.signin_problems(), ["AGENT_MEMORY_EMA_ISSUER needs sign-in: set AGENT_MEMORY_OIDC_ISSUER too"])


if __name__ == "__main__":
    unittest.main()

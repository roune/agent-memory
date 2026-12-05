#!/usr/bin/env python3
"""Tokens and MCP clients in the admin panel, and the account page (docs/sso-plan.md, A2).

Needs the server extra: scripts/test-server runs it. Under the plain python3
these tests are skipped.
"""

import html
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from agent_memory_server import clients, members
from test_server_admin import AdminCase
from test_server_oauth import HAVE_SERVER, PUBLIC, query_of

if HAVE_SERVER:
    from agent_memory_server import oauth

MCP = PUBLIC + "/mcp"
APP_REDIRECT = "http://127.0.0.1:3000/callback"
EDITOR = "team-editor"


class AccountCase(AdminCase):
    def setUp(self):
        super().setUp()
        # Everyone has signed in once.
        self.sql("UPDATE member SET status = 'active'")

    # The forms whose answer shows a secret carry a one-time value; post() reads it from the page, as a browser would.
    FORM_PAGES = {"/admin/tokens/create": "/admin/tokens", "/admin/clients/register": "/admin/clients"}

    def post(self, path, client=None, origin=PUBLIC, form=None, **fields):
        if path in self.FORM_PAGES and "once" not in fields:
            fields["once"] = self.once(path, client)
        return super().post(path, client=client, origin=origin, form=form, **fields)

    def once(self, path, client=None):
        page = (client or self.client).get(self.FORM_PAGES[path]).text
        found = re.search(r'name="once" value="([^"]+)"', page)
        return html.unescape(found.group(1)) if found else None

    def account_sign_in(self, person="alice", client=None):
        back = self.panel_sign_in(person, client=client, path="/account")
        self.assertEqual(back.headers["location"], PUBLIC + "/account")

    def account_post(self, path, client=None, **fields):
        client = client or self.client
        form = re.search(r'name="form" value="([^"]+)"', client.get("/account").text).group(1)
        return client.post(path, data={"form": form, **fields}, headers={"Origin": PUBLIC})

    def whoami(self, secret):
        return self.client.get("/v1/whoami", headers={"Authorization": f"Bearer {secret}"})

    def live(self, token_id):
        return not self.sql("SELECT revoked_at FROM token WHERE id = ?", token_id)[0][0]

    def made_token(self, page):
        self.assertEqual(page.status_code, 200, page.text)
        return html.unescape(re.search(r"<pre><code>(am_[^<]+)</code></pre>", page.text).group(1))

    def editor(self):
        clients.register(self.store, "Team editor", [APP_REDIRECT], client_id=EDITOR)

    def mcp_sign_in(self, person="alice"):
        """An MCP client's sign-in in a browser of its own: consent, the provider, the code, the token."""
        browser = self.browser()
        params = {
            "client_id": EDITOR,
            "redirect_uri": APP_REDIRECT,
            "response_type": "code",
            "code_challenge": oauth.challenge_of(self.verifier),
            "code_challenge_method": "S256",
            "state": "app-state",
            "resource": MCP,
            "scope": "read",
        }
        page = browser.get("/oauth/authorize", params=params)
        self.assertIn("Allow", page.text)
        data = {name: html.unescape(value) for name, value in re.findall(r'name="(pending|value|step)" value="([^"]+)"', page.text)}
        sent = browser.post("/oauth/consent", data={**data, "action": "allow"}, headers={"Origin": PUBLIC})
        back = browser.get(self.fake.authorize(self.where(sent), email=f"{person}@acme.test", sub=f"sub-{person}"))
        code = query_of(self.where(back))["code"]
        answer = browser.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": EDITOR,
                "code": code,
                "redirect_uri": APP_REDIRECT,
                "code_verifier": self.verifier,
                "resource": MCP,
            },
        )
        self.assertEqual(answer.status_code, 200, answer.text)
        return answer.json(), browser, params

    def refresh(self, refresh_token):
        return self.browser().post(
            "/oauth/token", data={"grant_type": "refresh_token", "client_id": EDITOR, "refresh_token": refresh_token}
        )

    def token_id_of(self, secret):
        return self.store.token_for_secret(secret, include_expired=True)["id"]


class PanelTokenTest(AccountCase):
    def test_a_token_made_in_the_panel_is_shown_once_and_works(self):
        self.panel_sign_in("ana")
        page = self.post("/admin/tokens/create", person="alice", label="laptop", scope=["read", "write"], lifetime="90d")
        secret = self.made_token(page)
        whoami = self.whoami(secret).json()
        self.assertEqual((whoami["person"], whoami["scopes"], whoami["source"], whoami["team"]), ("alice", ["read", "write"], "panel", "Platform"))
        self.assertIsNotNone(whoami["expires_at"])
        self.assertNotIn(secret, self.client.get("/admin/tokens").text)
        made = members.audit_log(self.store, action="token_created")[0]
        self.assertEqual((made["actor"], made["detail"]["person"], made["detail"]["source"]), ("ana", "alice", "panel"))
        # It follows the membership: a demotion narrows it, and removal stops it.
        members.change(self.store, "alice", role="reader")
        self.assertEqual(self.whoami(secret).json()["scopes"], ["read"])
        members.remove(self.store, "alice")
        self.assertEqual(self.whoami(secret).status_code, 401)

    def test_an_admin_cant_make_a_token_for_an_owner_an_admin_or_beyond_a_role(self):
        self.panel_sign_in("ana")
        for person, scopes in (("olga", ["read"]), ("miguel", ["read"]), ("ada", ["read"]), ("ana", ["read"]), ("bob", ["read", "write"])):
            with self.subTest(person=person, scopes=scopes):
                response = self.post("/admin/tokens/create", person=person, scope=scopes, lifetime="30d")
                self.assertEqual(response.status_code, 403, response.text)
                self.assertNotIn("<pre><code>am_", response.text)
        self.assertFalse(self.sql("SELECT 1 FROM token WHERE source = 'panel'"))
        self.assertEqual(self.post("/admin/tokens/create", person="bob", scope="admin").status_code, 403)
        self.assertEqual(self.post("/admin/tokens/create", person="bob", scope="read", lifetime="soon").status_code, 400)
        self.made_token(self.post("/admin/tokens/create", person="bob", scope="read"))
        # An invited member who never signed in gets none.
        members.invite(self.store, "cy@acme.test", "cy", "member", "Infra")
        self.assertEqual(self.post("/admin/tokens/create", person="cy", scope="read").status_code, 400)

    def test_an_owner_makes_one_for_anyone_but_the_first_owner(self):
        self.panel_sign_in("olga")
        self.made_token(self.post("/admin/tokens/create", person="ada", scope=["read", "write"]))
        self.made_token(self.post("/admin/tokens/create", person="olga", scope="read"))
        self.assertEqual(self.post("/admin/tokens/create", person="miguel", scope="read").status_code, 403)
        self.panel_sign_in("miguel")
        self.made_token(self.post("/admin/tokens/create", person="miguel", scope="read", lifetime="never"))

    def test_revoking_from_the_panel(self):
        alice, _ = self.store.create_token("alice", "Acme", "Platform", ("read",), source="signin")
        olga, _ = self.store.create_token("olga", "Acme", "Platform", ("read",), source="signin")
        ana, _ = self.store.create_token("ana", "Acme", "Platform", ("read",), source="signin")
        migrator, _ = self.store.create_token("migrator", "Acme", "Platform", ("read", "write", "admin"))
        self.panel_sign_in("ana")
        page = self.client.get("/admin/tokens").text
        self.assertIn(f'value="{alice}"', page)
        self.assertNotIn(f'value="{olga}"', page)
        for token_id in (olga, migrator):
            with self.subTest(token=token_id):
                self.assertEqual(self.post("/admin/tokens/revoke", token=token_id).status_code, 403)
                self.assertTrue(self.live(token_id))
        for token_id in (alice, ana):
            self.assertEqual(self.post("/admin/tokens/revoke", token=token_id).status_code, 302)
            self.assertFalse(self.live(token_id))
        self.assertEqual(members.audit_log(self.store, action="token_revoked")[0]["actor"], "ana")
        self.panel_sign_in("olga")
        self.assertEqual(self.post("/admin/tokens/revoke", token=migrator).status_code, 302)
        self.assertFalse(self.live(migrator))
        # Nobody but the first owner revokes the first owner's tokens.
        first, _ = self.store.create_token("miguel", "Acme", "Platform", ("read",), source="signin")
        self.assertEqual(self.post("/admin/tokens/revoke", token=first).status_code, 403)
        self.assertTrue(self.live(first))
        self.panel_sign_in("miguel")
        self.assertEqual(self.post("/admin/tokens/revoke", token=first).status_code, 302)
        self.assertFalse(self.live(first))

    def test_a_reload_makes_no_second_token(self):
        self.panel_sign_in("ana")
        once = self.once("/admin/tokens/create")
        self.made_token(self.post("/admin/tokens/create", person="bob", scope="read", once=once))
        again = self.post("/admin/tokens/create", person="bob", scope="read", once=once)
        self.assertEqual(again.status_code, 409)
        self.assertIn("already sent", again.text)
        self.assertNotIn("<pre><code>am_", again.text)
        self.assertEqual(len(self.sql("SELECT 1 FROM token WHERE source = 'panel'")), 1)
        self.assertEqual(self.post("/admin/tokens/create", person="bob", scope="read", once="made-up").status_code, 409)

    def test_revoking_an_apps_token_ends_its_sign_in(self):
        self.editor()
        for place in ("account", "panel"):
            with self.subTest(place=place):
                answer, _, _ = self.mcp_sign_in()
                token_id = self.token_id_of(answer["access_token"])
                if place == "account":
                    self.account_sign_in("alice")
                    response = self.account_post("/account/revoke", token=token_id)
                else:
                    self.panel_sign_in("ana")
                    response = self.post("/admin/tokens/revoke", token=token_id)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.refresh(answer["refresh_token"]).status_code, 400)
                self.assertFalse(self.sql("SELECT 1 FROM refresh_token WHERE revoked_at IS NULL AND rotated_at IS NULL"))

    def test_every_value_is_escaped(self):
        hostile = '<img src=x onerror="alert(1)">'
        clients.register(self.store, hostile, [APP_REDIRECT], client_id="hostile-app")
        self.store.create_token("alice", "Acme", "Platform", ("read",), label="<b>laptop</b>", source="signin")
        self.panel_sign_in("ana")
        for path in ("/admin/clients", "/admin/tokens", "/admin/tokens?done=<script>x</script>"):
            with self.subTest(path=path):
                page = self.client.get(path).text
                for raw in (hostile, "<b>laptop</b>", "<script>"):
                    self.assertNotIn(raw, page)
        self.assertIn("&lt;b&gt;laptop&lt;/b&gt;", self.client.get("/admin/tokens").text)
        self.account_sign_in("alice")
        page = self.client.get("/account?done=<script>x</script>").text
        self.assertNotIn("<b>laptop</b>", page)
        self.assertNotIn("<script>", page)


class ClientsPageTest(AccountCase):
    def test_a_client_registered_in_the_panel_shows_its_secret_once(self):
        self.panel_sign_in("ana")
        page = self.post(
            "/admin/clients/register", name="Team editor", redirect_uris=APP_REDIRECT + "\n", confidential="yes", client_id=EDITOR
        )
        self.assertEqual(page.status_code, 200, page.text)
        secret = re.search(r"<pre><code>(amcs_[^<]+)</code></pre>", page.text).group(1)
        listed = self.client.get("/admin/clients").text
        self.assertIn(EDITOR, listed)
        self.assertIn("registered here, confidential", listed)
        self.assertIn("127.0.0.1", listed)
        self.assertNotIn(secret, listed)
        self.assertTrue(clients.secret_ok(clients.get(self.store, EDITOR), secret))
        self.assertEqual(members.audit_log(self.store, action="client_registered")[0]["actor"], "ana")
        # A redirect URI on this server, or a client ID taken, saves nothing.
        refused = self.post("/admin/clients/register", name="Paste", redirect_uris=PUBLIC + "/oauth/code")
        self.assertEqual(refused.status_code, 400)
        self.assertIn("this server", html.unescape(refused.text))
        self.assertEqual(self.post("/admin/clients/register", name="Again", redirect_uris=APP_REDIRECT, client_id=EDITOR).status_code, 400)

    def test_a_reload_registers_no_second_client(self):
        self.panel_sign_in("ana")
        once = self.once("/admin/clients/register")
        made = self.post("/admin/clients/register", name="Team editor", redirect_uris=APP_REDIRECT, confidential="yes", once=once)
        self.assertIn("shown once", made.text)
        again = self.post("/admin/clients/register", name="Team editor", redirect_uris=APP_REDIRECT, confidential="yes", once=once)
        self.assertEqual(again.status_code, 409)
        self.assertNotIn("amcs_", again.text)
        self.assertEqual(len(self.sql("SELECT 1 FROM oauth_client WHERE kind = 'registered'")), 1)

    def test_blocking_a_client_from_the_panel_revokes_its_tokens(self):
        self.editor()
        answer, _, _ = self.mcp_sign_in()
        token_id = self.token_id_of(answer["access_token"])
        self.assertTrue(self.live(token_id))
        self.panel_sign_in("ana")
        self.assertIn("1</td>", self.client.get("/admin/clients").text)
        self.assertEqual(self.post("/admin/clients/block", client_id=EDITOR).status_code, 302)
        self.assertFalse(self.live(token_id))
        self.assertEqual(self.refresh(answer["refresh_token"]).status_code, 401)
        self.assertEqual(clients.get(self.store, EDITOR)["status"], "blocked")
        self.assertEqual(self.post("/admin/clients/allow", client_id=EDITOR).status_code, 302)
        self.assertEqual(clients.get(self.store, EDITOR)["status"], "allowed")
        self.assertEqual(self.post("/admin/clients/remove", client_id=EDITOR).status_code, 302)
        self.assertIsNone(clients.get(self.store, EDITOR))
        self.assertEqual(self.post("/admin/clients/block", client_id="nobody").status_code, 400)

    def test_a_document_client_can_be_blocked_before_it_asks_and_isnt_removed(self):
        self.panel_sign_in("ana")
        url = "https://app.example/oauth/client.json"
        self.assertEqual(self.post("/admin/clients/block", client_id=url).status_code, 302)
        page = self.client.get("/admin/clients").text
        self.assertIn("metadata document", page)
        self.assertNotIn("/admin/clients/remove", page)
        self.assertEqual(self.post("/admin/clients/remove", client_id=url).status_code, 400)


class AccountTest(AccountCase):
    def test_the_account_page_shows_a_person_their_own(self):
        mine, _ = self.store.create_token("alice", "Acme", "Platform", ("read", "write"), label="cli", source="signin")
        theirs, _ = self.store.create_token("bob", "Acme", "Platform", ("read",), label="bobs", source="signin")
        self.account_sign_in("alice")
        page = self.client.get("/account")
        self.assertEqual(page.status_code, 200, page.text)
        for text in ("alice@acme.test", "member", "Platform", f'value="{mine}"', "signin"):
            self.assertIn(text, page.text)
        self.assertNotIn(theirs, page.text)
        self.assertNotIn('href="/admin"', page.text)
        # A Reader has one too, and an admin's links to the panel.
        self.account_sign_in("bob")
        self.assertIn("reader", self.client.get("/account").text)
        self.account_sign_in("ana")
        self.assertIn('href="/admin"', self.client.get("/account").text)

    def test_a_person_revokes_their_own_and_nobody_elses(self):
        mine, _ = self.store.create_token("alice", "Acme", "Platform", ("read",), source="signin")
        theirs, _ = self.store.create_token("bob", "Acme", "Platform", ("read",), source="signin")
        self.account_sign_in("alice")
        self.assertEqual(self.account_post("/account/revoke", token=theirs).status_code, 403)
        self.assertTrue(self.live(theirs))
        self.assertEqual(self.account_post("/account/revoke", token=mine).status_code, 302)
        self.assertFalse(self.live(mine))
        self.assertEqual(members.audit_log(self.store, action="token_revoked")[0]["actor"], "alice")

    def test_withdrawing_a_connected_app_revokes_its_tokens_and_it_asks_again(self):
        self.editor()
        answer, browser, params = self.mcp_sign_in()
        token_id = self.token_id_of(answer["access_token"])
        # The same client in the same browser, signed in: no page this time.
        self.assertEqual(browser.get("/oauth/authorize", params=params).status_code, 302)
        self.account_sign_in("alice")
        page = self.client.get("/account").text
        self.assertIn("Team editor", page)
        grant = re.search(r'name="grant" value="([^"]+)"', page).group(1)
        # Bob can't withdraw it.
        other = self.browser()
        self.account_sign_in("bob", client=other)
        self.assertEqual(self.account_post("/account/withdraw", client=other, grant=grant).status_code, 403)
        self.assertTrue(self.live(token_id))
        self.assertEqual(self.account_post("/account/withdraw", grant=grant).status_code, 302)
        self.assertFalse(self.live(token_id))
        self.assertEqual(self.refresh(answer["refresh_token"]).status_code, 400)
        self.assertNotIn("Team editor", self.client.get("/account").text)
        again = browser.get("/oauth/authorize", params=params)
        self.assertEqual(again.status_code, 200)
        self.assertIn("Allow", again.text)

    def test_sign_out_everywhere_ends_every_token_and_session(self):
        self.editor()
        answer, _, _ = self.mcp_sign_in()
        cli = self.exchange(self.code(self.sign_in())).json()["access_token"]
        other = self.browser()
        self.account_sign_in("alice", client=other)
        self.account_sign_in("alice")
        response = self.account_post("/account/sign-out-everywhere")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("__Host-am_session=", response.headers["set-cookie"])
        self.assertFalse(self.sql("SELECT 1 FROM token WHERE person = 'alice' AND revoked_at IS NULL"))
        self.assertFalse(self.sql("SELECT 1 FROM browser_session WHERE person = 'alice' AND ended_at IS NULL"))
        self.assertEqual(self.whoami(cli).status_code, 401)
        self.assertEqual(self.refresh(answer["refresh_token"]).status_code, 400)
        self.assertIn('action="/oauth/consent"', other.get("/account").text)
        self.assertEqual(self.member("alice").status, "active")

    def test_the_rules(self):
        mine, _ = self.store.create_token("alice", "Acme", "Platform", ("read",), source="signin")
        self.account_sign_in("alice")
        form = re.search(r'name="form" value="([^"]+)"', self.client.get("/account").text).group(1)
        for origin, value in (("https://evil.example", form), (None, form), (PUBLIC, "wrong"), (PUBLIC, "é")):
            with self.subTest(origin=origin, value=value):
                headers = {"Origin": origin} if origin else {}
                response = self.client.post("/account/revoke", data={"form": value, "token": mine}, headers=headers)
                self.assertEqual(response.status_code, 403)
        self.assertTrue(self.live(mine))
        # A member removed while their browser session is live is refused at the next request, GET or POST.
        self.sql("UPDATE member SET status = 'removed' WHERE person = 'alice'")
        refused = self.client.get("/account")
        self.assertEqual(refused.status_code, 403)
        self.assertIn("another account", refused.text)
        refused = self.client.post("/account/revoke", data={"form": form, "token": mine}, headers={"Origin": PUBLIC})
        self.assertEqual(refused.status_code, 403)
        self.assertTrue(self.live(mine))
        self.sql("UPDATE member SET status = 'active' WHERE person = 'alice'")
        # Sign out ends this browser's session only.
        self.account_sign_in("bob")
        self.assertEqual(self.account_post("/account/sign-out").status_code, 302)
        self.assertIn('action="/oauth/consent"', self.client.get("/account").text)

    def test_someone_who_isnt_a_member_is_told_so_here(self):
        self.client.cookies.clear()
        page = self.client.get("/account")
        pending, value = self.form_values(page)
        sent = self.client.post("/oauth/consent", data={"pending": pending, "value": value, "action": "continue"}, headers={"Origin": PUBLIC})
        refused = self.client.get(self.fake.authorize(self.where(sent), email="eve@acme.test", sub="sub-eve"))
        self.assertEqual(refused.status_code, 403)
        self.assertIn("Can&#x27;t sign in to your account", refused.text)
        self.assertIn('href="/account"', refused.text)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""The admin panel and browser sessions (docs/sso-plan.md, A1), against a fake provider.

Needs the server extra: scripts/test-server runs it. Under the plain python3
these tests are skipped.
"""

import csv
import io
import re
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from agent_memory_server import auth, members
from test_server_oauth import HAVE_SERVER, LOOPBACK, PUBLIC, OAuthCase, query_of

if HAVE_SERVER:
    from starlette.testclient import TestClient

    from agent_memory_server import admin


@unittest.skipUnless(HAVE_SERVER, "needs the server extra (scripts/test-server)")
class AdminCase(OAuthCase):
    def setUp(self):
        super().setUp()
        members.add_owner(self.store, "olga@acme.test", "olga", "Acme", "Platform")
        members.invite(self.store, "ana@acme.test", "ana", "admin", "Platform")
        members.invite(self.store, "ada@acme.test", "ada", "admin", "Infra")
        members.invite(self.store, "bob@acme.test", "bob", "reader", "Platform")

    def browser(self):
        """Another browser, with its own cookies."""
        return TestClient(self.app, base_url=PUBLIC, follow_redirects=False)

    def panel_sign_in(self, person="miguel", client=None, path="/admin/members"):
        client = client or self.client
        client.cookies.clear()
        page = client.get(path)
        self.assertEqual(page.status_code, 200, page.text)
        self.assertIn('action="/oauth/consent"', page.text)
        pending, value = self.form_values(page)
        sent = client.post(
            "/oauth/consent", data={"pending": pending, "value": value, "action": "continue"}, headers={"Origin": PUBLIC}
        )
        callback = self.fake.authorize(self.where(sent), email=f"{person}@acme.test", sub=f"sub-{person}")
        back = client.get(callback)
        self.assertEqual(back.status_code, 302, back.text)
        return back

    def form_value(self, client=None):
        page = (client or self.client).get("/admin/members")
        self.assertEqual(page.status_code, 200, page.text)
        return re.search(r'name="form" value="([^"]+)"', page.text).group(1)

    def post(self, path, client=None, origin=PUBLIC, form=None, **fields):
        client = client or self.client
        data = {"form": self.form_value(client) if form is None else form, **fields}
        data = {name: value for name, value in data.items() if value is not None}
        return client.post(path, data=data, headers={"Origin": origin} if origin else {})

    def member(self, person):
        return members.member_by_person(self.store, person)

    def sql(self, statement, *values):
        connection = sqlite3.connect(self.store.path)
        try:
            with connection:
                return connection.execute(statement, values).fetchall()
        finally:
            connection.close()


class SignInTest(AdminCase):
    def test_no_session_sends_to_sign_in_and_members_or_readers_get_403(self):
        page = self.client.get("/admin/members")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Sign in", page.text)
        self.assertNotIn("<table>", page.text)
        back = self.panel_sign_in("miguel")
        self.assertEqual(back.headers["location"], PUBLIC + "/admin/members")
        self.assertIn("__Host-am_session=", back.headers["set-cookie"])
        page = self.client.get("/admin/members")
        self.assertEqual(page.status_code, 200)
        self.assertIn("alice@acme.test", page.text)
        for person in ("alice", "bob"):
            with self.subTest(person=person):
                self.panel_sign_in(person)
                self.assertEqual(self.client.get("/admin/members").status_code, 403)
                self.assertEqual(self.client.get("/admin/audit").status_code, 403)

    def test_a_refused_panel_sign_in_says_why(self):
        self.client.cookies.clear()
        page = self.client.get("/admin/members")
        pending, value = self.form_values(page)
        sent = self.client.post("/oauth/consent", data={"pending": pending, "value": value, "action": "continue"}, headers={"Origin": PUBLIC})
        callback = self.fake.authorize(self.where(sent), email="eve@acme.test", sub="sub-eve")
        page = self.client.get(callback)
        self.assertEqual(page.status_code, 403)
        self.assertIn("isn&#x27;t invited", page.text)
        # The panel shows no text from its URL.
        self.assertNotIn("Call 555", self.client.get("/admin/members?error_description=Call+555").text)

    def test_sign_out(self):
        self.panel_sign_in("miguel")
        self.assertEqual(self.post("/admin/sign-out").status_code, 302)
        page = self.client.get("/admin/members")
        self.assertIn('action="/oauth/consent"', page.text)


class PermissionTest(AdminCase):
    def test_an_admin_cant_change_an_owner_an_admin_or_a_setting(self):
        self.panel_sign_in("ana")
        for person in ("miguel", "olga", "ada"):
            for action, fields in (("change", {"role": "reader"}), ("remove", {}), ("rebind", {}), ("sign-out", {})):
                with self.subTest(person=person, action=action):
                    response = self.post(f"/admin/members/{action}", person=person, **fields)
                    self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.member("olga").role, "owner")
        self.assertEqual(self.post("/admin/members/invite", email="new@acme.test", person="new", role="admin", team="Platform").status_code, 403)
        self.assertEqual(self.post("/admin/members/invite", email="olga@acme.test", person="olga", role="member", team="Platform").status_code, 403)
        self.assertEqual(self.post("/admin/members/change", person="alice", role="owner").status_code, 403)
        self.assertEqual(self.client.get("/admin/sign-in").status_code, 403)
        self.assertEqual(self.post("/admin/sign-in", provisioning="automatic").status_code, 403)
        # What an admin may do.
        self.assertEqual(self.post("/admin/members/change", person="alice", role="reader").status_code, 302)
        self.assertEqual(self.member("alice").role, "reader")
        self.assertEqual(self.post("/admin/members/invite", email="cy@acme.test", person="cy", role="member", team="Infra").status_code, 302)

    def test_nobody_can_demote_remove_or_rebind_the_first_owner_from_the_panel(self):
        self.panel_sign_in("olga")
        for action, fields in (("change", {"role": "member"}), ("change", {"team": "Infra"}), ("remove", {}), ("rebind", {})):
            with self.subTest(action=action):
                response = self.post(f"/admin/members/{action}", person="miguel", **fields)
                self.assertEqual(response.status_code, 403)
                self.assertIn("only on the host", response.text)
        page = self.client.get("/admin/members").text
        self.assertNotIn('value="miguel" form="bulk"', page)
        # An owner can change another owner and the admins.
        self.assertEqual(self.post("/admin/members/change", person="ana", role="owner").status_code, 302)
        self.assertEqual(self.member("ana").role, "owner")

    def test_a_post_without_the_value_with_the_wrong_one_or_from_elsewhere(self):
        self.panel_sign_in("miguel")
        self.assertEqual(self.post("/admin/members/change", form="", person="alice", role="reader").status_code, 403)
        self.assertEqual(self.post("/admin/members/change", form="wrong", person="alice", role="reader").status_code, 403)
        self.assertEqual(self.post("/admin/members/change", origin=None, person="alice", role="reader").status_code, 403)
        self.assertEqual(self.post("/admin/members/change", origin="https://evil.example", person="alice", role="reader").status_code, 403)
        # Another browser's form value doesn't work here.
        other = self.browser()
        self.panel_sign_in("olga", client=other)
        theirs = self.form_value(other)
        self.assertEqual(self.post("/admin/members/change", form=theirs, person="alice", role="reader").status_code, 403)
        self.assertEqual(self.member("alice").role, "member")
        # Without a session, a POST is refused rather than sent to sign in.
        self.client.cookies.clear()
        self.assertEqual(self.post("/admin/members/change", form="x", person="alice", role="reader").status_code, 403)

    def test_an_admin_cant_take_a_removed_owners_or_admins_email(self):
        members.remove(self.store, "olga", actor="miguel")
        members.remove(self.store, "ada", actor="miguel")
        self.panel_sign_in("ana")
        for email, person in (("olga@acme.test", "olga2"), ("ada@acme.test", "ada2")):
            with self.subTest(email=email):
                response = self.post("/admin/members/invite", email=email, person=person, role="member", team="Platform")
                self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual((self.member("olga").email, self.member("ada").email), ("olga@acme.test", "ada@acme.test"))
        self.assertIsNone(self.member("olga2"))
        # A removed Member's email is the admin's to pass on.
        members.remove(self.store, "alice", actor="miguel")
        response = self.post("/admin/members/invite", email="alice@acme.test", person="alice2", role="member", team="Platform")
        self.assertEqual(response.status_code, 302, response.text)

    def test_a_bulk_change_that_includes_an_owner_changes_nobody(self):
        self.panel_sign_in("ana")
        response = self.post("/admin/members/change", person=["alice", "olga"], role="reader")
        self.assertEqual(response.status_code, 403)
        self.assertEqual((self.member("alice").role, self.member("olga").role), ("member", "owner"))

    def test_a_form_value_that_isnt_ascii_is_refused(self):
        self.panel_sign_in("miguel")
        self.assertEqual(self.post("/admin/members/change", form="é", person="alice", role="reader").status_code, 403)

    def test_a_demotion_applies_at_the_next_request(self):
        self.panel_sign_in("ana")
        self.assertEqual(self.client.get("/admin/members").status_code, 200)
        token = self.exchange(self.code(self.sign_in(email="ana@acme.test", sub="sub-ana", new_browser=False))).json()["access_token"]
        members.change(self.store, "ana", role="reader")
        self.assertEqual(self.client.get("/admin/members").status_code, 403)
        whoami = self.client.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
        self.assertEqual(whoami["scopes"], ["read"])


class MemberActionTest(AdminCase):
    def test_removing_a_member(self):
        token = self.exchange(self.code(self.sign_in())).json()["access_token"]
        self.assertTrue(self.sql("SELECT 1 FROM browser_session WHERE person = 'alice' AND ended_at IS NULL"))
        self.panel_sign_in("miguel")
        self.assertEqual(self.post("/admin/members/remove", person="alice").status_code, 302)
        self.assertEqual(self.member("alice").status, "removed")
        self.assertEqual(self.client.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).status_code, 401)
        self.assertFalse(self.sql("SELECT 1 FROM browser_session WHERE person = 'alice' AND ended_at IS NULL"))
        error, description, _ = self.error_of(self.sign_in())
        self.assertIn("removed", description)

    def test_sign_out_everywhere_keeps_the_member(self):
        token = self.exchange(self.code(self.sign_in())).json()["access_token"]
        self.panel_sign_in("miguel")
        self.assertEqual(self.post("/admin/members/sign-out", person="alice").status_code, 302)
        self.assertEqual(self.member("alice").status, "active")
        self.assertEqual(self.client.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).status_code, 401)
        self.assertFalse(self.sql("SELECT 1 FROM browser_session WHERE person = 'alice' AND ended_at IS NULL"))
        self.code(self.sign_in())

    def test_sign_out_everywhere_spends_a_code_not_yet_exchanged(self):
        code = self.code(self.sign_in())
        self.panel_sign_in("miguel")
        self.assertEqual(self.post("/admin/members/sign-out", person="alice").status_code, 302)
        answer = self.exchange(code)
        self.assertEqual((answer.status_code, answer.json()["error"]), (400, "invalid_grant"))
        self.assertFalse(self.sql("SELECT 1 FROM token WHERE person = 'alice' AND revoked_at IS NULL"))

    def test_an_invalid_address_cant_be_invited(self):
        with self.assertRaisesRegex(ValueError, ".invalid"):
            members.invite(self.store, "alice@removed.invalid", "zed", "member", "Platform")

    def test_reconnect_sign_in(self):
        self.code(self.sign_in(sub="sub-old"))
        error, description, _ = self.error_of(self.sign_in(sub="sub-new"))
        self.assertIn("rebind", description)
        self.panel_sign_in("ana")
        self.assertEqual(self.post("/admin/members/rebind", person="alice").status_code, 302)
        self.code(self.sign_in(sub="sub-new"))
        entry = members.audit_log(self.store, action="member_rebound")[0]
        self.assertEqual((entry["actor"], entry["target"]), ("ana", "alice"))

    def test_an_email_that_passed_to_someone_else(self):
        self.code(self.sign_in())
        self.panel_sign_in("miguel")
        self.assertEqual(self.post("/admin/members/remove", person="alice").status_code, 302)
        self.assertEqual(
            self.post("/admin/members/invite", email="alice@acme.test", person="alice2", role="member", team="Infra").status_code, 302
        )
        self.assertEqual(self.member("alice").email, "alice@removed.invalid")
        code = self.code(self.sign_in(sub="sub-alice2"))
        self.assertEqual(self.exchange(code).json()["person"], "alice2")
        # The old account is still the removed member.
        error, description, _ = self.error_of(self.sign_in())
        self.assertIn("removed", description)
        released = members.audit_log(self.store, action="member_email_released")[0]
        self.assertEqual((released["target"], released["detail"]["to"]), ("alice", "alice2"))
        # An active member's email can't be taken.
        self.panel_sign_in("miguel")
        response = self.post("/admin/members/invite", email="ana@acme.test", person="ana2", role="member", team="Infra")
        self.assertEqual(response.status_code, 400)

    def test_only_the_host_demotes_the_first_owner(self):
        for attempt in (
            lambda: members.change(self.store, "miguel", role="member"),
            lambda: members.invite(self.store, "miguel@acme.test", "miguel", "admin", "Platform"),
        ):
            with self.assertRaisesRegex(ValueError, "only the host"):
                attempt()
        self.assertEqual(members.change(self.store, "miguel", team="Infra").team, "Infra")

    def test_bulk_change_filters_and_the_csv(self):
        self.panel_sign_in("miguel")
        response = self.post("/admin/members/change", person=["alice", "bob"], role="member", team="Infra")
        self.assertEqual(response.status_code, 302)
        self.assertEqual([(self.member(p).role, self.member(p).team) for p in ("alice", "bob")], [("member", "Infra")] * 2)
        page = self.client.get("/admin/members", params={"team": "Infra"}).text
        self.assertIn("alice@acme.test", page)
        self.assertNotIn("olga@acme.test", page)
        rows = list(csv.reader(io.StringIO(self.client.get("/admin/members.csv", params={"role": "admin"}).text)))
        self.assertEqual(rows[0][0], "person")
        self.assertEqual({row[0] for row in rows[1:]}, {"ana", "ada"})

    def test_every_change_is_in_the_audit_log(self):
        self.panel_sign_in("miguel")
        self.post("/admin/members/invite", email="cy@acme.test", person="cy", role="member", team="Infra")
        self.post("/admin/members/change", person="cy", role="reader")
        self.post("/admin/members/sign-out", person="cy")
        self.post("/admin/members/rebind", person="cy")
        self.post("/admin/members/remove", person="cy")
        mine = [entry["action"] for entry in members.audit_log(self.store, actor="miguel")]
        for action in ("member_invited", "member_changed", "signed_out_everywhere", "member_rebound", "member_removed"):
            self.assertIn(action, mine)
        page = self.client.get("/admin/audit", params={"actor": "miguel"}).text
        self.assertIn("member_removed", page)


class SettingsPageTest(AdminCase):
    def test_an_owner_saves_the_settings(self):
        self.panel_sign_in("miguel")
        page = self.client.get("/admin/sign-in")
        self.assertEqual(page.status_code, 200)
        self.assertIn("https://idp.acme.test", page.text)
        self.assertNotIn("s3cret", page.text)
        response = self.post(
            "/admin/sign-in",
            provisioning="automatic",
            domains="Acme.test, acme.co.test",
            default_role="reader",
            default_team="Platform",
            groups_claim="groups",
            group_mappings="eng, member, Platform\nops, admin\n\nreaders",
            person_name="claim",
            person_claim="preferred_username",
            default_lifetime="90D",
            mcp_clients="allowed",
            registration="off",
        )
        self.assertEqual(response.status_code, 302, response.text)
        current = members.settings(self.store)
        self.assertEqual(current["provisioning"], "automatic")
        self.assertEqual(current["domains"], ["acme.co.test", "acme.test"])
        self.assertEqual(
            current["group_mappings"],
            [
                {"group": "eng", "role": "member", "team": "Platform"},
                {"group": "ops", "role": "admin", "team": None},
                {"group": "readers", "role": None, "team": None},
            ],
        )
        self.assertEqual((current["person_name"], current["default_lifetime"]), ("claim:preferred_username", "90d"))
        changed = {entry["target"] for entry in members.audit_log(self.store, action="setting_changed")}
        self.assertEqual(changed, {"provisioning", "domains", "default_role", "groups_claim", "group_mappings", "person_name", "default_lifetime", "mcp_clients"})
        # The form shows what was saved.
        page = self.client.get("/admin/sign-in").text
        self.assertIn("eng, member, Platform", page)

    def test_a_bad_value_saves_nothing(self):
        self.panel_sign_in("miguel")
        response = self.post("/admin/sign-in", provisioning="automatic", default_role="member", default_lifetime="forever", mcp_clients="any", registration="off", person_name="email-local")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(members.settings(self.store)["provisioning"], "invite")


class SessionTest(AdminCase):
    def test_a_session_ends_after_eight_hours(self):
        self.panel_sign_in("miguel")
        self.sql("UPDATE browser_session SET expires_at = '2000-01-01T00:00:00+00:00'")
        self.assertIn('action="/oauth/consent"', self.client.get("/admin/members").text)

    def test_the_panel_asks_again_after_an_hour_idle(self):
        self.panel_sign_in("miguel")
        self.sql("UPDATE browser_session SET last_seen_at = '2000-01-01T00:00:00+00:00'")
        self.assertIn('action="/oauth/consent"', self.client.get("/admin/members").text)

    def test_a_post_from_an_idle_session_is_refused(self):
        self.panel_sign_in("miguel")
        form = self.form_value()
        self.sql("UPDATE browser_session SET last_seen_at = '2000-01-01T00:00:00+00:00'")
        self.assertEqual(self.post("/admin/members/change", form=form, person="alice", role="reader").status_code, 403)
        self.assertEqual(self.member("alice").role, "member")

    def test_a_sign_in_comes_back_to_the_page_asked_for(self):
        back = self.panel_sign_in("miguel", path="/admin/audit")
        self.assertEqual(back.headers["location"], PUBLIC + "/admin/audit")

    def test_a_locked_database_doesnt_stop_a_page(self):
        self.panel_sign_in("miguel")
        # Long enough ago to be written again, not long enough to be idle.
        self.sql("UPDATE browser_session SET last_seen_at = ?", auth.stamp(datetime.now(timezone.utc) - timedelta(minutes=5)))
        locker = sqlite3.connect(self.store.path, isolation_level=None)
        self.addCleanup(locker.close)
        locker.execute("BEGIN IMMEDIATE")
        self.addCleanup(locker.execute, "ROLLBACK")
        with self.assertLogs("agent_memory_server", "WARNING") as logged:
            self.assertEqual(self.client.get("/admin/members").status_code, 200)
        self.assertIn("could not record a browser session's use", logged.output[0])

    def test_authorize_reuses_a_provider_sign_in_for_an_hour(self):
        self.code(self.sign_in())
        provider_visits = len(self.fake.authorize_requests)
        page = self.authorize()
        self.assertIn("as alice", page.text)
        back = self.consent(page)
        self.assertTrue(self.where(back).startswith(LOOPBACK + "?"), self.where(back))
        self.assertEqual(self.exchange(query_of(self.where(back))["code"]).json()["person"], "alice")
        self.assertEqual(len(self.fake.authorize_requests), provider_visits)
        # Over an hour later, the provider again.
        self.sql("UPDATE browser_session SET signed_in_at = '2000-01-01T00:00:00+00:00'")
        page = self.authorize()
        self.assertIn("the person who signs in next", page.text)
        self.assertTrue(self.where(self.consent(page)).startswith("https://idp.acme.test/authorize?"))

    def test_use_another_account(self):
        self.code(self.sign_in())
        page = self.authorize()
        self.assertIn("as alice", page.text)
        sent = self.consent(page, action="another")
        self.assertTrue(self.where(sent).startswith("https://idp.acme.test/authorize?"))
        self.assertFalse(self.sql("SELECT 1 FROM browser_session WHERE person = 'alice' AND ended_at IS NULL"))
        callback = self.fake.authorize(self.where(sent), email="miguel@acme.test", sub="sub-miguel")
        code = self.code(self.client.get(callback))
        self.assertEqual(self.exchange(code).json()["person"], "miguel")
        # The page offers it only when it would reuse a session.
        self.client.cookies.clear()
        self.assertNotIn("Use another account", self.authorize().text)

    def test_a_member_at_the_panel_can_switch_accounts(self):
        self.code(self.sign_in())
        page = self.client.get("/admin/members")
        self.assertEqual(page.status_code, 403)
        self.assertIn("signed in as alice", page.text)
        pending, value = self.form_values(page)
        sent = self.client.post(
            "/oauth/consent", data={"pending": pending, "value": value, "action": "another"}, headers={"Origin": PUBLIC}
        )
        self.assertTrue(self.where(sent).startswith("https://idp.acme.test/authorize?"))
        back = self.client.get(self.fake.authorize(self.where(sent), email="miguel@acme.test", sub="sub-miguel"))
        self.assertEqual(back.headers["location"], PUBLIC + "/admin/members")
        self.assertEqual(self.client.get("/admin/members").status_code, 200)

    def test_a_removed_members_session_isnt_reused(self):
        self.code(self.sign_in())
        members.change(self.store, "alice", role="reader")
        self.sql("UPDATE member SET status = 'removed' WHERE person = 'alice'")
        page = self.authorize()
        self.assertTrue(self.where(self.consent(page)).startswith("https://idp.acme.test/authorize?"))


class PageTest(AdminCase):
    def test_every_page_sends_the_headers_and_escapes(self):
        members.invite(self.store, "cy@acme.test", "cy", "member", "<b>Ops</b>")
        self.panel_sign_in("miguel")
        for path in ("/admin/members", "/admin/sign-in", "/admin/audit"):
            with self.subTest(path=path):
                page = self.client.get(path)
                self.assertEqual(page.status_code, 200)
                self.assertIn("default-src 'self'", page.headers["content-security-policy"])
                self.assertIn("frame-ancestors 'none'", page.headers["content-security-policy"])
                # The panel's forms must POST with this server's Origin, which no-referrer would make null.
                self.assertEqual(page.headers["referrer-policy"], "same-origin")
                self.assertIn("form-action 'self'", page.headers["content-security-policy"])
                self.assertEqual(page.headers["cache-control"], "no-store")
                self.assertNotIn("<script", page.text)
                self.assertNotIn("<b>Ops</b>", page.text)
        self.assertIn("&lt;b&gt;Ops&lt;/b&gt;", self.client.get("/admin/members").text)
        self.assertIn("&lt;b&gt;Ops&lt;/b&gt;", self.client.get("/admin/audit").text)

    def test_a_csv_cell_that_starts_with_a_formula_is_escaped(self):
        members.invite(self.store, "cy@acme.test", "cy", "member", "=HYPERLINK(\"https://evil.example\")")
        self.panel_sign_in("miguel")
        rows = list(csv.reader(io.StringIO(self.client.get("/admin/members.csv").text)))
        team = next(row[3] for row in rows if row[0] == "cy")
        self.assertEqual(team, "'=HYPERLINK(\"https://evil.example\")")
        audit = self.client.get("/admin/audit.csv")
        self.assertEqual(audit.headers["content-type"].split(";")[0], "text/csv")
        for value in ("=1", "+1", "-1", "@x", "plain"):
            with self.subTest(value=value):
                self.assertEqual(admin.csv_cell(value), value if value == "plain" else "'" + value)


if __name__ == "__main__":
    unittest.main()

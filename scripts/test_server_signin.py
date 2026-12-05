#!/usr/bin/env python3
"""Sign-in with the organization's provider (docs/sso-plan.md, S2a): settings, members, roles, ID tokens.

The member rules need only the standard library. The ID token tests need
pyjwt[crypto], the server extra; under the plain python3 they are skipped.
test_server_app.py covers roles over HTTP, and test_server_core.py the
start-up refusals. S2b adds the routes.
"""

import contextlib
import importlib.util
import io
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

HAVE_JWT = all(importlib.util.find_spec(name) for name in ("jwt", "cryptography"))

from agent_memory_server import auth, cli, members
from agent_memory_server.settings import Settings
from agent_memory_server.store import ServerStore
from server_doubles import CLIENT_ID, CLIENT_SECRET, ISSUER, FakeProvider, active_member

if HAVE_JWT:
    from agent_memory_server import oidc

GOOGLE = members.GOOGLE_ISSUER


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "data"
        self.store = ServerStore(self.data / "memories.sqlite")

    def owner(self):
        return members.add_owner(self.store, "miguel@acme.test", "miguel", "Acme", "Platform")

    def admit(self, issuer=ISSUER, email="alice@acme.test", sub="sub-alice", **claims):
        return members.admit(self.store, {"sub": sub, "email": email, "email_verified": True, **claims}, issuer)

    def refused(self, issuer=ISSUER, **claims):
        with self.assertRaises(members.Refused) as caught:
            self.admit(issuer, **claims)
        return caught.exception.reason

    def automatic(self, domains=("acme.test",)):
        self.owner()
        members.set_setting(self.store, "provisioning", "automatic")
        members.set_setting(self.store, "domains", list(domains))

    def set_status(self, person, status):
        connection = sqlite3.connect(self.store.path)
        try:
            with connection:
                connection.execute("UPDATE member SET status = ? WHERE person = ?", (status, person))
        finally:
            connection.close()

    def signin_token(self, person, scopes=("read", "write"), source="signin"):
        member = members.member_by_person(self.store, person)
        return self.store.create_token(person, "Acme", member.team, scopes, source=source)

    def live(self, secret):
        row = self.store.token_for_secret(secret)
        return members.live_caller(auth.Caller.from_row(row), row)


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.secret = Path(self.tmp.name) / "oidc_client_secret"
        self.secret.write_text(CLIENT_SECRET + "\n")

    def complete(self, **changes):
        environ = {
            "AGENT_MEMORY_PUBLIC_URL": "https://memory.acme.test/",
            "AGENT_MEMORY_OIDC_ISSUER": "https://acme.okta.com",
            "AGENT_MEMORY_OIDC_CLIENT_ID": CLIENT_ID,
            "AGENT_MEMORY_OIDC_CLIENT_SECRET_FILE": str(self.secret),
            **changes,
        }
        return Settings.from_env({name: value for name, value in environ.items() if value is not None})

    def test_sign_in_is_off_without_an_issuer(self):
        settings = Settings.from_env({})
        self.assertFalse(settings.signin_on)
        self.assertEqual(settings.signin_problems(), [])

    def test_a_complete_setup_has_no_problems_and_joins_the_public_host(self):
        settings = self.complete()
        self.assertEqual(settings.signin_problems(), [])
        self.assertEqual(settings.public_url, "https://memory.acme.test")
        self.assertEqual(settings.client_secret(), CLIENT_SECRET)
        self.assertIn("memory.acme.test", settings.allowed_hosts)
        self.assertIn("127.0.0.1:8765", settings.allowed_hosts)
        self.assertEqual(settings.allowed_origins, ("https://memory.acme.test",))
        with_port = self.complete(AGENT_MEMORY_PUBLIC_URL="https://memory.acme.test:8443")
        self.assertIn("memory.acme.test:8443", with_port.allowed_hosts)

    def test_each_missing_setting_is_named(self):
        for name in ("AGENT_MEMORY_PUBLIC_URL", "AGENT_MEMORY_OIDC_CLIENT_ID", "AGENT_MEMORY_OIDC_CLIENT_SECRET_FILE"):
            with self.subTest(name=name):
                problems = self.complete(**{name: None}).signin_problems()
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(name, problems[0])

    def test_auth_off_is_refused(self):
        problems = self.complete(AGENT_MEMORY_AUTH="off").signin_problems()
        self.assertEqual(len(problems), 1)
        self.assertIn("auth on", problems[0])

    def test_urls_must_be_https_and_the_public_url_an_origin(self):
        for name, value in (
            ("AGENT_MEMORY_PUBLIC_URL", "http://memory.acme.test"),
            ("AGENT_MEMORY_PUBLIC_URL", "https://memory.acme.test/memory"),
            ("AGENT_MEMORY_PUBLIC_URL", "https://memory.acme.test/?x=1"),
            ("AGENT_MEMORY_OIDC_ISSUER", "http://acme.okta.com"),
            ("AGENT_MEMORY_OIDC_ISSUER", "https://user@acme.okta.com"),
            ("AGENT_MEMORY_OIDC_ISSUER", "acme.okta.com"),
        ):
            with self.subTest(value=value):
                problems = self.complete(**{name: value}).signin_problems()
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(name, problems[0])
        # http only on loopback, for tests; an issuer may have a path.
        self.assertEqual(self.complete(AGENT_MEMORY_PUBLIC_URL="http://127.0.0.1:8765").signin_problems(), [])
        self.assertEqual(
            self.complete(AGENT_MEMORY_OIDC_ISSUER="https://acme.okta.com/oauth2/default").signin_problems(), []
        )

    def test_an_empty_or_unreadable_secret_file(self):
        self.secret.write_text("\n")
        self.assertIn("is empty", self.complete().signin_problems()[0])
        missing = self.complete(AGENT_MEMORY_OIDC_CLIENT_SECRET_FILE=str(self.secret) + ".missing")
        self.assertIn("can't read", missing.signin_problems()[0])

    def test_the_public_url_is_rebuilt_as_a_browser_writes_its_origin(self):
        settings = self.complete(AGENT_MEMORY_PUBLIC_URL="https://Memory.Acme.test:443/")
        self.assertEqual(settings.public_url, "https://memory.acme.test")
        self.assertIn("https://memory.acme.test", settings.allowed_origins)
        self.assertEqual(self.complete(AGENT_MEMORY_PUBLIC_URL="https://memory.acme.test:8443").public_url, "https://memory.acme.test:8443")
        for value in ("https://memory.acme.test?", "https://memory.acme.test#"):
            with self.subTest(value=value):
                self.assertIn("query, fragment", self.complete(AGENT_MEMORY_PUBLIC_URL=value).signin_problems()[0])

    def test_a_secret_file_that_isnt_utf8(self):
        self.secret.write_bytes(b"\xff\xfe secret")
        self.assertIn("isn't UTF-8", self.complete().signin_problems()[0])

    def test_the_issuer_is_kept_exactly(self):
        self.assertEqual(self.complete(AGENT_MEMORY_OIDC_ISSUER="https://acme.auth0.test/").oidc_issuer, "https://acme.auth0.test/")


class OwnerTest(Case):
    def test_the_first_owner_sets_the_org_and_default_team(self):
        first = self.owner()
        self.assertEqual((first.role, first.first_owner, first.status), ("owner", True, "invited"))
        self.assertEqual(members.settings(self.store)["org"], "Acme")
        self.assertEqual(members.settings(self.store)["default_team"], "Platform")
        second = members.add_owner(self.store, "ana@acme.test", "ana", "Acme", "Infra")
        self.assertFalse(second.first_owner)
        self.assertEqual(members.settings(self.store)["default_team"], "Platform")
        with self.assertRaisesRegex(ValueError, "org is Acme"):
            members.add_owner(self.store, "bo@acme.test", "bo", "Other", "Infra")
        with self.assertRaisesRegex(ValueError, "already belongs"):
            members.add_owner(self.store, "someone@acme.test", "ana", "Acme", "Infra")

    def test_removing_the_first_owner_makes_them_a_member(self):
        self.owner()
        demoted = members.remove_owner(self.store, "MIGUEL@acme.test")
        self.assertEqual((demoted.role, demoted.first_owner), ("member", False))
        self.assertIsNone(members.remove_owner(self.store, "miguel@acme.test"))
        again = members.add_owner(self.store, "ana@acme.test", "ana", "Acme", "Infra")
        self.assertTrue(again.first_owner)

    def test_the_first_owner_signs_in_under_invite_only(self):
        self.owner()
        member = self.admit(email="Miguel@ACME.test", sub="sub-miguel")
        self.assertEqual((member.person, member.role, member.status, member.email), ("miguel", "owner", "active", "miguel@acme.test"))
        self.assertIsNotNone(member.last_signin_at)


class MembershipTest(Case):
    def test_an_unverified_email_is_refused(self):
        self.owner()
        members.invite(self.store, "alice@acme.test", "alice", "member", "Platform")
        for value in (False, "false", None, 1):
            with self.subTest(value=value):
                self.assertEqual(self.refused(email_verified=value), "unverified")
        self.assertEqual(self.admit(email_verified="true").person, "alice")

    def test_an_uninvited_email_under_invite_only(self):
        self.owner()
        self.assertEqual(self.refused(), "not_invited")
        self.assertIsNone(members.member_by_email(self.store, "alice@acme.test"))

    def test_a_newcomer_joins_under_automatic(self):
        self.automatic()
        member = self.admit(email="Alice@Acme.test")
        self.assertEqual(
            (member.person, member.email, member.role, member.team, member.provisioning, member.status),
            ("alice", "alice@acme.test", "member", "Platform", "joined", "active"),
        )
        members.set_setting(self.store, "default_role", "reader")
        self.assertEqual(self.admit(email="bob@acme.test", sub="sub-bob").role, "reader")

    def test_automatic_needs_domains(self):
        self.owner()
        members.set_setting(self.store, "provisioning", "automatic")
        self.assertEqual(self.refused(), "no_domains")

    def test_a_google_account_outside_hd(self):
        self.automatic()
        self.assertEqual(self.refused(issuer=GOOGLE), "domain")
        self.assertEqual(self.refused(issuer=GOOGLE, hd="other.test"), "domain")
        self.assertEqual(self.admit(issuer=GOOGLE, hd="ACME.test").person, "alice")

    def test_other_providers_check_the_emails_domain(self):
        self.automatic()
        self.assertEqual(self.refused(email="bob@other.test", sub="sub-bob"), "domain")
        # Domains apply to invited members too.
        members.invite(self.store, "carol@other.test", "carol", "member", "Platform")
        self.assertEqual(self.refused(email="carol@other.test", sub="sub-carol"), "domain")

    def test_a_removed_member_hears_removed_even_from_a_new_account(self):
        self.owner()
        members.invite(self.store, "alice@acme.test", "alice", "member", "Platform")
        self.admit(sub="sub-old")
        self.set_status("alice", "removed")
        self.assertEqual(self.refused(sub="sub-new"), "removed")

    def test_the_first_owner_is_exempt_from_the_domains(self):
        self.automatic(domains=("other.test",))
        self.assertEqual(self.admit(email="miguel@acme.test", sub="sub-miguel").person, "miguel")
        self.assertEqual(self.refused(), "domain")

    def test_a_removed_member_is_refused_under_both_settings(self):
        self.owner()
        members.invite(self.store, "alice@acme.test", "alice", "member", "Platform")
        self.admit()
        self.set_status("alice", "removed")
        self.assertEqual(self.refused(), "removed")
        members.set_setting(self.store, "provisioning", "automatic")
        members.set_setting(self.store, "domains", ["acme.test"])
        self.assertEqual(self.refused(), "removed")
        members.invite(self.store, "alice@acme.test", "alice", "member", "Platform")
        self.assertEqual(self.admit().status, "active")


class NameTest(Case):
    def test_a_name_another_member_has(self):
        self.automatic(domains=("acme.test", "acme.co.test"))
        self.admit()
        self.assertEqual(self.refused(email="alice@acme.co.test", sub="sub-other-alice"), "name_taken")
        members.invite(self.store, "alice@acme.co.test", "alice.uk", "member", "Platform")
        self.assertEqual(self.admit(email="alice@acme.co.test", sub="sub-other-alice").person, "alice.uk")

    def test_a_name_with_hand_made_tokens(self):
        self.automatic()
        self.store.create_token("alice", "Acme", "Platform", ("read", "write"))
        self.assertEqual(self.refused(), "name_has_tokens")
        members.invite(self.store, "alice@acme.test", "alice", "member", "Platform")
        self.assertEqual(self.admit().person, "alice")

    def test_names_are_compared_without_regard_to_case(self):
        self.automatic()
        members.set_setting(self.store, "person_name", "claim:preferred_username")
        self.store.create_token("bob", "Acme", "Platform", ("read",))
        self.assertEqual(self.refused(preferred_username="Bob"), "name_has_tokens")
        members.invite(self.store, "carol@acme.test", "carol", "member", "Platform")
        self.assertEqual(self.refused(preferred_username="Carol"), "name_taken")

    def test_a_name_that_isnt_one_path_segment(self):
        self.automatic()
        members.set_setting(self.store, "person_name", "claim:preferred_username")
        for value in ("a/b", "..", "", "x" * 65, "with space"):
            with self.subTest(value=value):
                self.assertEqual(self.refused(preferred_username=value), "bad_name")
        self.assertEqual(self.admit(preferred_username="alice.s").person, "alice.s")
        with self.assertRaisesRegex(ValueError, "person name"):
            members.invite(self.store, "x@acme.test", "x/y", "member", "Platform")

    def test_the_whole_email_as_the_name(self):
        self.automatic()
        members.set_setting(self.store, "person_name", "email")
        self.assertEqual(self.admit().person, "alice@acme.test")


class RebindTest(Case):
    def test_a_recreated_account_needs_a_rebind(self):
        self.owner()
        members.invite(self.store, "alice@acme.test", "alice", "member", "Platform")
        self.admit(sub="sub-old")
        _, secret = self.signin_token("alice")
        self.assertEqual(self.refused(sub="sub-new"), "rebind")
        self.assertEqual(members.rebind(self.store, "nobody@acme.test"), (None, 0))
        member, retired = members.rebind(self.store, "Alice@acme.test")
        self.assertEqual((member.person, retired), ("alice", 1))
        member = self.admit(sub="sub-new")
        self.assertEqual((member.person, member.role, member.team), ("alice", "member", "Platform"))
        self.assertEqual(self.live(secret).person, "alice")
        self.assertEqual(self.refused(sub="sub-old"), "retired")
        self.assertEqual(self.admit(sub="sub-new").person, "alice")

    def test_a_rebind_by_mistake_can_be_undone(self):
        self.owner()
        self.admit(email="miguel@acme.test", sub="sub-miguel")
        with self.assertRaisesRegex(ValueError, "live account"):
            members.undo_rebind(self.store, "miguel@acme.test")
        members.rebind(self.store, "miguel@acme.test")
        self.assertEqual(self.refused(email="miguel@acme.test", sub="sub-miguel"), "retired")
        self.assertEqual(members.undo_rebind(self.store, "miguel@acme.test").person, "miguel")
        self.assertEqual(self.admit(email="miguel@acme.test", sub="sub-miguel").person, "miguel")
        self.assertEqual(members.audit_log(self.store, 2)[1]["action"], "member_rebind_undone")
        members.invite(self.store, "alice@acme.test", "alice", "member", "Platform")
        with self.assertRaisesRegex(ValueError, "no retired binding"):
            members.undo_rebind(self.store, "alice@acme.test")
        with self.assertRaisesRegex(ValueError, "no member"):
            members.undo_rebind(self.store, "nobody@acme.test")

    def test_a_later_sign_in_with_the_same_sub_follows_an_email_change(self):
        self.owner()
        members.invite(self.store, "alice@acme.test", "alice", "member", "Platform")
        self.admit()
        member = self.admit(email="alice.s@acme.test")
        self.assertEqual((member.person, member.email), ("alice", "alice.s@acme.test"))


class GroupTest(Case):
    MAPPINGS = [
        {"group": "eng", "role": "member", "team": "Platform"},
        {"group": "ops", "role": "admin", "team": "Infra"},
        {"group": "readers", "role": "reader"},
    ]

    def setUp(self):
        super().setUp()
        self.owner()
        members.set_setting(self.store, "groups_claim", "groups")
        members.set_setting(self.store, "group_mappings", self.MAPPINGS)
        members.invite(self.store, "alice@acme.test", "alice", "member", "Platform")

    def test_the_highest_role_and_the_first_team(self):
        member = self.admit(groups=["eng", "ops", "unmapped"])
        self.assertEqual((member.role, member.team, member.other_teams), ("admin", "Platform", ("Infra",)))

    def test_a_group_change_between_two_sign_ins(self):
        # Mappings are taken in the order the owner listed them, not the claim's.
        self.assertEqual(self.admit(groups=["ops", "eng"]).team, "Platform")
        self.admit(groups=["ops"])
        _, secret = self.signin_token("alice")
        self.assertEqual(self.live(secret).team, "Infra")
        member = self.admit(groups=["readers"])
        self.assertEqual((member.role, member.team, member.other_teams), ("reader", "Infra", ()))
        self.assertEqual(self.live(secret).scopes, ("read",))

    def test_a_group_with_no_role_keeps_the_role_as_one_with_no_team_keeps_the_team(self):
        members.set_setting(self.store, "group_mappings", [{"group": "infra", "team": "Infra"}, {"group": "ro", "role": "reader"}])
        members.invite(self.store, "alice@acme.test", "alice", "admin", "Platform")
        self.assertEqual((self.admit(groups=["infra"]).role, self.admit(groups=["infra"]).team), ("admin", "Infra"))
        self.assertEqual((self.admit(groups=["ro"]).role, self.admit(groups=["ro"]).team), ("reader", "Infra"))
        # A newcomer starts from the defaults.
        members.set_setting(self.store, "provisioning", "automatic")
        members.set_setting(self.store, "domains", ["acme.test"])
        newcomer = self.admit(email="bea@acme.test", sub="sub-bea", groups=["infra"])
        self.assertEqual((newcomer.role, newcomer.team), ("member", "Infra"))

    def test_no_mapped_group_is_refused_but_the_first_owner_is_exempt(self):
        self.assertEqual(self.refused(groups=["unmapped"]), "no_group")
        self.assertEqual(self.refused(groups="unmapped"), "no_group")
        self.assertEqual(self.refused(), "no_group")
        owner = self.admit(email="miguel@acme.test", sub="sub-miguel", groups=[])
        self.assertEqual((owner.role, owner.team), ("owner", "Platform"))
        owner = self.admit(email="miguel@acme.test", sub="sub-miguel", groups=["readers", "ops"])
        self.assertEqual((owner.role, owner.team), ("owner", "Infra"))


class RoleTest(Case):
    def setUp(self):
        super().setUp()
        self.owner()
        members.invite(self.store, "alice@acme.test", "alice", "member", "Platform")
        self.admit()

    def test_admin_is_never_on_a_sign_in_token(self):
        self.admit(email="miguel@acme.test", sub="sub-miguel")
        _, secret = self.signin_token("miguel", scopes=("read", "write", "admin"))
        self.assertEqual(self.live(secret).scopes, ("read", "write"))
        for role, scopes in members.ROLE_SCOPES.items():
            with self.subTest(role=role):
                self.assertNotIn("admin", scopes)

    def test_a_member_made_reader_cant_write_with_the_token_they_hold(self):
        _, secret = self.signin_token("alice")
        self.assertEqual(self.live(secret).scopes, ("read", "write"))
        members.invite(self.store, "alice@acme.test", "alice", "reader", "Infra")
        caller = self.live(secret)
        self.assertEqual((caller.scopes, caller.team), (("read",), "Infra"))
        with self.assertRaises(auth.AuthError) as caught:
            caller.require("write")
        self.assertEqual(caught.exception.status, 403)

    def test_a_removed_members_tokens_and_their_children_get_401(self):
        parent_id, parent = self.signin_token("alice", source="oauth")
        _, child = self.store.create_token("alice", "Acme", "Platform", ("read",), parent_id=parent_id, label="editor")
        self.assertEqual(self.live(child).scopes, ("read",))
        self.set_status("alice", "removed")
        for secret in (parent, child):
            with self.subTest(secret=secret[:8]):
                with self.assertRaises(auth.AuthError) as caught:
                    self.live(secret)
                self.assertEqual((caught.exception.status, caught.exception.code), (401, "removed"))

    def test_a_sign_in_token_for_someone_who_isnt_a_member(self):
        _, secret = self.store.create_token("eve", "Acme", "Platform", ("read",), source="setup")
        with self.assertRaises(auth.AuthError) as caught:
            self.live(secret)
        self.assertEqual(caught.exception.code, "removed")

    def test_hand_made_tokens_keep_their_own_scopes_and_team(self):
        _, secret = self.store.create_token("alice", "Acme", "Infra", ("read", "write", "admin"), same_person=True)
        members.invite(self.store, "alice@acme.test", "alice", "reader", "Platform")
        caller = self.live(secret)
        self.assertEqual((caller.scopes, caller.team), (("read", "write", "admin"), "Infra"))

    def test_a_hand_made_token_for_a_members_name_needs_same_person(self):
        # dan is invited and has never signed in, so holds no token at all.
        members.invite(self.store, "dan@acme.test", "dan", "reader", "Platform")
        with self.assertRaisesRegex(auth.AuthError, "dan is the member dan@acme.test") as caught:
            self.store.create_token("dan", "Acme", "Platform", ("read", "write", "admin"))
        self.assertEqual(caught.exception.status, 409)
        self.store.create_token("dan", "Acme", "Platform", ("read",), same_person=True)

    def test_sign_in_tokens_get_no_other_orgs(self):
        _, secret = self.store.create_token("alice", "Acme", "Platform", ("read",), allowed_orgs=("Other",), source="signin")
        self.assertEqual(self.live(secret).allowed_orgs, ())

    def test_sign_in_tokens_skip_the_one_token_guard(self):
        self.signin_token("alice")
        self.signin_token("alice", source="setup")
        # A hand-made token for that name still needs --same-person.
        with self.assertRaises(auth.AuthError) as caught:
            self.store.create_token("alice", "Acme", "Platform", ("read",))
        self.assertEqual(caught.exception.status, 409)
        self.store.create_token("alice", "Acme", "Platform", ("read",), same_person=True)


class AuditTest(Case):
    def test_sign_ins_refusals_tokens_and_settings_are_recorded(self):
        self.owner()
        self.admit(email="miguel@acme.test", sub="sub-miguel")
        self.refused(email="eve@acme.test", sub="sub-eve")
        token_id, _ = self.signin_token("miguel")
        self.store.revoke_token(token_id, actor="miguel")
        members.set_setting(self.store, "default_lifetime", "never", actor="miguel")
        log = members.audit_log(self.store)
        actions = [(entry["action"], entry["actor"], entry["target"]) for entry in reversed(log)]
        self.assertEqual(
            actions,
            [
                ("owner_added", "host", "miguel"),
                ("signin", "miguel@acme.test", "miguel"),
                ("signin_refused", "eve@acme.test", "not_invited"),
                ("token_created", "miguel", token_id),
                ("token_revoked", "miguel", token_id),
                ("setting_changed", "miguel", "default_lifetime"),
            ],
        )
        self.assertEqual(log[0]["detail"], {"from": "30d", "to": "never"})
        self.assertIn("isn't invited", log[3]["detail"]["message"])

    def test_a_child_replaced_by_its_label_is_recorded(self):
        self.owner()
        parent_id, _ = self.store.create_token("miguel", "Acme", "Platform", ("read",), same_person=True)
        first, _ = self.store.create_token("miguel", "Acme", "Platform", ("read",), parent_id=parent_id, label="editor")
        second, _ = self.store.create_token("miguel", "Acme", "Platform", ("read",), parent_id=parent_id, label="editor")
        revoked = members.audit_log(self.store, 2)[1]
        self.assertEqual((revoked["action"], revoked["target"]), ("token_revoked", first))
        self.assertEqual(revoked["detail"]["replaced_by"], second)


class SettingValuesTest(Case):
    def test_defaults_let_only_owners_in(self):
        current = members.settings(self.store)
        self.assertEqual(current["provisioning"], "invite")
        self.assertEqual(current["registration"], "off")
        self.assertEqual(current["mcp_clients"], "any")
        self.assertEqual(current["default_lifetime"], "30d")

    def test_bad_values_are_refused(self):
        for name, value in (
            ("nope", 1),
            ("provisioning", "everyone"),
            ("domains", "acme.test"),
            ("domains", [""]),
            ("domains", ["acme"]),
            ("domains", ["*.acme.test"]),
            ("domains", ["acme.test/x"]),
            ("default_role", "admin-ish"),
            ("group_mappings", [{"role": "admin"}]),
            ("group_mappings", [{"group": "eng", "role": "boss"}]),
            ("group_mappings", [{"group": "eng", "extra": 1}]),
            ("person_name", "claim:"),
            ("default_lifetime", "forever"),
            ("mcp_clients", "none"),
            ("registration", "maybe"),
        ):
            with self.subTest(name=name, value=value):
                with self.assertRaises(ValueError):
                    members.set_setting(self.store, name, value)
        self.assertEqual(members.set_setting(self.store, "domains", [" Acme.test ", "acme.test"]), ["acme.test"])


class HostCommandTest(Case):
    def run_cli(self, *argv):
        out, err = [], io.StringIO()
        code = cli.run(list(argv), environ={"AGENT_MEMORY_SERVER_DATA": str(self.data)}, out=out.append, err=err)
        return code, "\n".join(out), err.getvalue()

    def test_owner_add_list_and_remove(self):
        code, out, _ = self.run_cli("owner", "add", "--email", "miguel@acme.test", "--person", "miguel", "--org", "Acme", "--team", "Platform")
        self.assertEqual(code, 0)
        self.assertIn("the first owner", out)
        code, out, _ = self.run_cli("owner", "list")
        self.assertEqual(code, 0)
        self.assertIn("miguel  miguel@acme.test  owner first owner  Platform  invited  never signed in", out)
        code, out, _ = self.run_cli("owner", "remove", "--email", "miguel@acme.test")
        self.assertEqual((code, out), (0, "miguel@acme.test (miguel) is a member now"))
        self.assertEqual(self.run_cli("owner", "list")[1], "no owners")
        code, _, err = self.run_cli("owner", "remove", "--email", "miguel@acme.test")
        self.assertEqual(code, 1)
        self.assertIn("not an owner", err)

    def test_member_list_and_rebind(self):
        self.assertEqual(self.run_cli("member", "list")[1], "no members")
        self.owner()
        self.admit(email="miguel@acme.test", sub="sub-old")
        code, out, _ = self.run_cli("member", "list")
        self.assertIn("miguel  miguel@acme.test  owner first owner  Platform  active  signed in", out)
        code, out, _ = self.run_cli("member", "rebind", "--email", "miguel@acme.test")
        self.assertEqual(code, 0)
        self.assertIn("the old one is refused", out)
        code, out, _ = self.run_cli("member", "rebind", "--undo", "--email", "miguel@acme.test")
        self.assertEqual(code, 0)
        self.assertIn("bound again", out)
        code, _, err = self.run_cli("member", "rebind", "--undo", "--email", "miguel@acme.test")
        self.assertEqual(code, 1)
        self.assertIn("no rebind to undo", err)
        self.run_cli("member", "rebind", "--email", "miguel@acme.test")
        self.assertEqual(self.admit(email="miguel@acme.test", sub="sub-new").person, "miguel")
        # A member who never signed in has no binding to retire.
        members.invite(self.store, "alice@acme.test", "alice", "member", "Platform")
        code, out, _ = self.run_cli("member", "rebind", "--email", "alice@acme.test")
        self.assertNotIn("refused", out)
        code, _, err = self.run_cli("member", "rebind", "--email", "nobody@acme.test")
        self.assertEqual(code, 1)
        self.assertIn("no member", err)

    def test_signin_show_and_set_change_the_settings_without_the_panel(self):
        code, out, _ = self.run_cli("signin", "show")
        self.assertEqual(code, 0)
        self.assertIn('provisioning: "invite"', out)
        self.assertIn("domains: []", out)
        self.assertNotIn("org:", out)
        # A groups claim the provider won't send keeps everyone out; the host clears it.
        members.set_setting(self.store, "groups_claim", "groups")
        members.set_setting(self.store, "group_mappings", [{"group": "eng", "team": "Platform"}])
        self.assertEqual(self.run_cli("signin", "set", "groups_claim", ""), (0, 'groups_claim: ""', ""))
        self.assertEqual(members.settings(self.store)["groups_claim"], "")
        self.assertEqual(self.run_cli("signin", "set", "group_mappings", "")[:2], (0, "group_mappings: []"))
        code, out, _ = self.run_cli("signin", "set", "group_mappings", '[{"group": "eng", "role": "admin"}]')
        self.assertEqual(code, 0)
        self.assertEqual(members.settings(self.store)["group_mappings"], [{"group": "eng", "role": "admin"}])
        self.assertEqual(self.run_cli("signin", "set", "domains", "Acme.test, example.test")[:2], (0, 'domains: ["acme.test", "example.test"]'))
        self.assertEqual(self.run_cli("signin", "set", "provisioning", "automatic")[0], 0)
        changed = members.audit_log(self.store, action="setting_changed")
        self.assertEqual(changed[0]["actor"], "host")
        for argv, words in (
            (("signin", "set", "provisioning", "everyone"), "invite or automatic"),
            (("signin", "set", "group_mappings", "eng,admin"), "JSON"),
            (("signin", "set", "group_mappings", '{"group": "eng"}'), "JSON list"),
        ):
            with self.subTest(argv=argv):
                code, _, err = self.run_cli(*argv)
                self.assertEqual(code, 1)
                self.assertIn(words, err)
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                self.run_cli("signin", "set", "org", "Other")

    def test_bad_input_is_named(self):
        code, _, err = self.run_cli("owner", "add", "--email", "not-an-email", "--person", "m", "--org", "Acme", "--team", "P")
        self.assertEqual(code, 1)
        self.assertIn("not an email", err)
        code, _, err = self.run_cli("owner", "add", "--email", "m@acme.test", "--person", "a/b", "--org", "Acme", "--team", "P")
        self.assertEqual(code, 1)
        self.assertIn("person name", err)


@unittest.skipUnless(HAVE_JWT, "needs pyjwt[crypto], the server extra")
class IdTokenTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeProvider()
        self.offset = 0
        self.provider = oidc.Provider(ISSUER, CLIENT_ID, fetch=self.fake.fetch, clock=lambda: time.time() + self.offset)

    def verify(self, token, nonce="n-1"):
        return self.provider.verify_id_token(token, nonce)

    def rejected(self, token, nonce="n-1"):
        with self.assertRaises(oidc.InvalidToken) as caught:
            self.verify(token, nonce)
        return caught.exception.reason

    def jwks_fetches(self):
        return self.fake.fetched.count(f"{ISSUER}/jwks")

    def test_a_valid_token_rs256_and_es256(self):
        self.assertEqual(self.verify(self.fake.id_token())["email"], "alice@acme.test")
        self.assertEqual(self.verify(self.fake.id_token(kid="e1"))["sub"], "sub-alice")

    def test_an_empty_nonce_is_refused(self):
        self.assertEqual(self.rejected(self.fake.id_token(nonce=""), nonce=""), "nonce")

    def test_a_redirect_is_refused_and_the_secret_isnt_sent_on(self):
        import http.server
        import threading

        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append((self.path, self.headers.get("Authorization")))
                if self.path == "/token":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/token"
        with self.assertRaisesRegex(oidc.ProviderError, "302"):
            oidc.fetch_json(url, data=b"grant_type=x", headers={"Authorization": "Basic c2VjcmV0"})
        self.assertEqual([path for path, _ in seen], ["/token"])

    def test_discovery_must_name_the_issuer_exactly(self):
        self.fake.discovery_issuer = ISSUER + "/"
        with self.assertRaisesRegex(oidc.ProviderError, "exactly"):
            self.verify(self.fake.id_token())

    def test_discovery_endpoints_must_be_https(self):
        original = self.fake.fetch

        def plain(url, data=None, headers=None):
            answer = original(url, data, headers)
            if url.endswith("openid-configuration"):
                answer["jwks_uri"] = "http://idp.acme.test/jwks"
            return answer

        provider = oidc.Provider(ISSUER, CLIENT_ID, fetch=plain)
        with self.assertRaisesRegex(oidc.ProviderError, "jwks_uri"):
            provider.verify_id_token(self.fake.id_token(), "n-1")

    def test_wrong_iss_aud_azp_and_nonce(self):
        self.assertEqual(self.rejected(self.fake.id_token(iss="https://evil.test")), "iss")
        self.assertEqual(self.rejected(self.fake.id_token(iss=ISSUER + "/")), "iss")
        self.assertEqual(self.rejected(self.fake.id_token(aud="another-client")), "aud")
        self.assertEqual(self.rejected(self.fake.id_token(azp="another-client")), "azp")
        self.assertEqual(self.rejected(self.fake.id_token(aud=[CLIENT_ID, "another-client"])), "azp")
        self.assertEqual(self.verify(self.fake.id_token(aud=[CLIENT_ID, "other"], azp=CLIENT_ID))["sub"], "sub-alice")
        self.assertEqual(self.rejected(self.fake.id_token(), nonce="n-2"), "nonce")
        self.assertEqual(self.rejected(self.fake.id_token(nonce=None)), "nonce")
        self.assertEqual(self.rejected(self.fake.id_token(), nonce=None), "nonce")

    def test_a_bad_signature_and_refused_algorithms(self):
        from cryptography.hazmat.primitives.asymmetric import rsa

        stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.assertEqual(self.rejected(self.fake.id_token(signing_key=stranger)), "signature")
        self.assertEqual(self.rejected(self.fake.id_token(algorithm="none", signing_key="")), "alg")
        self.assertEqual(self.rejected(self.fake.id_token(algorithm="HS256", signing_key="x" * 48)), "alg")
        self.assertEqual(self.rejected(self.fake.id_token(algorithm="RS512")), "alg")
        # An RS256 header on the EC key's kid.
        self.assertEqual(self.rejected(self.fake.id_token(kid="e1", algorithm="RS256", signing_key=self.fake.private["k1"][0])), "alg")
        self.assertEqual(self.rejected("not.a.jwt"), "malformed")

    def test_an_unknown_kid_fetches_the_keys_again_once(self):
        self.verify(self.fake.id_token())
        self.assertEqual(self.jwks_fetches(), 1)
        self.fake.published.append(self.fake.add_key("k2"))
        self.offset = oidc.REFETCH_EVERY + 1
        self.assertEqual(self.verify(self.fake.id_token(kid="k2"))["sub"], "sub-alice")
        self.assertEqual(self.jwks_fetches(), 2)
        # A kid nobody publishes doesn't make the server fetch again right away.
        self.assertEqual(self.rejected(self.fake.id_token(kid="k9", signing_key=self.fake.private["k1"][0], algorithm="RS256")), "kid")
        self.assertEqual(self.rejected(self.fake.id_token(kid="k8", signing_key=self.fake.private["k1"][0], algorithm="RS256")), "kid")
        self.assertEqual(self.jwks_fetches(), 2)

    def test_expired_and_issued_in_the_future(self):
        now = int(time.time())
        self.assertEqual(self.rejected(self.fake.id_token(iat=now - 900, exp=now - 300)), "expired")
        self.assertEqual(self.verify(self.fake.id_token(iat=now - 900, exp=now - 60))["sub"], "sub-alice")
        self.assertEqual(self.rejected(self.fake.id_token(iat=now + 600, exp=now + 900)), "iat")
        self.assertEqual(self.verify(self.fake.id_token(iat=now + 60))["sub"], "sub-alice")
        self.assertEqual(self.rejected(self.fake.id_token(nbf=now + 600)), "nbf")
        self.assertEqual(self.rejected(self.fake.id_token(exp="soon")), "claims")

    def test_required_claims(self):
        for name in ("sub", "exp", "iat"):
            with self.subTest(name=name):
                self.assertEqual(self.rejected(self.fake.id_token(**{name: None})), "claims")

    def test_the_code_exchange(self):
        token = self.fake.id_token()
        self.fake.grant("code-1", "verifier-1", "https://memory.acme.test/oauth/callback", token)
        answer = self.provider.exchange_code("code-1", "https://memory.acme.test/oauth/callback", "verifier-1", CLIENT_SECRET)
        self.assertEqual(answer["id_token"], token)
        fields, headers = self.fake.token_requests[-1]
        self.assertTrue(headers["Authorization"].startswith("Basic "))
        self.assertNotIn("client_secret", fields)
        self.assertEqual(fields["code_verifier"], "verifier-1")
        with self.assertRaisesRegex(oidc.ProviderError, "invalid_grant"):
            self.provider.exchange_code("code-1", "https://memory.acme.test/oauth/callback", "verifier-1", CLIENT_SECRET)
        self.fake.grant("code-2", "verifier-2", "https://memory.acme.test/oauth/callback", token)
        with self.assertRaisesRegex(oidc.ProviderError, "invalid_client"):
            self.provider.exchange_code("code-2", "https://memory.acme.test/oauth/callback", "verifier-2", "wrong")

    def test_client_secret_post_when_the_provider_lists_only_that(self):
        self.fake.auth_methods = ["client_secret_post"]
        self.fake.grant("code-1", "v", "https://memory.acme.test/oauth/callback", self.fake.id_token())
        self.provider.exchange_code("code-1", "https://memory.acme.test/oauth/callback", "v", CLIENT_SECRET)
        fields, headers = self.fake.token_requests[-1]
        self.assertNotIn("Authorization", headers)
        self.assertEqual((fields["client_id"], fields["client_secret"]), (CLIENT_ID, CLIENT_SECRET))


@unittest.skipUnless(HAVE_JWT, "needs pyjwt[crypto], the server extra")
class SignInTest(Case):
    """The checks end to end, as S2b's callback will run them: exchange, verify, admit."""

    def setUp(self):
        super().setUp()
        self.fake = FakeProvider()
        self.provider = oidc.Provider(ISSUER, CLIENT_ID, fetch=self.fake.fetch)
        self.owner()

    def sign_in(self, **claims):
        self.fake.grant("code", "verifier", "https://memory.acme.test/oauth/callback", self.fake.id_token(**claims))
        answer = self.provider.exchange_code("code", "https://memory.acme.test/oauth/callback", "verifier", CLIENT_SECRET)
        return members.admit(self.store, self.provider.verify_id_token(answer["id_token"], "n-1"), self.provider.issuer)

    def test_the_first_owner_and_an_invited_member(self):
        self.assertEqual(self.sign_in(email="miguel@acme.test", sub="sub-miguel").role, "owner")
        with self.assertRaises(members.Refused):
            self.sign_in()
        members.invite(self.store, "alice@acme.test", "alice", "reader", "Platform")
        self.assertEqual(self.sign_in(email="ALICE@acme.test").role, "reader")
        self.assertEqual(active_member(self.store, "bob").status, "active")


if __name__ == "__main__":
    unittest.main()

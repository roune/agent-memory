#!/usr/bin/env python3
"""The review page's markup: the bar, the bundle sheet, and what each form submits.

Standard library only. render_page runs without a server (status None), with a
temporary HOME for the identity file; test_cutover.py covers the page over HTTP
with stub servers. docs/review-ui-plan.md describes the design.
"""

import html
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import agent_memory  # noqa: E402

A, B, C = ("a" * 40, "b" * 40, "c" * 40)


class FormControls(HTMLParser):
    """What each form on a page submits, as a browser without JS would send it.

    A form's controls are its own and those joined to it with form=. Disabled
    controls, and controls in a disabled fieldset, are left out, as are
    unchecked radios and checkboxes. A select sends its selected option, else
    its first. Buttons are listed apart, with the form they submit.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.fields = {}  # form id -> [(name, value)]
        self.buttons = []  # (form id, text, attrs)
        self._form = None
        self._fieldsets = []
        self._select = None
        self._textarea = None
        self._button = None
        self._option = None

    def _owner(self, attrs):
        return attrs.get("form") or self._form

    def _off(self, attrs):
        return "disabled" in attrs or any(self._fieldsets)

    def _add(self, owner, name, value):
        self.fields.setdefault(owner, []).append((name, value))

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self._form = attrs.get("id") or attrs.get("action")
            self.fields.setdefault(self._form, [])
        elif tag == "fieldset":
            self._fieldsets.append("disabled" in attrs)
        elif tag == "input":
            kind = attrs.get("type", "text")
            if not attrs.get("name") or self._off(attrs) or kind in ("submit", "button", "reset"):
                return
            if kind in ("radio", "checkbox") and "checked" not in attrs:
                return
            self._add(self._owner(attrs), attrs["name"], attrs.get("value", "on" if kind in ("radio", "checkbox") else ""))
        elif tag == "select":
            self._select = {"attrs": attrs, "options": []}
        elif tag == "option" and self._select is not None:
            self._option = {"value": attrs.get("value"), "text": "", "selected": "selected" in attrs}
            self._select["options"].append(self._option)
        elif tag == "textarea":
            self._textarea = {"attrs": attrs, "text": ""}
        elif tag == "button":
            self._button = {"attrs": attrs, "text": ""}

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "fieldset" and self._fieldsets:
            self._fieldsets.pop()
        elif tag == "option":
            self._option = None
        elif tag == "select" and self._select is not None:
            attrs, options = self._select["attrs"], self._select["options"]
            self._select = None
            if attrs.get("name") and not self._off(attrs) and options:
                chosen = next((option for option in options if option["selected"]), options[0])
                value = chosen["value"] if chosen["value"] is not None else chosen["text"]
                self._add(self._owner(attrs), attrs["name"], value)
        elif tag == "textarea" and self._textarea is not None:
            attrs, text = self._textarea["attrs"], self._textarea["text"]
            self._textarea = None
            if attrs.get("name") and not self._off(attrs):
                # The parser keeps the newline after <textarea>, which a browser drops.
                self._add(self._owner(attrs), attrs["name"], text[1:] if text.startswith("\n") else text)
        elif tag == "button" and self._button is not None:
            attrs = self._button["attrs"]
            self.buttons.append((self._owner(attrs), self._button["text"].strip(), attrs))
            self._button = None

    def handle_data(self, data):
        if self._option is not None:
            self._option["text"] += data
        elif self._textarea is not None:
            self._textarea["text"] += data
        if self._button is not None:
            self._button["text"] += data


def form_controls(page):
    parser = FormControls()
    parser.feed(page)
    parser.close()
    return parser


def submitted(page, form_id):
    """{name: value} the form sends; a name sent twice is a test failure, as the server keeps only the first."""
    pairs = form_controls(page).fields[form_id]
    names = [name for name, _ in pairs]
    duplicated = {name for name in names if names.count(name) > 1}
    if duplicated:
        raise AssertionError(f"{form_id} sends {sorted(duplicated)} more than once")
    return dict(pairs)


# Every field the Approve form sent before R2, without a server configured.
APPROVE_FIELDS = {
    "session_id", "tool", "commit", "kind", "domain", "text", "org", "team", "person", "occurred_at",
    "remote_repo", "record", "subject", "alarm", "look_at", "supersedes", "superseded_by", "updates",
}


class Page(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.module = agent_memory
        home = mock.patch.dict(os.environ, {"HOME": str(self.root / "home")})
        home.start()
        self.addCleanup(home.stop)
        self.identity("org = roune\nteam = core\nperson = dev\n")
        # A session bundle's candidates come from git; these tests give them directly, where the card looks them up.
        self.candidates = {}
        candidates = mock.patch.object(
            agent_memory.inbox, "candidate_commits", lambda item: self.candidates.get(item["session_id"], [])
        )
        candidates.start()
        self.addCleanup(candidates.stop)

    def identity(self, text):
        path = self.module.identity_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def git_bundle(self, **extra):
        item = {
            "session_id": "land-x",
            "tool": "git",
            "repo": str(self.root / "repo"),
            "ended_at": "2026-11-06T10:00:00+00:00",
            "draft": {"kind": "change", "domain": "code", "text": "why", "commit": B},
            "land": {
                "remote_repo": "github.com/example/proj",
                "pull_request": 5,
                "commits": [{"sha": A, "subject": "one"}, {"sha": B, "subject": "two"}],
            },
            "last_assistant_message": "",
        }
        item.update(extra)
        return item

    def session_bundle(self, **extra):
        item = {
            "session_id": "9c2e7d14-5b1a-4f0e-8d3a-1e6b2c9f4a77",
            "tool": "claude-code",
            "repo": str(self.root / "repo"),
            "ended_at": "2026-11-06T09:15:02+00:00",
            "draft": {"kind": "learning", "domain": "operations", "text": "the lock was stale"},
            "land": {"remote_repo": "gitlab.example.com/team/api"},
            "last_assistant_message": "I traced the failure to the migration lock.",
        }
        item.update(extra)
        return item

    def render(self, items, include_all=False, **kwargs):
        return self.module.render_page(items, include_all, **kwargs)

    def anchor(self, item):
        return self.module.bundle_anchor(item)


class ApproveFormTest(Page):
    def test_a_git_bundle_sends_every_field_it_sent_before(self):
        item = self.git_bundle()
        sent = submitted(self.render([item]), f"approve-{self.anchor(item)}")
        self.assertEqual(set(sent), APPROVE_FIELDS)
        self.assertEqual(sent["commit"], B)
        self.assertEqual(sent["kind"], "change")
        self.assertEqual(sent["text"], "why")
        self.assertEqual((sent["org"], sent["team"], sent["person"]), ("roune", "core", "dev"))
        self.assertEqual(sent["remote_repo"], "github.com/example/proj")
        self.assertEqual(sent["occurred_at"], "2026-11-06T10:00:00+00:00")

    def test_a_session_bundle_sends_the_checked_candidate(self):
        item = self.session_bundle(draft={"kind": "change", "domain": "code", "text": "t", "commit": B})
        self.candidates[item["session_id"]] = [{"sha": A, "subject": "one"}, {"sha": B, "subject": "two"}]
        page = self.render([item])
        sent = submitted(page, f"approve-{self.anchor(item)}")
        self.assertEqual(set(sent), APPROVE_FIELDS)
        self.assertEqual(sent["commit"], B)
        self.assertEqual(page.count('type="radio" name="commit"'), 2)

    def test_a_session_without_commits_sends_no_commit_and_no_change(self):
        item = self.session_bundle()
        page = self.render([item])
        sent = submitted(page, f"approve-{self.anchor(item)}")
        self.assertEqual(set(sent), APPROVE_FIELDS - {"commit"})
        self.assertEqual(sent["kind"], "learning")
        self.assertRegex(page, r'<input type="radio" name="kind" id="[^"]+" value="change" disabled')

    def test_approve_and_reject_are_footer_buttons_of_their_own_forms(self):
        item = self.git_bundle()
        anchor = self.anchor(item)
        controls = form_controls(self.render([item]))
        # Not the Approve form's disabled default button, which only stops Enter from approving.
        buttons = {text: form for form, text, attrs in controls.buttons if "disabled" not in attrs}
        self.assertEqual(buttons, {"Approve": f"approve-{anchor}", "Reject": f"reject-{anchor}"})
        # A Reject never sends what the Approve form holds.
        self.assertEqual(submitted(self.render([item]), f"reject-{anchor}"), {"session_id": "land-x", "tool": "git"})

    def test_two_bundles_have_their_own_forms(self):
        first, second = self.git_bundle(), self.session_bundle()
        page = self.render([first, second])
        self.assertEqual(submitted(page, f"approve-{self.anchor(first)}")["session_id"], "land-x")
        self.assertEqual(submitted(page, f"approve-{self.anchor(second)}")["session_id"], second["session_id"])
        self.assertEqual(len({self.anchor(first), self.anchor(second)}), 2)


class BundleSheetTest(Page):
    def test_the_header_names_owner_and_repo_the_source_and_the_time(self):
        item = self.git_bundle()
        page = self.render([item])
        self.assertIn(f'<h2 id="{self.anchor(item)}-h">example/proj</h2>', page)
        self.assertIn('<time datetime="2026-11-06T10:00:00+00:00"', page)
        self.assertRegex(page, r'<span class="badge"><svg[^>]*><use href="#i-commit"/></svg>git</span>')

    def test_the_pr_badge_links_only_for_a_github_remote(self):
        page = self.render([self.git_bundle()])
        self.assertIn('href="https://github.com/example/proj/pull/5"', page)
        item = self.git_bundle()
        item["land"]["remote_repo"] = "gitlab.example.com/team/proj"
        page = self.render([item])
        self.assertNotIn("/pull/5", page)
        self.assertRegex(page, r'<span class="badge"><svg[^>]*><use href="#i-pr"/></svg>#5</span>')

    def test_a_session_id_shows_short_and_whole_in_its_tooltip(self):
        item = self.session_bundle()
        page = self.render([item])
        self.assertIn(f'data-tooltip="claude-code {item["session_id"]}" data-placement="bottom">9c2e7d14</span>', page)
        note = self.session_bundle(session_id="release-checklist", tool="note")
        self.assertIn(">release-checklist</span>", self.render([note]))
        self.assertIn('<use href="#i-note"/></svg>Note</span>', self.render([note]))

    def test_the_note_label_follows_kind_and_files_as_names_the_id(self):
        item = self.session_bundle()
        page = self.render([item])
        self.assertIn(f'<label for="{self.anchor(item)}-text" data-note-label>What was learned</label>', page)
        self.assertIn(f"<code data-files-as>dev-learning-{item['session_id']}</code>", page)
        page = self.render([self.git_bundle()])
        self.assertIn("data-note-label>What this change was for</label>", page)

    def test_the_last_agent_message_is_a_quote(self):
        page = self.render([self.session_bundle()])
        self.assertIn('<span class="label">Last agent message</span><blockquote class="said">I traced', page)

    def test_filed_under_stays_closed_when_nothing_needs_a_look(self):
        page = self.render([self.git_bundle()])
        self.assertIn('<details class="filed">', page)
        self.assertIn('<span>Org</span><span data-kv="org">roune</span>', page)
        self.assertIn('<span>Repo</span><span data-kv="remote_repo">github.com/example/proj</span>', page)

    def test_filed_under_opens_for_a_blank_identity_value(self):
        self.identity("org = roune\nteam = \nperson = dev\n")
        page = self.render([self.git_bundle()])
        self.assertIn('<details class="filed" open>', page)
        self.assertIn('<span>Team</span><span data-kv="team"><span class="missing">Not set</span></span>', page)

    def test_filed_under_opens_for_a_blank_remote_repo_id(self):
        item = self.session_bundle(land={})
        page = self.render([item])
        self.assertIn('<details class="filed" open>', page)
        self.assertIn('name="remote_repo" type="text" value=""', page)

    def test_linked_record_starts_closed(self):
        # No draft carries its fields, so it never has a value to show.
        page = self.render([self.git_bundle()])
        self.assertIn('<details class="linked">', page)
        self.assertNotIn('<details class="linked" open>', page)


class KindAndDomainTest(Page):
    def radios(self, page, anchor, name):
        """[(value, checked, disabled)] for one bundle's Kind or Domain radios, in order."""
        found = re.findall(rf'<input type="radio" name="{name}" id="{anchor}-{name}-\w+" value="(\w+)"([^>]*)>', page)
        return [(value, " checked" in rest, " disabled" in rest) for value, rest in found]

    def test_a_bundle_without_commits_shows_change_disabled_with_its_reason(self):
        item = self.session_bundle()
        anchor = self.anchor(item)
        page = self.render([item])
        self.assertEqual(
            self.radios(page, anchor, "kind"),
            [("change", False, True), ("learning", True, False), ("decision", False, False)],
        )
        self.assertIn(f'<fieldset class="seg" aria-describedby="{anchor}-kind-why">\n<legend>Kind</legend>', page)
        self.assertIn(f'<p class="hint" id="{anchor}-kind-why">No commit yet, so this can&#x27;t be a change.</p>', page)
        # With commits, Change is a choice like the others, and there is no reason to give.
        item = self.git_bundle()
        page = self.render([item])
        self.assertEqual([disabled for _, _, disabled in self.radios(page, self.anchor(item), "kind")], [False] * 3)
        self.assertNotIn("-kind-why", page)

    def test_the_checked_radio_matches_todays_default_kind_and_domain(self):
        with_commits = [{"sha": A, "subject": "one"}]
        cases = [
            (self.git_bundle(), None, ("change", "code")),
            (self.session_bundle(), None, ("learning", "operations")),
            # A change needs a commit, so a draft that says change falls back to learning, as the select did.
            (self.session_bundle(draft={"kind": "change", "domain": "code", "text": "t"}), None, ("learning", "code")),
            (self.session_bundle(draft={"kind": "bogus", "domain": "bogus", "text": "t"}), with_commits, ("change", "code")),
            (self.session_bundle(draft={"kind": "decision", "domain": "architecture", "text": "t"}), with_commits, ("decision", "architecture")),
        ]
        for item, candidates, (kind, domain) in cases:
            with self.subTest(draft=item["draft"], commits=bool(candidates)):
                self.candidates = {item["session_id"]: candidates} if candidates else {}
                page = self.render([item])
                anchor = self.anchor(item)
                sent = submitted(page, f"approve-{anchor}")
                self.assertEqual((sent["kind"], sent["domain"]), (kind, domain))
                for name in ("kind", "domain"):
                    self.assertEqual(sum(checked for _, checked, _ in self.radios(page, anchor, name)), 1)

    def test_each_kind_carries_its_note_label_and_its_dot(self):
        item = self.git_bundle()
        anchor = self.anchor(item)
        page = self.render([item])
        for kind, label in self.module.NOTE_LABELS.items():
            with self.subTest(kind):
                self.assertRegex(page, rf'value="{kind}"[^>]* data-note="{re.escape(html.escape(label))}">')
                self.assertIn(
                    f'<label class="k-{kind}" for="{anchor}-kind-{kind}"><span class="dot"></span>{kind.capitalize()}</label>', page
                )
        self.assertIn(f'<label for="{anchor}-domain-operations">Operations</label>', page)

    def test_every_id_on_a_page_of_several_bundles_is_unique(self):
        notes = self.session_bundle(session_id="release-checklist", tool="note")
        page = self.render([self.git_bundle(), self.session_bundle(), notes], include_all=True)
        ids = re.findall(r'\sid="([^"]+)"', page)
        self.assertEqual(len(ids), len(set(ids)), sorted(i for i in ids if ids.count(i) > 1))
        # Every label for= names one of them.
        self.assertLessEqual(set(re.findall(r'<label[^>]* for="([^"]+)"', page)), set(ids))


class NextBundleTest(Page):
    def test_each_form_names_the_bundle_after_it_and_keeps_the_tab(self):
        bundles = [self.git_bundle(), self.session_bundle(), self.session_bundle(session_id="release-checklist", tool="note")]
        a = [self.anchor(item) for item in bundles]
        page = self.render(bundles)
        self.assertIn(f'<form id="approve-{a[0]}" method="post" action="/approve?next={a[1]}">', page)
        self.assertIn(f'<form id="reject-{a[1]}" method="post" action="/reject?next={a[2]}">', page)
        # The last bundle has none after it: the page opens at the top.
        self.assertIn(f'<form id="approve-{a[2]}" method="post" action="/approve">', page)
        page = self.render(bundles[:2], include_all=True)
        self.assertIn(f'<form id="approve-{a[0]}" method="post" action="/approve?all=1&amp;next={a[1]}">', page)
        self.assertIn(f'<form id="reject-{a[1]}" method="post" action="/reject?all=1">', page)

    def test_an_anchor_is_always_an_id_the_handler_takes(self):
        for session_id in ("s1", "a b", "x/../y", "ü", "a" * 200, '"><script>'):
            with self.subTest(session_id=session_id):
                anchor = self.anchor({"tool": "claude-code", "session_id": session_id})
                self.assertRegex(anchor, r"\A[A-Za-z0-9_-]{1,100}\Z")
                self.assertEqual(anchor, self.anchor({"tool": "claude-code", "session_id": session_id}))


class BarTest(Page):
    def test_the_tabs_link_queue_and_all_inbox_and_mark_the_current_one(self):
        page = self.render([self.git_bundle()], counts={"queue": 1, "all": 3})
        self.assertRegex(page, r'<a href="/" aria-current="page" title="[^"]+">Queue <span class="n">1</span></a>')
        self.assertRegex(page, r'<a href="/\?all=1" title="[^"]+">All inbox <span class="n">3</span></a>')
        page = self.render([self.git_bundle()], include_all=True, counts={"queue": 1, "all": 3})
        self.assertRegex(page, r'<a href="/" title="[^"]+">Queue')
        self.assertRegex(page, r'<a href="/\?all=1" aria-current="page" title="[^"]+">All inbox')
        self.assertNotIn("Show the hidden sessions", page)

    def test_the_done_message_is_a_status_line_in_the_bar(self):
        page = self.render([], done="sent")
        bar = page.split('<header class="bar">', 1)[1].split("</header>", 1)[0]
        self.assertIn('<p class="done ok" role="status">', bar)
        self.assertIn("Approved and sent to the server.", bar)
        self.assertNotIn('role="status"', self.render([], done="bogus"))

    def test_a_hidden_bundle_on_all_inbox_says_why_and_how_to_pin_it(self):
        item = self.session_bundle(
            hidden={"label": "Not on main yet", "why": "Nothing on main since…", "keep_hint": "The queue hides it. To pin it there:", "keep": "agent-memory keep s1 --tool claude-code"}
        )
        page = self.render([item], include_all=True)
        self.assertIn('<span class="badge warn" data-tooltip="Nothing on main since…" data-placement="bottom">Not on main yet</span>', page)
        self.assertIn("<code>agent-memory keep s1 --tool claude-code</code>", page)
        self.assertNotIn("Not on main yet", self.render([self.session_bundle()], include_all=True))

    def test_a_placeholder_in_a_draft_or_the_done_line_stays_text(self):
        # One pass over the template: ?to=__ITEMS__ once printed the queue twice.
        item = self.git_bundle(draft={"kind": "change", "domain": "code", "text": "__ITEMS__ __BAR__", "commit": B})
        page = self.render([item], done="sent", sent_to="__ITEMS__")
        self.assertEqual(page.count('<article class="bundle"'), 1)
        self.assertEqual(page.count('<header class="bar">'), 1)


class ReadableTimeTest(Page):
    def test_today_yesterday_this_year_and_older(self):
        # Local noon, so an hour earlier is still today in any time zone.
        now = datetime(2026, 12, 4, 12, 0).astimezone()
        def shown(delta):
            return self.module.readable_time((now - delta).isoformat(), now=now)
        # Each expected time in this machine's zone on its own date: 40 and 400 days back can cross DST.
        def local(delta):
            return (now - delta).astimezone()
        self.assertEqual(shown(timedelta(hours=1)), f"Today, {local(timedelta(hours=1)):%H:%M}")
        self.assertTrue(shown(timedelta(days=1)).startswith("Yesterday, "))
        earlier = local(timedelta(days=40))
        self.assertEqual(shown(timedelta(days=40)), f"{earlier.day} {earlier:%b}, {earlier:%H:%M}")
        older = local(timedelta(days=400))
        self.assertEqual(shown(timedelta(days=400)), f"{older.day} {older:%b %Y}, {older:%H:%M}")

    def test_a_value_that_isnt_a_time_is_shown_as_it_is(self):
        self.assertEqual(self.module.readable_time("whenever"), "whenever")
        self.assertEqual(self.module.readable_time(""), "")
        # A time at the edge of the calendar can't move to this zone: the page still opens.
        self.assertEqual(self.module.readable_time("0001-01-01T00:00:00+05:00"), "0001-01-01T00:00:00+05:00")



def status_for(url="http://127.0.0.1:8765", **extra):
    """A page status as page_status returns it, for a home server at url."""
    status = {
        "configured": True,
        "url": url,
        "connected": True,
        "error": "",
        "who": {"auth": "off"},
        "config": {"url": url, "token": None},
        "outbox": {"queued": 0, "oldest": None},
        "failed": [],
        "whos": {url: {"auth": "off"}},
        "homes": {url},
    }
    status.update(extra)
    return status


class StatesTest(Page):
    """Each state renders from its status: no bundles, no server, a server that didn't answer, a failed item, a long note."""

    def routes(self, url="http://127.0.0.1:8765"):
        path = self.root / "home" / ".config" / "agent-memory" / "servers.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"[servers.default]\nurl = '{url}'\n[[routes]]\nrepo = '*'\nhome = 'default'\n", encoding="utf-8")

    def footer(self, page):
        return re.search(r"<footer>(.*?)</footer>", page, re.S).group(1)

    def test_an_empty_inbox_says_what_fills_it(self):
        page = self.render([], counts={"queue": 0, "all": 0})
        self.assertIn('<h2 id="empty-h">The inbox is empty</h2>', page)
        self.assertIn("<code>agent-memory land &lt;repo&gt; --since 72</code>", page)
        self.assertIn("<code>agent-memory install --git-repo &lt;repo&gt;</code>", page)
        self.assertNotIn('href="/?all=1">All inbox</a> has', page)

    def test_an_empty_queue_leads_to_what_all_inbox_holds(self):
        page = self.render([], counts={"queue": 0, "all": 3})
        self.assertIn('<h2 id="empty-h">Nothing in the queue</h2>', page)
        self.assertIn('<a href="/?all=1">All inbox</a> has 3 sessions', page)
        self.assertIn("<code>agent-memory keep &lt;session-id&gt;</code>", page)
        # All inbox itself, empty, is the empty inbox.
        self.assertIn("The inbox is empty", self.render([], True, counts={"queue": 0, "all": 0}))

    def test_no_server_says_so_in_a_chip_a_line_and_each_footer(self):
        status = status_for(configured=False, url=None, connected=False, error=self.module.NO_SERVER, config=None, whos={}, homes=set())
        page = self.render([self.git_bundle()], status=status)
        self.assertIn('<p class="notice bad">No agent-memory server is configured', page)
        self.assertIn(">No server</span>", page)
        self.assertIn("Approve and Reject need a server.", self.footer(page))

    def test_no_route_names_the_command_in_the_footer(self):
        path = self.root / "home" / ".config" / "agent-memory" / "servers.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[servers.acme]\nurl = 'http://127.0.0.1:8765'\n[[routes]]\nrepo = 'github.com/acme/*'\nhome = 'acme'\n", encoding="utf-8")
        footer = self.footer(self.render([self.git_bundle()], status=status_for()))
        self.assertIn("No route sends this repo to a server", footer)
        self.assertIn("<code>agent-memory route set github.com/example/proj &lt;server&gt;</code>", footer)

    def test_a_server_that_did_not_answer_is_named_once_and_each_footer_says_the_note_queues(self):
        url = "http://127.0.0.1:9"
        self.routes(url)
        error = f"the server at {url} did not answer: connection refused"
        status = status_for(url, connected=False, error=error, who=None, whos={url: None})
        page = self.render([self.git_bundle()], status=status)
        self.assertIn(f'<p class="notice warn">Offline: the server at <code>{url}</code> did not answer: connection refused.', page)
        self.assertEqual(page.count(f"<code>{url}</code>"), 1)
        self.assertIn("Queues for default", self.footer(page))
        self.assertIn("didn't answer", self.footer(page))
        # Connected, the footer says where the note goes.
        self.assertIn("Sends to default", self.footer(self.render([self.git_bundle()], status=status_for(url))))

    def test_a_server_that_refused_this_cli_never_says_the_note_queues(self):
        # A 4xx from whoami: Approve gets the same answer, and deliver() raises Refused and queues nothing.
        url = "http://127.0.0.1:9"
        self.routes(url)
        error = self.module.server_client.explain(self.module.server_client.ServerError(401, "invalid token"))
        status = status_for(url, connected=False, error=error, who=None, whos={url: None}, refused={url})
        page = self.render([self.git_bundle()], status=status)
        footer = self.footer(page)
        self.assertIn("refused this CLI, so Approve won't go through", footer)
        self.assertNotIn("Queues", footer)
        self.assertIn(f'<p class="notice bad">Refused by <code>{url}</code>: invalid token. If it has sign-in, run agent-memory login; else connect again', page)
        self.assertIn("nothing is queued", page)
        self.assertNotIn("wait in the outbox", page)
        self.assertIn('<span class="chip bad"', page)
        self.assertIn("refused</span>", page)

    def test_page_status_tells_a_refusal_from_no_answer(self):
        view = self.module.review_view
        client = self.module.server_client
        config = {"url": "http://127.0.0.1:9", "token": "t"}
        for raised, refused in (
            (client.ServerError(401, "invalid token"), True),
            (client.ServerError(403, "no write scope"), True),
            (client.ServerError(503, "unavailable"), False),
            (client.ServerUnreachable("the server at http://127.0.0.1:9 did not answer"), False),
        ):
            with self.subTest(raised=raised):
                with mock.patch.object(view.server_client, "read_config", return_value=config), mock.patch.object(
                    view.server_client.Client, "whoami", side_effect=raised
                ):
                    status = view.page_status()
                self.assertFalse(status["connected"])
                self.assertEqual(view.refused(status, config["url"]), refused)

    def test_an_offline_line_ends_once_and_codes_the_whole_url(self):
        render = self.module.review_render
        url = "http://127.0.0.1:8765"
        said = f"the server at {url}/v1/whoami answered HTML: is that the agent-memory server?"
        self.assertEqual(render.offline_text(url, said), f"Offline: {said}")
        self.assertIn(f"<code>{url}/v1/whoami</code> answered", render.offline_line(url, said))
        self.assertEqual(render.offline_text(url, "timed out."), f"Offline: {url} didn't answer (timed out).")

    def test_a_failed_item_shows_its_error_and_its_own_commands(self):
        item = {
            "op": "memory",
            "status": 400,
            "error": "occurred_at needs a time zone",
            "created_at": "2026-11-06T10:00:00+00:00",
            "body": {"repo": "github.com/example/proj", "text": "bad <b>one</b>"},
        }
        status = status_for(failed=[(Path("1700000000-abc.json"), item), (Path("broken.json"), None)])
        page = self.render([], status=status, counts={"queue": 0, "all": 0})
        panel = re.search(r'<section class="failed".*?</section>', page, re.S).group(0)
        self.assertIn('<h2 id="failed-h">Failed <span class="n">2</span></h2>', panel)
        self.assertIn('<p class="error">400 occurred_at needs a time zone</p>', panel)
        self.assertIn("bad &lt;b&gt;one&lt;/b&gt;", panel)
        # Each command in its own block, naming this item.
        self.assertIn("<dt><code>agent-memory sync --retry-failed</code></dt>", panel)
        self.assertIn("<dt><code>agent-memory sync --resolve 1700000000-abc drop</code></dt>", panel)
        self.assertIn("<dt><code>agent-memory sync --resolve broken drop</code></dt>", panel)
        self.assertIn("is not readable", panel)

    def test_a_long_note_shows_its_line(self):
        long = self.render([self.git_bundle(draft={"kind": "change", "domain": "code", "text": "x" * (self.module.LONG_TEXT_CHARS + 1), "commit": B})])
        self.assertRegex(long, r'<p class="long" data-long-note aria-live="polite">')
        short = self.render([self.git_bundle()])
        self.assertRegex(short, r'<p class="long" data-long-note aria-live="polite" hidden>')


class IndexTest(Page):
    """Over five bundles, an index sits above them, one row per bundle, in page order."""

    def bundles(self, count):
        return [self.git_bundle(session_id=f"land-{number}") for number in range(count)]

    def test_six_bundles_get_an_index_and_five_do_not(self):
        self.assertNotIn('<nav class="index"', self.render(self.bundles(5)))
        items = self.bundles(6)
        page = self.render(items)
        index = re.search(r'<nav class="index".*?</nav>', page, re.S).group(0)
        self.assertIn('<h2 id="index-h">6 bundles</h2>', index)
        self.assertEqual(re.findall(r'<a href="#([^"]+)">', index), [self.anchor(item) for item in items])
        # Kind as a dot and a word, the repo, the note's first line and the time.
        self.assertIn('<span class="kind k-change"><span class="dot" aria-hidden="true"></span>Change</span>', index)
        self.assertIn('<span class="repo">example/proj</span>', index)
        self.assertIn('<span class="line">why</span>', index)
        self.assertIn('<time datetime="2026-11-06T10:00:00+00:00">', index)
        # The index comes before the first bundle, and the j and k hint waits for the script.
        self.assertLess(page.index('<nav class="index"'), page.index('<article class="bundle"'))
        self.assertIn('<p class="keys" data-keys hidden>', index)

    def test_a_long_first_line_is_cut(self):
        self.assertEqual(self.module.review_render.first_line("\n\n  " + "w" * 200 + "\nsecond"), "w" * 139 + "…")
        self.assertEqual(self.module.review_render.first_line(""), "")

    def test_index_has_bulk_reject_checkboxes_and_no_bulk_approve(self):
        items = self.bundles(6)
        page = self.render(items)
        index = re.search(r'<nav class="index".*?</nav>', page, re.S).group(0)
        self.assertIn('action="/reject-bulk"', index)
        self.assertIn('data-bulk-form', index)
        self.assertNotIn("Approve selected", page)
        self.assertNotIn("approve-bulk", page)
        tokens = re.findall(r'<input type="checkbox" name="bundle" value="([^"]+)"', index)
        self.assertEqual(tokens, [f"git:land-{i}" for i in range(6)])

    def test_quick_clear_renders_stale_and_hidden_forms_with_exact_bundle_tokens(self):
        now = datetime(2026, 12, 6, 12, 0, 0).astimezone()
        old1 = self.git_bundle(session_id="old-1", ended_at="2026-11-20T10:00:00+00:00")
        old2 = self.git_bundle(session_id="old-2", ended_at="2026-11-21T10:00:00+00:00")
        hid = lambda sid: self.session_bundle(
            session_id=sid,
            ended_at="2026-12-06T10:00:00+00:00",
            hidden={
                "label": "No files touched",
                "why": "none",
                "keep_hint": "Pin it:",
                "keep": f"agent-memory keep {sid}",
            },
        )
        page = self.module.render_page([old1, old2, hid("hid-1"), hid("hid-2")], include_all=True, now=now)
        controls = form_controls(page)
        self.assertEqual(controls.fields.get("quick-clear-stale"), [("bundle", "git:old-1"), ("bundle", "git:old-2")])
        self.assertEqual(
            controls.fields.get("quick-clear-hidden"),
            [("bundle", "claude-code:hid-1"), ("bundle", "claude-code:hid-2")],
        )
        self.assertIn("Reject older than 7d (2)", page)
        self.assertIn("Reject 2 hidden", page)
        # On Queue (include_all=False), hidden button doesn't show.
        queue_page = self.module.render_page([old1, old2], include_all=False, now=now)
        self.assertIn("quick-clear-stale", queue_page)
        self.assertNotIn("quick-clear-hidden", queue_page)
        # A single stale bundle doesn't clutter the page with a bulk button.
        single_page = self.module.render_page([old1], include_all=False, now=now)
        self.assertNotIn("quick-clear-stale", single_page)

    def test_bulk_rejected_done_line_and_title(self):
        page = self.module.render_page([], False, done="bulk-rejected", count="4")
        self.assertIn("<title>Rejected 4 bundles – Review – agent-memory</title>", page)
        self.assertIn("Rejected 4 bundles.", page)
        queued = self.module.render_page([], True, done="bulk-rejected-queued", count="2")
        self.assertIn("Rejected 2 bundles: git rejections queued", queued)
        # Non-ASCII Unicode digits (e.g. "²") must not raise ValueError.
        weird = self.module.render_page([], False, done="bulk-rejected", count="²")
        self.assertIn("Rejected bundles.", weird)


if __name__ == "__main__":
    unittest.main()


class ReviewFixesTest(Page):
    """What PR 56's review asked for: the outcome in the title, no approve on Enter, and what Approve falls back to."""

    def test_the_title_says_what_the_last_approve_or_reject_did(self):
        # A page load doesn't announce role="status", and the page opens past the bar: a screen reader reads the title.
        self.assertIn("<title>Review – agent-memory</title>", self.render([]))
        self.assertIn("<title>Approved and queued for team – Review – agent-memory</title>", self.render([], done="queued", sent_to="team"))
        self.assertIn("<title>Rejected – Review – agent-memory</title>", self.render([], done="rejected"))
        self.assertIn("<title>Review – agent-memory</title>", self.render([], done="<b>"))

    def test_enter_in_the_approve_form_never_approves(self):
        # Implicit submission clicks the form's default button, its first submit button: a disabled one does nothing.
        page = self.render([self.session_bundle(), self.git_bundle()])
        for item in (self.session_bundle(), self.git_bundle()):
            anchor = self.anchor(item)
            form = page.split(f'<form id="approve-{anchor}"', 1)[1].split("</form>", 1)[0]
            self.assertRegex(form, r'^[^>]*>\s*<button type="submit" disabled hidden></button>')
            # Only that disabled default submit button may submit inside the form; any other button must be type="button".
            buttons = re.findall(r"<button\b[^>]*>", form)
            submit_buttons = [tag for tag in buttons if 'type="button"' not in tag]
            self.assertEqual(len(submit_buttons), 1, buttons)

    def test_session_draft_helpers_keep_textarea_blank_and_skip_git_and_note(self):
        # Session with commits + last message gets both hidden helpers, while textarea stays blank.
        session = self.session_bundle(draft={}, last_assistant_message="Root cause was a race.")
        commits = [{"sha": A, "subject": "Fix race", "body": "Fix race\n\nDetails here.\n\nCo-Authored-By: Bot <b@e.st>"}]
        with mock.patch.object(self.module.inbox, "candidate_commits", return_value=commits):
            page = self.render([session])
        self.assertIn('data-draft-helpers hidden', page)
        self.assertIn('data-fill-commit', page)
        self.assertIn('data-fill-message', page)
        self.assertIn('data-commit-text="Fix race\n\nDetails here."', page)
        self.assertNotIn("Co-Authored-By", page)
        self.assertIn(f'id="{self.anchor(session)}-text" name="text" data-long-chars="1800"></textarea>', page)

        # Session with no commits and no last message gets no helper bar.
        empty_session = self.session_bundle(draft={}, last_assistant_message="")
        with mock.patch.object(self.module.inbox, "candidate_commits", return_value=[]):
            empty_page = self.render([empty_session])
        self.assertNotIn("data-draft-helpers", empty_page)

        # Git and note bundles never render session draft helpers.
        git_page = self.render([self.git_bundle()])
        self.assertNotIn("data-draft-helpers", git_page)
        note_bundle = self.session_bundle(tool="note", last_assistant_message="ignored")
        note_page = self.render([note_bundle])
        self.assertNotIn("data-draft-helpers", note_page)

    def test_with_auth_off_each_identity_field_carries_what_approve_falls_back_to(self):
        page = self.render([self.session_bundle()])
        for name, value in (("org", "roune"), ("team", "core"), ("person", "dev")):
            with self.subTest(name):
                self.assertRegex(page, rf'<input name="{name}" type="text" value="{value}" data-fallback="{value}"')

    def test_kind_and_domain_names_cover_the_kinds_and_domains_approve_takes(self):
        bundle = self.module.review_bundle
        self.assertEqual(tuple(bundle.KIND_NAMES), self.module.KINDS)
        self.assertEqual(tuple(bundle.DOMAIN_NAMES), self.module.DOMAINS)

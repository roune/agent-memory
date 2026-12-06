#!/usr/bin/env python3
"""The review page's files: Pico CSS vendored unedited and pinned, our stylesheet over it, and the script.

Standard library only. docs/review-ui-plan.md says why Pico, and how review.css
beats a Pico rule without editing it.
"""

import hashlib
import html
import importlib
import re
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "scripts" / "agent_memory_assets"
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import agent_memory_assets  # noqa: E402


def load_cli():
    return importlib.import_module("agent_memory")


class PicoPinTest(unittest.TestCase):
    def test_pico_is_the_pinned_file_unedited(self):
        data = (ASSETS / agent_memory_assets.PICO).read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), agent_memory_assets.PICO_SHA256)
        self.assertIn(f"Pico CSS ✨ v{agent_memory_assets.PICO_VERSION} ".encode(), data[:200])

    def test_its_mit_licence_ships_next_to_it(self):
        text = (ASSETS / agent_memory_assets.PICO_LICENSE).read_text(encoding="utf-8")
        self.assertTrue(text.startswith("MIT License"))
        self.assertIn("Copyright (c) 2019-2024 Pico", text)

    def test_the_package_data_and_the_licence_metadata_carry_them(self):
        with open(ROOT / "pyproject.toml", "rb") as handle:
            project = tomllib.load(handle)
        package_data = project["tool"]["setuptools"]["package-data"]["agent_memory_assets"]
        for name in agent_memory_assets.REVIEW_ASSETS:
            with self.subTest(name):
                self.assertIn(name, package_data)
                self.assertTrue((ASSETS / name).is_file())
        self.assertEqual(project["project"]["license"], "PolyForm-Small-Business-1.0.0 AND MIT")
        self.assertIn(f"scripts/agent_memory_assets/{agent_memory_assets.PICO_LICENSE}", project["project"]["license-files"])


class AssetLookupTest(unittest.TestCase):
    def test_only_the_listed_names_are_read(self):
        for name in ("__init__.py", "compose.yaml", "../agent_memory.py", "", "review.css/", "REVIEW.CSS"):
            with self.subTest(name):
                with self.assertRaises(KeyError):
                    agent_memory_assets.asset_bytes(name)

    def test_the_version_is_the_content_hash(self):
        for name in agent_memory_assets.REVIEW_ASSETS:
            with self.subTest(name):
                data = (ASSETS / name).read_bytes()
                self.assertEqual(agent_memory_assets.asset_bytes(name), data)
                self.assertEqual(agent_memory_assets.asset_version(name), hashlib.sha256(data).hexdigest()[:12])


def plain_root_blocks(css):
    """The body of every innermost rule, inside @media too, whose selector list has a plain :root."""
    return [
        body
        for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
        if ":root" in [selector.strip() for selector in selectors.split(",")]
    ]


class ReviewCssTest(unittest.TestCase):
    def setUp(self):
        # The rules, without the comments that explain them.
        self.css = re.sub(r"/\*.*?\*/", "", (ASSETS / "review.css").read_text(encoding="utf-8"), flags=re.DOTALL)

    def test_it_beats_pico_by_scope_never_by_important(self):
        self.assertNotIn("!important", self.css)

    def test_no_served_css_loads_anything_from_the_network(self):
        # The page opens offline: no web font, no CDN, no @import. Pico's only url()s are data: icons.
        pico = (ASSETS / agent_memory_assets.PICO).read_text(encoding="utf-8")
        for name, css in (("review.css", self.css), ("pico", pico)):
            with self.subTest(name):
                self.assertNotIn("@import", css)
                self.assertNotIn("@font-face", css)
                self.assertEqual(re.findall(r"url\(\s*(?!['\"]?data:)[^)]*\)", css), [])

    def test_a_plain_root_rule_sets_only_picos_sizes(self):
        # Pico sets every --pico-* colour at (0,2,0) inside its theme blocks, so a :root override of one loses.
        # Colours go in :root:root; a plain :root may set only these.
        sizes = {
            "--pico-font-size", "--pico-line-height", "--pico-border-radius", "--pico-spacing",
            "--pico-form-element-spacing-vertical", "--pico-form-element-spacing-horizontal",
        }
        blocks = plain_root_blocks(self.css)
        self.assertTrue(blocks)
        for block in blocks:
            self.assertLessEqual(set(re.findall(r"(--pico-[a-z-]+)\s*:", block)), sizes)
        self.assertIn("--pico-muted-color: light-dark(#646b79, #8b94a5)", self.css)
        self.assertIn("--pico-primary-hover-background: #006d46", self.css)

    def test_the_root_check_sees_media_queries_and_selector_lists(self):
        css = "@media (min-width: 1px) {\n  :root { --pico-color: red; }\n}\nbody, :root { --pico-primary: red; }\n:root:root { --x: 1; }"
        self.assertEqual(plain_root_blocks(css), [" --pico-color: red; ", " --pico-primary: red; "])


def contrast(one, two):
    """WCAG contrast ratio of two #rrggbb colours."""
    def luminance(colour):
        channels = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    high, low = sorted((luminance(one), luminance(two)), reverse=True)
    return (high + 0.05) / (low + 0.05)


class ContrastTest(unittest.TestCase):
    def test_text_tokens_pass_aa_on_every_surface_in_both_themes(self):
        # Warn, drop and muted are text: "Not set", the long-note line, badges, Reject. Faint is for disabled options only.
        css = (ASSETS / "review.css").read_text(encoding="utf-8")
        tokens = dict(re.findall(r"(--[a-z-]+):\s*light-dark\((#[0-9a-f]{6}),\s*#[0-9a-f]{6}\)", css))
        dark = dict(re.findall(r"(--[a-z-]+):\s*light-dark\(#[0-9a-f]{6},\s*(#[0-9a-f]{6})\)", css))
        for theme, colours in (("light", tokens), ("dark", dark)):
            for text in ("--warn", "--drop", "--pico-muted-color"):
                for surface in ("--surface", "--sunken", "--canvas", "--track"):
                    with self.subTest(theme=theme, text=text, surface=surface):
                        self.assertGreaterEqual(round(contrast(colours[text], colours[surface]), 2), 4.5)


class ReviewScriptTest(unittest.TestCase):
    def test_it_holds_what_the_inline_script_did(self):
        script = (ASSETS / "review.js").read_text(encoding="utf-8")
        self.assertIn('querySelectorAll("textarea[data-long-chars]")', script)
        self.assertIn('querySelectorAll("select[data-send-to]")', script)
        # R3: Kind is radios, and a submit shows Pico's spinner.
        self.assertIn("input[name=kind]:checked", script)
        self.assertNotIn("select[name=kind]", script)
        self.assertIn('setAttribute("aria-busy", "true")', script)
        self.assertNotIn("fetch(", script)
        self.assertNotIn("XMLHttpRequest", script)

    def test_a_page_the_browser_fills_back_in_is_worked_out_again(self):
        # Without the back-forward cache the browser restores the fields after the script ran: every pageshow,
        # not only a persisted one, sets Send to's blocks, the summary and Files as again, and re-enables the buttons.
        script = (ASSETS / "review.js").read_text(encoding="utf-8")
        handler = script.split('window.addEventListener("pageshow"', 1)[1]
        self.assertNotIn("persisted", handler)
        self.assertIn("form.reviewShow()", handler)
        self.assertIn("form.reviewRefresh()", handler)
        self.assertIn("button.disabled = false", handler)

    def test_enter_on_a_segment_is_stopped_before_chrome_clicks_approve(self):
        # The disabled default button stops Enter in a text field. For a radio Chrome clicks the first enabled submit button.
        script = (ASSETS / "review.js").read_text(encoding="utf-8")
        guard = script.split('document.addEventListener("keydown"', 1)[1].split("});", 1)[0]
        self.assertIn('event.key === "Enter"', guard)
        self.assertIn('target.type === "radio"', guard)
        self.assertIn('indexOf("approve-") === 0', guard)
        self.assertIn("event.preventDefault()", guard)

    def test_j_and_k_only_move_and_leave_fields_and_shortcuts_alone(self):
        script = (ASSETS / "review.js").read_text(encoding="utf-8")
        keys = script.split("// A long queue: j and k", 1)[1]
        self.assertIn('target.closest("input, textarea, select, [contenteditable]")', keys)
        self.assertIn("target.isContentEditable", keys)
        for modifier in ("event.altKey", "event.ctrlKey", "event.metaKey", "event.shiftKey", "event.isComposing"):
            self.assertIn(modifier, keys)
        for acting in (".submit(", ".click(", "requestSubmit", "dispatchEvent"):
            self.assertNotIn(acting, keys)
        # A quick second press counts from where the first is going.
        self.assertIn("going + 1", keys)
        self.assertIn('addEventListener("scrollend"', keys)

    def test_readable_takes_only_iso_times_as_python_does(self):
        script = (ASSETS / "review.js").read_text(encoding="utf-8")
        self.assertIn("if (!ISO.test(value)) return value;", script)
        # new Date(y, m, d) reads a year below 100 as 19xx.
        self.assertNotIn("new Date(when.getFullYear()", script)

    def test_session_draft_helpers_wire_commit_and_message_and_update_long_note(self):
        script = (ASSETS / "review.js").read_text(encoding="utf-8")
        self.assertIn("[data-draft-helpers]", script)
        self.assertIn("[data-fill-commit]", script)
        self.assertIn("[data-fill-message]", script)
        self.assertIn("area.reviewLong()", script)


class FocusRingTest(unittest.TestCase):
    def test_the_segmented_focus_ring_passes_three_to_one(self):
        # Pico's --pico-primary-focus is half-transparent jade, 1.68:1 on the light track (WCAG 1.4.11).
        css = re.sub(r"/\*.*?\*/", "", (ASSETS / "review.css").read_text(encoding="utf-8"), flags=re.DOTALL)
        ring = re.search(r"\.seg \[type=radio\]:focus-visible \+ label \{([^}]*)\}", css).group(1)
        self.assertIn("var(--pico-primary)", ring)
        self.assertNotIn("--pico-primary-focus", ring)
        # And a hidden radio never takes a click meant for its neighbour's label.
        radios = re.search(r"\.seg input\[type=radio\],\s*\.seg input\[type=radio\]:disabled \{([^}]*)\}", css).group(1)
        self.assertIn("pointer-events: none", radios)

    def test_the_ring_j_and_k_put_on_a_bundle_passes_three_to_one(self):
        # Pico's --pico-primary-focus on the canvas is 1.72:1 light and 1.95:1 dark.
        css = re.sub(r"/\*.*?\*/", "", (ASSETS / "review.css").read_text(encoding="utf-8"), flags=re.DOTALL)
        ring = re.search(r"(?m)^article\.bundle:focus-visible \{([^}]*)\}", css).group(1)
        self.assertIn("var(--pico-primary)", ring)
        self.assertNotIn("--pico-primary-focus", ring)


class PhoneTest(unittest.TestCase):
    def setUp(self):
        css = re.sub(r"/\*.*?\*/", "", (ASSETS / "review.css").read_text(encoding="utf-8"), flags=re.DOTALL)
        self.phone = css.split("@media (max-width: 700px) {", 1)[1]
        self.css = css

    def test_an_index_row_is_three_lines_on_a_phone(self):
        # Grid auto-placement never goes back to row 1: without a place, the time took a fourth line of its own.
        time = re.search(r"nav\.index time \{([^}]*)\}", self.phone).group(1)
        self.assertIn("grid-row: 1", time)
        self.assertIn("grid-column: 2", time)

    def test_the_badge_tooltip_keeps_its_left_edge_when_hovered(self):
        # Pico's hover animation ends on translate(-50%, ...): with a mouse, below 700px, it undid the left edge.
        block = self.css.split("@media (max-width: 700px) and (hover: hover) and (pointer: fine) {", 1)[1]
        rule = re.search(r"\.bundle > header \.badge\[data-tooltip\]:is\(:hover, :focus\)::before \{([^}]*)\}", block).group(1)
        self.assertIn("--pico-tooltip-slide-to: translate(0, 0.25rem)", rule)


class FooterTest(unittest.TestCase):
    def test_where_the_note_goes_flows_as_a_sentence(self):
        # As flex items, the words, the host and "which didn't answer" were three columns on a phone.
        css = re.sub(r"/\*.*?\*/", "", (ASSETS / "review.css").read_text(encoding="utf-8"), flags=re.DOTALL)
        self.assertIn("display: block", re.search(r"(?m)^\.dest \{([^}]*)\}", css).group(1))
        self.assertIn("display: flex", re.search(r"(?m)^label\.dest \{([^}]*)\}", css).group(1))


class PageLinksTest(unittest.TestCase):
    def setUp(self):
        self.cli = load_cli()
        # No identity file: the page never reads the real ~/.config.
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.cli.HOME = Path(home.name)
        self.page = self.cli.render_page([], False)

    def test_the_page_links_the_files_and_inlines_neither(self):
        head = self.page.split("</head>", 1)[0]
        pico = agent_memory_assets.asset_version(agent_memory_assets.PICO)
        ours = agent_memory_assets.asset_version("review.css")
        # Pico first, so review.css wins every tie.
        self.assertRegex(
            head,
            re.escape(f'<link rel="stylesheet" href="/assets/pico.jade.min.css?v={pico}">')
            + r"\s*"
            + re.escape(f'<link rel="stylesheet" href="/assets/review.css?v={ours}">'),
        )
        self.assertIn(f'<script src="/assets/review.js?v={agent_memory_assets.asset_version("review.js")}"></script>', self.page)
        self.assertNotIn("<style", self.page)
        self.assertNotRegex(self.page, r"<script>")
        self.assertNotRegex(self.page, r"https?://[^\"']*\.(css|js)\b")

    def test_it_declares_both_colour_schemes_and_a_viewport(self):
        self.assertIn('<meta name="color-scheme" content="light dark">', self.page)
        self.assertIn('<meta name="viewport" content="width=device-width, initial-scale=1">', self.page)
        self.assertIn('<main class="container">', self.page)

    def test_a_placeholder_in_a_bundle_stays_text(self):
        # The bundles go in last, so a placeholder in a draft can't pull in the stylesheet links.
        item = {
            "session_id": "s1",
            "tool": "claude-code",
            "repo": str(ROOT / "no-such-repo"),
            "started_at": "2026-11-01T00:00:00+00:00",
            "ended_at": "2026-11-01T01:00:00+00:00",
            "draft": {"kind": "learning", "domain": "code", "text": "__STYLES__ and __SCRIPT__"},
            "last_assistant_message": "",
        }
        page = self.cli.render_page([item], True)
        self.assertIn(html.escape("__STYLES__ and __SCRIPT__"), page)
        self.assertEqual(page.count('<link rel="stylesheet"'), 2)


if __name__ == "__main__":
    unittest.main()

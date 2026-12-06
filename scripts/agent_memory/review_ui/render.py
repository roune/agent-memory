"""Pure HTML rendering for the local review page: the bar, the notices, and the page around each bundle.

Layer 4 of the agent_memory package: depends on Layers 0-3, review_ui.view, and review_ui.bundle,
which renders each bundle's card. Zero HTTP server or socket dependencies.
"""

import html
import re
import shlex
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import agent_memory_assets
import outbox

from agent_memory import delivery, inbox
from agent_memory.review_ui import bundle, view

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>__TITLE__</title>
__STYLES__
</head>
<body>
__ICONS__
__BAR__
<main class="container">
__NOTICES__
__ITEMS__
</main>
__SCRIPT__
</body>
</html>
"""


# A 400 or 409 answer to Approve or Reject: the page's look, what went wrong, and the way back.
ERROR_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>__TITLE__ – agent-memory</title>
__STYLES__
</head>
<body>
<main class="container">
<section class="problem" aria-labelledby="problem-h">
<h1 id="problem-h">__TITLE__</h1>
__BODY__
</section>
</main>
</body>
</html>
"""


def error_page(title, body, back):
    parts = {"TITLE": html.escape(title), "STYLES": stylesheet_links(), "BODY": body + back}
    return re.sub(r"__(TITLE|STYLES|BODY)__", lambda match: parts[match.group(1)], ERROR_PAGE)


DONE = {
    "sent": ("ok", "Approved and sent to the server."),
    "queued": ("warn", "Approved and queued: the server didn't answer. agent-memory sync sends it."),
    "rejected": ("ok", "Rejected."),
    "rejected-queued": ("warn", "Rejected and queued: the server didn't answer. agent-memory sync sends it."),
    "bulk-rejected": ("ok", "Rejected."),
    "bulk-rejected-queued": ("warn", "Rejected and queued: the server didn't answer. agent-memory sync sends it."),
}

STALE_DAYS = 7


def connected_text(url, who, also=False):
    lead = "Also connected" if also else "Connected"
    if (who or {}).get("auth") == "off":
        return f"{lead} to {url}. Auth is off, so identity comes from ~/.config/agent-memory/identity."
    return f"{lead} to {url} as {delivery.describe_caller(who or {})}."


def chip(kind, label, detail):
    """A status chip in the bar. Its detail is a Pico tooltip; the dot is a child span, because a tooltip owns ::before."""
    return (
        f'<span class="chip {kind}" tabindex="0" data-tooltip="{html.escape(detail)}" data-placement="bottom">'
        f'<span class="dot" aria-hidden="true"></span>{label}</span>'
    )


def server_chip_label(name, url, suffix=""):
    shown = f'{html.escape(name)} <span class="mono">{html.escape(view.host_of(url))}</span>' if name else (
        f'<span class="mono">{html.escape(view.host_of(url))}</span>'
    )
    return shown + (f" {suffix}" if suffix else "")


def render_chips(status):
    """One chip for the home server, one for each other server the page's bundles go to, and one for the outbox."""
    if status is None:
        return ""
    names = view.server_names(status)
    url = status.get("url") or ""
    chips = []
    if not status["configured"]:
        chips.append(chip("bad", "No server", sentence(status["error"]) + ". Approve and Reject need a server."))
    elif status["connected"]:
        chips.append(chip("ok", server_chip_label(names.get(url, ""), url), "Home. " + connected_text(url, status["who"])))
    elif view.refused(status, url):
        chips.append(
            chip("bad", server_chip_label(names.get(url, ""), url, "refused"), offline_text(url, status["error"], True))
        )
    else:
        chips.append(
            chip("warn", server_chip_label(names.get(url, ""), url, "offline"), offline_text(url, status["error"]))
        )
    # Each other server a bundle on this page goes to: render_page asked it already, through server_view.
    homes = status.get("homes") or set()
    for other, who in (status.get("whos") or {}).items():
        if other == url or other not in homes:
            continue
        if who is not None:
            chips.append(chip("ok", server_chip_label(names.get(other, ""), other), connected_text(other, who, also=True)))
        else:
            said = (status.get("errors") or {}).get(other) or "no answer"
            no = view.refused(status, other)
            chips.append(
                chip(
                    "bad" if no else "warn",
                    server_chip_label(names.get(other, ""), other, "refused" if no else "offline"),
                    offline_text(other, said, no),
                )
            )
    waiting = status["outbox"]
    if waiting["queued"]:
        chips.append(
            chip(
                "warn",
                f"{waiting['queued']} queued",
                f"Queued: {waiting['queued']} waiting in the outbox, the oldest for {waiting['oldest'] or 'a while'}. "
                "agent-memory sync sends them.",
            )
        )
    return "".join(chips)


def notice(kind, text):
    return f'<p class="notice {kind}">{text}</p>'


def sentence(text):
    return text[:1].upper() + text[1:]


def ended(text):
    """text with one full stop, or the ? or ! it ends with."""
    text = text.rstrip(".")
    return text if text.endswith(("?", "!")) else text + "."


def offline_text(url, error, refused=False):
    """"Offline: the server at <url> did not answer: …", or "Refused by <url>: …" for a 4xx.
    server_client's message names the URL already: say it once."""
    if refused:
        return f"Refused by {url}: {ended(error)}"
    if url and url in error:
        return f"Offline: {ended(error)}"
    return f"Offline: {url} didn't answer ({error.rstrip('.')})."


def offline_line(url, error, refused=False):
    """offline_text as HTML, with the URL as code, and its path with it when the message names one."""
    text = html.escape(offline_text(url, error, refused))
    shown = html.escape(url)
    if not shown:
        return text
    return re.sub(re.escape(shown) + r"(?:/[^\s()<>,;]*[^\s()<>,;.:])?", lambda found: f"<code>{found.group(0)}</code>", text, count=1)


# After the line saying what's wrong: what that means for Approve and Reject.
QUEUES = " Approve and Reject wait in the outbox until <code>agent-memory sync</code> sends them."
REFUSES = " Approve and Reject get the same answer until that's fixed, and nothing is queued."


def render_notices(status):
    """What needs a person: no server, a server that didn't answer, and what failed for good. Chips hold the rest."""
    if status is None:
        return ""
    parts = []
    if not status["configured"]:
        parts.append(notice("bad", html.escape(sentence(status["error"])) + ". Approve and Reject need a server."))
    elif not status["connected"]:
        url = status.get("url") or ""
        no = view.refused(status, url)
        parts.append(notice("bad" if no else "warn", offline_line(url, status["error"], no) + (REFUSES if no else QUEUES)))
    homes = status.get("homes") or set()
    for other, who in (status.get("whos") or {}).items():
        if other == status.get("url") or other not in homes or who is not None:
            continue
        said = (status.get("errors") or {}).get(other) or "no answer"
        no = view.refused(status, other)
        then = REFUSES if no else " Approve and Reject for its repos wait in the outbox."
        parts.append(notice("bad" if no else "warn", offline_line(other, said, no) + then))
    if status["failed"]:
        parts.append(render_failed(status["failed"]))
    return "\n".join(parts)


def done_text(done, sent_to, count=""):
    """(kind, text) of what the last Approve or Reject did, or None."""
    if done not in DONE:
        return None
    kind, text = DONE[done]
    if done in ("bulk-rejected", "bulk-rejected-queued"):
        try:
            n = int(str(count)) if str(count).isascii() else 0
        except (TypeError, ValueError):
            n = 0
        n = n if n > 0 else 0
        noun = f"{n} bundle" if n == 1 else (f"{n} bundles" if n else "bundles")
        if done == "bulk-rejected":
            return kind, f"Rejected {noun}."
        return kind, f"Rejected {noun}: git rejections queued. agent-memory sync sends them."
    if sent_to and done == "sent":
        text = f"Approved and sent to {sent_to}."
    elif sent_to and done == "queued":
        text = f"Approved and queued for {sent_to}: it didn't answer. agent-memory sync sends it."
    return kind, text


def render_done(done, sent_to, count=""):
    """The done message: one line in the bar, so it stays in view."""
    found = done_text(done, sent_to, count)
    if not found:
        return ""
    kind, text = found
    return f'<p class="done {kind}" role="status">{bundle.icon("check", 16)}{html.escape(text)}</p>'


def page_title(done, sent_to, count=""):
    """"Approved and queued for team – Review – agent-memory". A page load doesn't announce the done line's
    role="status", and the page opens at the next bundle, past the bar: a screen reader reads the title."""
    found = done_text(done, sent_to, count)
    lead = re.split(r"[:.]", found[1], maxsplit=1)[0] + " – " if found else ""
    return html.escape(lead + "Review – agent-memory")


QUEUE_TITLE = "Sessions whose work is on the default branch, plus anything you pinned"


ALL_TITLE = "Every inbox bundle, including sessions whose work isn't on the default branch yet"


def render_bar(status, include_all, counts, done, sent_to, count=""):
    """The product name, the Queue and All inbox tabs, the status chips, and the done message."""

    def tab(href, name, title, current, count):
        here = ' aria-current="page"' if current else ""
        shown = f' <span class="n">{count}</span>' if count is not None else ""
        return f'<a href="{href}"{here} title="{html.escape(title)}">{name}{shown}</a>'

    tabs = tab("/", "Queue", QUEUE_TITLE, not include_all, counts.get("queue")) + tab(
        "/?all=1", "All inbox", ALL_TITLE, include_all, counts.get("all")
    )
    done_line = render_done(done, sent_to, count)
    return (
        '<header class="bar">\n<div class="container">\n'
        '<h1 class="brand"><span class="mono">agent-memory</span> Review</h1>\n'
        f'<nav class="tabs" aria-label="Which bundles">{tabs}</nav>\n'
        f'<div class="status">{render_chips(status)}</div>\n'
        "</div>\n"
        + (f'<div class="container">{done_line}</div>\n' if done_line else "")
        + "</header>"
    )


def commands(rows):
    """Commands, each in its own block, with what it does beside it."""
    return '<dl class="cmds">' + "".join(
        f"<dt><code>{html.escape(command)}</code></dt><dd>{what}</dd>" for command, what in rows
    ) + "</dl>"


def render_failed(failed):
    """Items the server refused for good: each with its error, the stored text for a 409, and its own commands."""
    rows = []
    for path, item in failed:
        name = html.escape(path.name)
        if item is None:
            rows.append(
                f'<li><p class="what"><code>{name}</code> is not readable.</p>'
                + commands([(f"agent-memory sync --resolve {shlex.quote(path.stem)} drop", "Deletes it.")])
                + "</li>"
            )
            continue
        body = item.get("body") if isinstance(item.get("body"), dict) else {}
        what = {"memory": "Memory", "rejection": "Rejection"}.get(item.get("op"), "Item")
        error = f"{item.get('status') or ''} {item.get('error') or ''}".strip() or "No error was kept."
        queued = item.get("created_at") or ""
        detail = ""
        if item.get("op") == "memory":
            detail = f"<pre>{html.escape(str(body.get('text') or '')[:2000])}</pre>"
        elif body.get("shas"):
            detail = f"<p class=\"meta\">{html.escape(body.get('repo') or '')}: {html.escape(', '.join(body['shas']))}</p>"
        if outbox.is_conflict(item):
            stored_id = html.escape(item["stored_id"])
            detail += (
                f'<p class="meta">The server already keeps <code>{stored_id}</code> with this text:</p>'
                f"<pre>{html.escape(str(item.get('stored') or ''))}</pre>"
            )
            todo = commands(
                [
                    (f"agent-memory sync --resolve {shlex.quote(path.stem)} supersede",
                     f"Sends the queued text as a new memory that supersedes <code>{stored_id}</code>."),
                    (f"agent-memory sync --resolve {shlex.quote(path.stem)} drop", f"Keeps <code>{stored_id}</code> as it is."),
                ]
            )
        else:
            todo = commands(
                [
                    ("agent-memory sync --retry-failed", "Sends it again, with the others that failed, once you fix the cause."),
                    (f"agent-memory sync --resolve {shlex.quote(path.stem)} drop", "Drops it."),
                ]
            )
        rows.append(
            f'<li><p class="what">{what} for <code>{html.escape(body.get("repo") or "")}</code>'
            + (f", queued {html.escape(bundle.readable_time(queued))}" if queued else "")
            + f'</p><p class="error">{html.escape(error)}</p>{detail}{todo}'
            f'<p class="meta">File: <code>{name}</code></p></li>'
        )
    count = len(failed)
    return (
        '<section class="failed" aria-labelledby="failed-h">'
        f'<h2 id="failed-h">Failed <span class="n">{count}</span></h2>'
        f"<p>The server refused {'this' if count == 1 else 'these'}. "
        f"{'It waits' if count == 1 else 'They wait'} in <code>outbox/failed/</code> until you choose.</p>"
        f'<ol class="items">{"".join(rows)}</ol></section>'
    )


def render_empty(include_all, counts):
    """No bundles: what fills the inbox, with the commands. On Queue, a link to what All inbox holds."""
    hidden = (counts.get("all") or 0) - (counts.get("queue") or 0)
    if not include_all and hidden > 0:
        many = "sessions" if hidden != 1 else "session"
        return (
            '<section class="empty" aria-labelledby="empty-h">'
            '<h2 id="empty-h">Nothing in the queue</h2>'
            "<p>The queue holds sessions whose work is on the default branch, and anything you pinned. "
            f'<a href="/?all=1">All inbox</a> has {hidden} {many} whose work isn\'t there yet.</p>'
            + commands([("agent-memory keep <session-id>", "Pins one into the queue.")])
            + "</section>"
        )
    return (
        '<section class="empty" aria-labelledby="empty-h">'
        '<h2 id="empty-h">The inbox is empty</h2>'
        "<p>An editor hook files each session when it ends, and the git hooks file each commit on the "
        "default branch. Sessions from before the install aren't filed.</p>"
        + commands(
            [
                ("agent-memory install --git-repo <repo>", "Adds the editor hooks, and git hooks for that repo."),
                ("agent-memory land <repo> --since 72", "Files the default branch's commits of the last 72 hours."),
                ("agent-memory note --session-id <id> --kind learning --domain code --text \"…\"",
                 "Files a note of your own."),
            ]
        )
        + "</section>"
    )


# Over this many bundles, an index sits above them.
INDEX_OVER = 5


def first_line(text, limit=140):
    line = next((part.strip() for part in str(text).splitlines() if part.strip()), "")
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _bundle_token(item):
    return f"{item.get('tool') or ''}:{item['session_id']}"


def render_quick_clear(items, include_all, now=None):
    """Compact bulk-reject forms for stale (>7d) and hidden bundles. Posts exact ids so POST never runs offered()."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    cutoff = timedelta(days=STALE_DAYS)
    stale = [
        item
        for item in items
        if (when := inbox.bundle_time(item)) is not None and (moment - when) >= cutoff
    ]
    hidden = [item for item in items if item.get("hidden")] if include_all else []
    if not stale and not hidden:
        return ""
    action = "/reject-bulk?all=1" if include_all else "/reject-bulk"

    def quick_form(form_id, targets, label, confirm_msg):
        inputs = "".join(
            f'<input type="hidden" name="bundle" value="{html.escape(_bundle_token(item))}">'
            for item in targets
        )
        return (
            f'<form id="{form_id}" method="post" action="{action}" data-confirm="{html.escape(confirm_msg)}">'
            f"{inputs}"
            f'<button type="submit" class="outline reject">{html.escape(label)}</button>'
            "</form>"
        )

    forms = []
    if len(stale) >= 2:
        forms.append(
            quick_form(
                "quick-clear-stale",
                stale,
                f"Reject older than {STALE_DAYS}d ({len(stale)})",
                f"Reject {len(stale)} bundles older than {STALE_DAYS} days?",
            )
        )
    if len(hidden) >= 2:
        forms.append(
            quick_form(
                "quick-clear-hidden",
                hidden,
                f"Reject {len(hidden)} hidden",
                f"Reject {len(hidden)} hidden bundles?",
            )
        )
    if not forms:
        return ""
    return f'<section class="quick-clear" aria-label="Quick reject">{"".join(forms)}</section>'


def render_index(rows, include_all=False):
    """One row per bundle: checkbox for bulk-reject, kind, repo, note's first line and when."""
    action = "/reject-bulk?all=1" if include_all else "/reject-bulk"
    links = "".join(
        f'<li><input type="checkbox" name="bundle" value="{html.escape(_bundle_token(row))}" '
        f'aria-label="Select {html.escape(row["repo"])}: {html.escape(first_line(row["text"], 80) or row["session_id"])}">'
        f'<a href="#{row["anchor"]}">'
        f'<span class="kind k-{row["kind"]}"><span class="dot" aria-hidden="true"></span>{bundle.KIND_NAMES[row["kind"]]}</span>'
        f'<span class="repo">{html.escape(row["repo"])}</span>'
        f'<span class="line">{html.escape(first_line(row["text"]))}</span>'
        + (f'<time datetime="{html.escape(row["when"])}">{html.escape(bundle.readable_time(row["when"]))}</time>' if row["when"] else "<span></span>")
        + "</a></li>"
        for row in rows
    )
    return (
        '<nav class="index" aria-labelledby="index-h">'
        f'<h2 id="index-h">{len(rows)} bundles</h2>'
        '<p class="keys" data-keys hidden><kbd>j</kbd> and <kbd>k</kbd> move to the next and the previous one.</p>'
        f'<form id="bulk-reject" method="post" action="{action}" data-bulk-form data-confirm="Reject the selected bundles?">'
        '<div class="index-actions">'
        '<span class="select-helpers" data-select-helpers hidden>'
        '<button type="button" class="link-btn" data-select-all>Select all</button>'
        '<button type="button" class="link-btn" data-select-none>Clear</button>'
        '<span class="selected-count" data-selected-count>0 selected</span>'
        "</span>"
        '<button type="submit" class="outline reject" data-bulk-submit>Reject selected</button>'
        "</div>"
        f"<ol>{links}</ol></form></nav>"
    )


def render_page(items, include_all, status=None, done="", sent_to="", counts=None, count="", now=None):
    counts = dict(counts or {})
    if not include_all:
        counts.setdefault("queue", len(items))
    else:
        counts.setdefault("all", len(items))
    if not items:
        body = render_empty(include_all, counts)
    else:
        # Each form names the bundle after it, so the page opens there after an Approve or Reject
        # without another offered(), which would run git for every unpinned bundle.
        anchors = [bundle.bundle_anchor(item) for item in items] + [""]
        rows = []
        body = "\n".join(
            bundle.render_bundle(item, status, include_all, anchors[number + 1], rows) for number, item in enumerate(items)
        )
        prefix = []
        quick = render_quick_clear(items, include_all, now=now)
        if quick:
            prefix.append(quick)
        if len(items) > INDEX_OVER:
            prefix.append(render_index(rows, include_all))
        if prefix:
            body = "\n".join(prefix) + "\n" + body
    # After the bundles: rendering them asks each server they go to, and the chips show those.
    parts = {
        "TITLE": page_title(done, sent_to, count),
        "STYLES": stylesheet_links(),
        "SCRIPT": script_tag(),
        "BAR": render_bar(status, include_all, counts, done, sent_to, count),
        "NOTICES": render_notices(status),
        "ITEMS": body,
        "ICONS": bundle.ICONS,
    }
    # One pass over the template: text that a part brings in is never read as a placeholder.
    return re.sub(r"__(TITLE|STYLES|SCRIPT|ICONS|BAR|NOTICES|ITEMS)__", lambda match: parts[match.group(1)], PAGE)


def asset_url(name):
    """/assets/<name>?v=<content hash>: the browser keeps a file until it changes."""
    return f"/assets/{quote(name)}?v={agent_memory_assets.asset_version(name)}"


def stylesheet_links():
    return "\n".join(
        f'<link rel="stylesheet" href="{html.escape(asset_url(name))}">'
        for name in (agent_memory_assets.PICO, "review.css")
    )


def script_tag():
    return f'<script src="{html.escape(asset_url("review.js"))}"></script>'

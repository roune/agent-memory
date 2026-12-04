"""Pure HTML rendering for the local review page: the bar, the notices, and the page around each bundle.

Layer 4 of the agent_memory package: depends on Layers 0-3, review_ui.view, and review_ui.bundle,
which renders each bundle's card. Zero HTTP server or socket dependencies.
"""

import html
import re
from urllib.parse import quote

import agent_memory_assets
import outbox

from agent_memory import delivery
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

DONE = {
    "sent": ("ok", "Approved and sent to the server."),
    "queued": ("warn", "Approved and queued: the server didn't answer. agent-memory sync sends it."),
    "rejected": ("ok", "Rejected."),
    "rejected-queued": ("warn", "Rejected and queued: the server didn't answer. agent-memory sync sends it."),
}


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
        chips.append(chip("bad", "No server", status["error"] + ". Approve and Reject need a server."))
    elif status["connected"]:
        chips.append(chip("ok", server_chip_label(names.get(url, ""), url), "Home. " + connected_text(url, status["who"])))
    else:
        chips.append(
            chip("warn", server_chip_label(names.get(url, ""), url, "offline"), f"Offline: {url} didn't answer ({status['error']}).")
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
            chips.append(
                chip("warn", server_chip_label(names.get(other, ""), other, "offline"), f"Offline: {other} didn't answer ({said}).")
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


def render_notices(status):
    """What needs a person: no server, a server that didn't answer, and what failed for good. Chips hold the rest."""
    if status is None:
        return ""
    parts = []
    url = html.escape(status.get("url") or "")
    if not status["configured"]:
        parts.append(notice("bad", html.escape(status["error"]) + ". Approve and Reject need a server."))
    elif not status["connected"]:
        parts.append(
            notice(
                "warn",
                f"Offline: <code>{url}</code> didn't answer ({html.escape(status['error'])}). "
                "Approve and Reject wait in the outbox until <code>agent-memory sync</code> sends them.",
            )
        )
    homes = status.get("homes") or set()
    for other, who in (status.get("whos") or {}).items():
        if other == status.get("url") or other not in homes or who is not None:
            continue
        said = html.escape((status.get("errors") or {}).get(other) or "no answer")
        parts.append(
            notice(
                "warn",
                f"Offline: <code>{html.escape(other)}</code> didn't answer ({said}). "
                "Approve and Reject for its repos wait in the outbox.",
            )
        )
    if status["failed"]:
        parts.append(render_failed(status["failed"]))
    return "\n".join(parts)


def done_text(done, sent_to):
    """(kind, text) of what the last Approve or Reject did, or None."""
    if done not in DONE:
        return None
    kind, text = DONE[done]
    if sent_to and done == "sent":
        text = f"Approved and sent to {sent_to}."
    elif sent_to and done == "queued":
        text = f"Approved and queued for {sent_to}: it didn't answer. agent-memory sync sends it."
    return kind, text


def render_done(done, sent_to):
    """The done message: one line in the bar, so it stays in view."""
    found = done_text(done, sent_to)
    if not found:
        return ""
    kind, text = found
    return f'<p class="done {kind}" role="status">{bundle.icon("check", 16)}{html.escape(text)}</p>'


def page_title(done, sent_to):
    """"Approved and queued for team – Review – agent-memory". A page load doesn't announce the done line's
    role="status", and the page opens at the next bundle, past the bar: a screen reader reads the title."""
    found = done_text(done, sent_to)
    lead = re.split(r"[:.]", found[1], maxsplit=1)[0] + " – " if found else ""
    return html.escape(lead + "Review – agent-memory")


QUEUE_TITLE = "Sessions whose work is on the default branch, plus anything you pinned"


ALL_TITLE = "Every inbox bundle, including sessions whose work isn't on the default branch yet"


def render_bar(status, include_all, counts, done, sent_to):
    """The product name, the Queue and All inbox tabs, the status chips, and the done message."""

    def tab(href, name, title, current, count):
        here = ' aria-current="page"' if current else ""
        shown = f' <span class="n">{count}</span>' if count is not None else ""
        return f'<a href="{href}"{here} title="{html.escape(title)}">{name}{shown}</a>'

    tabs = tab("/", "Queue", QUEUE_TITLE, not include_all, counts.get("queue")) + tab(
        "/?all=1", "All inbox", ALL_TITLE, include_all, counts.get("all")
    )
    done_line = render_done(done, sent_to)
    return (
        '<header class="bar">\n<div class="container">\n'
        '<h1 class="brand"><span class="mono">agent-memory</span> Review</h1>\n'
        f'<nav class="tabs" aria-label="Which bundles">{tabs}</nav>\n'
        f'<div class="status">{render_chips(status)}</div>\n'
        "</div>\n"
        + (f'<div class="container">{done_line}</div>\n' if done_line else "")
        + "</header>"
    )


def render_failed(failed):
    """Items the server refused for good, each with its error, and the stored text for a 409."""
    rows = []
    for path, item in failed:
        if item is None:
            rows.append(f"<li><code>{html.escape(path.name)}</code>: not readable.</li>")
            continue
        body = item.get("body") if isinstance(item.get("body"), dict) else {}
        what = {"memory": "Memory", "rejection": "Rejection"}.get(item.get("op"), "Item")
        error = f"{item.get('status') or ''} {item.get('error') or ''}".strip()
        detail = ""
        if item.get("op") == "memory":
            detail = f"<pre>{html.escape(str(body.get('text') or '')[:2000])}</pre>"
        elif body.get("shas"):
            detail = f"<p class=\"meta\">{html.escape(body.get('repo') or '')}: {html.escape(', '.join(body['shas']))}</p>"
        if outbox.is_conflict(item):
            stored_id = html.escape(item["stored_id"])
            detail += (
                f'<p class="meta">The server already keeps {stored_id} with this text:</p>'
                f"<pre>{html.escape(str(item.get('stored') or ''))}</pre>"
                '<p class="meta">Choose one: <code>agent-memory sync --resolve '
                f"{html.escape(path.stem)} supersede</code> sends the queued text as a new memory "
                f"that supersedes {stored_id}, and <code>agent-memory sync --resolve "
                f"{html.escape(path.stem)} drop</code> keeps {stored_id} as it is.</p>"
            )
        rows.append(
            f"<li>{what} for <code>{html.escape(body.get('repo') or '')}</code>, queued "
            f"{html.escape(item.get('created_at') or '')}: {html.escape(error)}"
            f"{detail}<p class=\"meta\">File: <code>{html.escape(path.name)}</code></p></li>"
        )
    return (
        '<div class="banner bad"><strong>Failed</strong>: the server refused these. For a 409, choose '
        "with <code>agent-memory sync --resolve &lt;item&gt; supersede|drop</code>. For another error, "
        "fix the cause, then run <code>agent-memory sync --retry-failed</code>, or drop it with "
        "<code>agent-memory sync --resolve &lt;item&gt; drop</code>."
        f'<ul>{"".join(rows)}</ul></div>'
    )


def render_page(items, include_all, status=None, done="", sent_to="", counts=None):
    counts = dict(counts or {})
    if not include_all:
        counts.setdefault("queue", len(items))
    else:
        counts.setdefault("all", len(items))
    if not items:
        body = "<p>Nothing to review.</p>"
    else:
        # Each form names the bundle after it, so the page opens there after an Approve or Reject
        # without another offered(), which would run git for every unpinned bundle.
        anchors = [bundle.bundle_anchor(item) for item in items] + [""]
        body = "\n".join(
            bundle.render_bundle(item, status, include_all, anchors[index + 1]) for index, item in enumerate(items)
        )
    # After the bundles: rendering them asks each server they go to, and the chips show those.
    parts = {
        "TITLE": page_title(done, sent_to),
        "STYLES": stylesheet_links(),
        "SCRIPT": script_tag(),
        "BAR": render_bar(status, include_all, counts, done, sent_to),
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

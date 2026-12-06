"""One bundle's card on the review page: its header, source, note, Kind and Domain, Filed under, and footer.

Layer 4 of the agent_memory package: pure HTML rendering, like review_ui.render, which lays out the page
around these cards. Depends on Layers 0-3 and review_ui.view.
"""

import hashlib
import html
import os
import re
import shlex
from datetime import datetime, timedelta
from pathlib import Path

import memory_rules
import server_client

from agent_memory import approval, git_history, inbox, repo, runtime
from agent_memory.review_ui import view


# About 512 bge-small tokens of English prose.
LONG_TEXT_CHARS = 1800


def pointer_block(commits, draft, land_meta):
    """The commits a land or hook bundle stores, and how to read them in git.

    Approve stores all of them, so they are listed, not offered as a choice. The
    pull request is a badge in the bundle's header; its command is here.
    """
    shas = [commit["sha"] for commit in commits]
    tip = (draft.get("commit") or "").strip()
    if tip not in shas:
        tip = shas[-1]
    items = "".join(
        f'<li><code>{html.escape(commit["sha"][:10])}</code> {html.escape(commit.get("subject") or "")}</li>'
        for commit in commits
    )
    pull_request = land_meta.get("pull_request")
    commands = ["git show --stat " + " ".join(sha[:12] for sha in shas)]
    if isinstance(pull_request, int):
        remote = (land_meta.get("remote_repo") or "").strip()
        commands.append(f"gh pr view {pull_request}" + (f" -R {remote}" if remote else ""))
    read = " ".join(f"<code>{html.escape(command)}</code>" for command in commands)
    return (
        f'<span class="label">Commits <span class="n">{len(commits)}</span></span><ul class="commits">{items}</ul>'
        f'<input type="hidden" name="commit" value="{html.escape(tip)}">'
        f'<p class="how">The memory stores these commits, not their diff. Read them in git: {read}</p>'
    )


def select_options(choices, selected):
    return "".join(
        f'<option{" selected" if choice == selected else ""}>{html.escape(choice)}</option>'
        for choice in choices
    )


def home_field(status, remote):
    """A hidden field naming the server whose identity the page shows: Approve checks it against the route of the
    remote id it gets, so an edited Remote repo id can't send the note to a server the page didn't show."""
    try:
        routing = server_client.read_routing() if (status or {}).get("config") else None
        route = server_client.route_for(remote, routing) if routing else None
    except server_client.ConfigError:
        return ""
    return f'<input type="hidden" name="server" value="{html.escape(route.home)}" data-home>' if route else ""


def send_to_select(form_id, choices):
    """The Send to choice, in the footer and joined to the Approve form. Without JS it stays off, so home is sent."""
    options = "".join(
        f'<option value="{html.escape(name)}"{" selected" if index == 0 else ""}>{html.escape(name)}'
        f'{", home" if index == 0 else ""} ({html.escape(url)})</option>'
        for index, (name, url, _token) in enumerate(choices)
    )
    return (
        f'<label class="dest">Send to <select form="{form_id}" name="server" data-send-to disabled '
        'title="A memory that stores a commit (a change) goes home, where commit dedupe looks.">'
        f"{options}</select></label>"
    )


def identity_blocks(status, iden, remote, choices):
    """One identity block per server Send to offers. Only the chosen one is sent; without JS, home's."""
    blocks = []
    for index, (name, url, token) in enumerate(choices):
        off = "" if index == 0 else " disabled hidden"
        blocks.append(
            f'<fieldset data-identity="{html.escape(name)}"{off}><legend>As on {html.escape(name)}</legend>\n'
            f"{identity_fields(status, iden, remote, url=url, token=token)}\n</fieldset>"
        )
    return (
        home_field(status, remote)
        + "\n"
        + "\n".join(blocks)
        + '\n<p class="meta">A memory that stores a commit (a change) goes to the home server, where commit dedupe looks.</p>'
    )


def identity_fields(status, iden, remote="", url=None, token=None):
    """Organization, team and person. With a token the server pins person, and org and team to its lists."""
    pinned, who = view.server_who(status, url, token) if url else view.server_view(status, remote)
    if pinned:
        who = who or {}
        if who.get("auth") == "on":
            orgs = [value for value in who.get("allowed_orgs") or [who.get("org")] if value]
            teams = [value for value in who.get("allowed_teams") or [who.get("team")] if value]
            person = html.escape(who.get("person") or "")
            return (
                '<div class="pair">\n'
                f'<label>Organization <select name="org">{select_options(orgs, who.get("org"))}</select></label>\n'
                f'<label>Team <select name="team">{select_options(teams, who.get("team"))}</select></label>\n'
                "</div>\n"
                f'<label>Person (id prefix) <input name="person" type="text" value="{person}" readonly></label>\n'
                '<p class="meta">Your token sets person, and the organizations and teams you may write as.</p>'
            )
        return (
            '<div class="pair">\n'
            '<label>Organization <input name="org" type="text" value="" placeholder="your token\'s"></label>\n'
            '<label>Team <input name="team" type="text" value="" placeholder="your token\'s"></label>\n'
            "</div>\n"
            '<label>Person (id prefix) <input name="person" type="text" value="" '
            'placeholder="set by your token" readonly></label>\n'
            '<p class="meta">Your token sets person. Blank organization and team mean your token\'s.</p>'
        )
    org_d = html.escape(iden.get("org") or "")
    team_d = html.escape(iden.get("team") or "")
    person_d = html.escape(iden.get("person") or "")
    return (
        '<div class="pair">\n'
        f'<label>Organization <input name="org" type="text" value="{org_d}" data-fallback="{org_d}" autocomplete="organization"></label>\n'
        f'<label>Team <input name="team" type="text" value="{team_d}" data-fallback="{team_d}" autocomplete="organization-title"></label>\n'
        "</div>\n"
        f'<label>Person (id prefix) <input name="person" type="text" value="{person_d}" data-fallback="{person_d}"></label>'
    )


# The note's label follows Kind: each Kind radio carries its label, and the page script swaps it in.
NOTE_LABELS = {
    "change": "What this change was for",
    "learning": "What was learned",
    "decision": "What was decided, and why",
}


KIND_NAMES = {"change": "Change", "learning": "Learning", "decision": "Decision"}


DOMAIN_NAMES = {"code": "Code", "architecture": "Architecture", "operations": "Operations"}


NO_CHANGE = "No commit yet, so this can't be a change."


TOOL_NAMES = {
    "claude-code": "Claude Code",
    "cursor": "Cursor",
    "codex": "Codex",
    "pi": "Pi",
    "git": "git",
    approval.NOTE_TOOL: "Note",
}


TOOL_ICONS = {"git": "commit", approval.NOTE_TOOL: "note"}


# Five symbols, drawn with currentColor. No icon font.
ICONS = """<svg class="icons" width="0" height="0" aria-hidden="true">
<symbol id="i-commit" viewBox="0 0 24 24"><g fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="3.5"/><path d="M2.5 12h6M15.5 12h6"/></g></symbol>
<symbol id="i-pr" viewBox="0 0 24 24"><g fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><circle cx="18" cy="18" r="2.5"/><path d="M6 8.5v7M18 15.5V10a3 3 0 0 0-3-3h-4"/><path d="M13 4.5 10.5 7 13 9.5"/></g></symbol>
<symbol id="i-agent" viewBox="0 0 24 24"><g fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4.5" width="18" height="15" rx="2.5"/><path d="m7.5 10 2.5 2.5-2.5 2.5M12.5 15h4"/></g></symbol>
<symbol id="i-note" viewBox="0 0 24 24"><g fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3.5h8.5L19 8v12.5H6z"/><path d="M14 3.5V8h5M9.5 12.5h6M9.5 16h4"/></g></symbol>
<symbol id="i-check" viewBox="0 0 24 24"><g fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="m8.5 12.5 2.5 2.5 4.5-5"/></g></symbol>
</svg>"""


def icon(name, size=12):
    return f'<svg width="{size}" height="{size}" aria-hidden="true"><use href="#i-{name}"/></svg>'


def readable_time(value, now=None):
    """"Today, 09:15", "Yesterday, 17:42", "3 Dec, 17:42" or "3 Dec 2025, 17:42", in this machine's time zone,
    which is the browser's: the page is served on 127.0.0.1. The stored value when it isn't a time."""
    try:
        when = datetime.fromisoformat(str(value)).astimezone()
    except (ValueError, OverflowError):
        # OverflowError: a time at the edge of the calendar, such as 0001-01-01T00:00:00+05:00.
        return str(value or "")
    today = (now or datetime.now().astimezone()).date()
    day = when.date()
    if day == today:
        prefix = "Today"
    elif day == today - timedelta(days=1):
        prefix = "Yesterday"
    elif day.year == today.year:
        prefix = f"{day.day} {when:%b}"
    else:
        prefix = f"{day.day} {when:%b %Y}"
    return f"{prefix}, {when:%H:%M}"


def time_tag(value):
    if not value:
        return ""
    escaped = html.escape(str(value))
    return f'<time datetime="{escaped}" data-tooltip="{escaped}" data-placement="left">{html.escape(readable_time(value))}</time>'


def bundle_anchor(item):
    """The bundle's id in the page: stable across loads, so R3's next= can name the bundle after an Approve."""
    raw = f"{item.get('tool') or ''}-{item['session_id']}"
    if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", raw):
        return "b-" + raw
    return "b-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def repo_heading(remote, repo):
    """owner/name from github.com/owner/name; the folder's name when there is no remote id."""
    remote = (remote or "").strip()
    if "/" in remote:
        return remote.split("/", 1)[1]
    if remote:
        return remote
    return Path(str(repo)).name if repo else "No repo"


def short_path(path):
    home = os.path.expanduser("~")
    path = str(path or "")
    return "~" + path[len(home) :] if home and (path == home or path.startswith(home + os.sep)) else path


def render_header(item, anchor, remote):
    """owner/name, the local path, the source and PR badges, why All inbox shows it, and when."""
    tool = item.get("tool") or ""
    sid = item["session_id"]
    land_meta = item.get("land") or {}
    parts = [f'<h2 id="{anchor}-h">{html.escape(repo_heading(remote, item.get("repo")))}</h2>']
    if item.get("repo"):
        parts.append(f'<code class="path">{html.escape(short_path(item["repo"]))}</code>')
    name = TOOL_NAMES.get(tool, tool)
    parts.append(f'<span class="badge">{icon(TOOL_ICONS.get(tool, "agent"))}{html.escape(name)}</span>')
    # A UUID shows its first 8 characters; the whole id is in the tooltip.
    shown_id = sid[:8] if re.fullmatch(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", sid) else sid
    parts.append(
        f'<span class="badge mono" data-tooltip="{html.escape(f"{tool} {sid}")}" data-placement="bottom">{html.escape(shown_id)}</span>'
    )
    pull_request = land_meta.get("pull_request")
    if isinstance(pull_request, int):
        if remote.startswith("github.com/") and remote.count("/") == 2:
            href = html.escape(f"https://{remote}/pull/{pull_request}")
            parts.append(f'<a class="badge" href="{href}">{icon("pr")}#{pull_request}</a>')
        else:
            parts.append(f'<span class="badge">{icon("pr")}#{pull_request}</span>')
    hidden = item.get("hidden")
    if hidden:
        parts.append(f'<span class="badge warn" data-tooltip="{html.escape(hidden["why"])}" data-placement="bottom">{html.escape(hidden["label"])}</span>')
    parts.append(time_tag(item.get("ended_at")))
    return f'<header>{"".join(parts)}</header>'


def render_source(item, commits, draft, land_meta):
    """What the note is about: the commits, the session's last message, or neither."""
    blocks = []
    if commits and item.get("tool") == "git":
        blocks.append(pointer_block(commits, draft, land_meta))
    elif commits:
        default_sha = (draft.get("commit") or "").strip()
        if not any(commit["sha"] == default_sha for commit in commits):
            default_sha = commits[0]["sha"]
        rows = []
        for commit in commits:
            checked = " checked" if commit["sha"] == default_sha else ""
            cleaned = git_history.clean_message(commit.get("body") or commit.get("subject") or "")
            rows.append(
                f'<li><label><input type="radio" name="commit" data-commit-text="{html.escape(cleaned)}"'
                f' value="{html.escape(commit["sha"])}"{checked}>'
                f'<code>{html.escape(commit["sha"][:10])}</code> {html.escape(commit.get("subject") or "")}</label></li>'
            )
        blocks.append(
            f'<fieldset class="pick"><legend class="label">Commit <span class="n">{len(commits)}</span></legend>'
            f'<ul class="commits">{"".join(rows)}</ul></fieldset>'
            '<p class="how">A change stores the context of the commit you pick. The diff stays in git.</p>'
        )
    else:
        blocks.append('<p class="how">No commit yet. The working tree diff stays in git.</p>')
    hidden = item.get("hidden")
    if hidden:
        blocks.append(f'<p class="how">{html.escape(hidden["keep_hint"])} <code>{html.escape(hidden["keep"])}</code></p>')
    message = item.get("last_assistant_message") or ""
    if message:
        blocks.append(
            f'<div><span class="label">Last agent message</span><blockquote class="said">{html.escape(message[:4000])}</blockquote></div>'
        )
    return "\n".join(f"<div>{block}</div>" if not block.startswith("<div>") else block for block in blocks)


def render_note(anchor, kind, draft, files_as, *, show_commit_helper=False, show_message_helper=False):
    """The note Approve keeps: its label follows Kind, and "Files as" shows the id Approve writes."""
    text = draft.get("text") or ""
    # Rendered for every form, and hidden while the text is short. The
    # page script follows the textarea; without JS it shows the load state.
    hidden = "" if len(text) > LONG_TEXT_CHARS else " hidden"
    helper_buttons = []
    if show_commit_helper:
        helper_buttons.append('<button type="button" class="draft-helper" data-fill-commit>Use commit message</button>')
    if show_message_helper:
        helper_buttons.append('<button type="button" class="draft-helper" data-fill-message>Copy last agent message</button>')
    helpers = (
        f'<div class="draft-helpers" data-draft-helpers hidden>{"".join(helper_buttons)}</div>\n'
        if helper_buttons
        else ""
    )
    return (
        '<div class="note">\n'
        f'<header><label for="{anchor}-text" data-note-label>{NOTE_LABELS.get(kind, "Keep this text")}</label>'
        f'<span class="files">Files as <code data-files-as>{html.escape(files_as)}</code></span></header>\n'
        f"{helpers}"
        f'<textarea id="{anchor}-text" name="text" data-long-chars="{LONG_TEXT_CHARS}">{html.escape(text)}</textarea>\n'
        "</div>\n"
        f'<p class="long" data-long-note aria-live="polite"{hidden}>This text is long. '
        "The embedding reads only about the first 512 tokens. "
        "Trim it, or keep what matters first.</p>"
    )


def render_filed_under(status, iden, remote, occurred, choices):
    """Org, team, person, repo and when: a summary, and the inputs inside. Opens by itself when one needs a look."""
    values, attention = view.identity_summary(status, iden, remote, choices)
    attention = attention or not remote

    def shown(value, blank="Not set"):
        return html.escape(value) if value else f'<span class="missing">{blank}</span>'

    rows = [
        ("Org", "org", shown(values["org"])),
        ("Team", "team", shown(values["team"])),
        ("Person", "person", shown(values["person"])),
        ("Repo", "remote_repo", shown(remote)),
        ("When", "occurred_at", shown(readable_time(occurred) if occurred else "")),
    ]
    # data-kv names the input each value comes from: the page script refreshes it from there.
    summary = "".join(f'<span>{key}</span><span data-kv="{name}">{value}</span>' for key, name, value in rows)
    who_fields = (
        identity_blocks(status, iden, remote, choices)
        if choices
        else home_field(status, remote) + "\n" + identity_fields(status, iden, remote)
    )
    return (
        f'<details class="filed"{" open" if attention else ""}>\n'
        f'<summary>Filed under<span class="kv">{summary}</span></summary>\n'
        '<div class="fields">\n'
        f"{who_fields}\n"
        f'<label>Remote repo id <input name="remote_repo" type="text" value="{html.escape(remote)}" placeholder="github.com/owner/repo"></label>\n'
        f'<label>Occurred at <input name="occurred_at" type="text" value="{html.escape(occurred)}" class="mono"></label>\n'
        "</div>\n</details>"
    )


def render_linked():
    """Record, subject and the links to other memories. No draft carries them, so it starts closed."""
    record = (
        '<label>Record <select name="record">'
        + "".join(f'<option value="{html.escape(r)}">{html.escape(r or "(none)")}</option>' for r in runtime.RECORDS)
        + "</select></label>"
    )
    return (
        '<details class="linked">\n<summary>Linked record</summary>\n<div class="fields pair">\n'
        f"{record}\n"
        '<label>Subject <input name="subject" type="text" value=""></label>\n'
        '<label>Alarm <input name="alarm" type="text" value=""></label>\n'
        '<label>Look at <input name="look_at" type="text" value=""></label>\n'
        '<label>Supersedes <input name="supersedes" type="text" value="" placeholder="document id"></label>\n'
        '<label>Superseded by <input name="superseded_by" type="text" value="" placeholder="document id"></label>\n'
        '<label>Updates <input name="updates" type="text" value="" placeholder="document id"></label>\n'
        "</div>\n</details>"
    )


def footer_dest(status, remote):
    """Where Approve sends the note: home, home that didn't answer, or why there is nowhere to send it."""
    if status is None:
        return '<span class="dest"></span>'
    if not status.get("configured"):
        return '<span class="dest bad">Approve and Reject need a server.</span>'
    home = view.bundle_home(status, remote)
    if not home:
        target = shlex.quote(remote) if remote else "'*'"
        return (
            '<span class="dest bad">No route sends this repo to a server: '
            f"<code>agent-memory route set {html.escape(target)} &lt;server&gt;</code></span>"
        )
    name, url = home
    where = f'{html.escape(name)} <span class="mono">{html.escape(view.host_of(url))}</span>'
    # render_filed_under asked home's whoami already. A 4xx refused this CLI, and Approve gets the same answer.
    if view.refused(status, url):
        return f'<span class="dest bad">{where} refused this CLI, so Approve won\'t go through</span>'
    # None otherwise means it didn't answer, or answered 5xx: Approve queues.
    if (status.get("whos") or {}).get(url, {}) is None:
        return f'<span class="dest warn">Queues for {where}, which didn\'t answer</span>'
    return f'<span class="dest">Sends to {where}</span>'


def render_footer(status, anchor, remote, choices):
    """Where the note goes, then Reject and Approve. It sticks to the window's bottom while its bundle is in view."""
    dest = send_to_select(f"approve-{anchor}", choices) if choices else footer_dest(status, remote)
    return (
        f"<footer>{dest}"
        f'<button type="submit" form="reject-{anchor}" class="outline reject">Reject</button>'
        f'<button type="submit" form="approve-{anchor}">Approve</button></footer>'
    )


def segmented(anchor, name, legend, names, checked, off=(), why=""):
    """Kind or Domain: a fieldset of radios on a track. A choice in off is disabled, and why says so under it."""
    why_id = f"{anchor}-{name}-why"
    rows = []
    for value, shown in names.items():
        radio_id = f"{anchor}-{name}-{value}"
        state = (" checked" if value == checked else "") + (" disabled" if value in off else "")
        if name == "kind":
            extra = f' data-note="{html.escape(NOTE_LABELS[value])}"'
            label = f'<label class="k-{value}" for="{radio_id}"><span class="dot"></span>{html.escape(shown)}</label>'
        else:
            extra = ""
            label = f'<label for="{radio_id}">{html.escape(shown)}</label>'
        rows.append(f'<input type="radio" name="{name}" id="{radio_id}" value="{value}"{state}{extra}>{label}')
    described = f' aria-describedby="{why_id}"' if why else ""
    hint = f'\n<p class="hint" id="{why_id}">{html.escape(why)}</p>' if why else ""
    return (
        f'<fieldset class="seg"{described}>\n<legend>{legend}</legend>\n<div>\n'
        + "\n".join(rows)
        + f"\n</div>\n</fieldset>{hint}"
    )


def form_action(path, include_all, next_anchor):
    """/approve or /reject, keeping the tab, and naming the bundle the page should open at afterwards."""
    query = (["all=1"] if include_all else []) + ([f"next={next_anchor}"] if next_anchor else [])
    return path + ("?" + "&amp;".join(query) if query else "")


def render_bundle(item, status, include_all=False, next_anchor="", index=None):
    sid = html.escape(item["session_id"])
    tool = html.escape(item.get("tool") or "")
    anchor = bundle_anchor(item)
    draft = item.get("draft") or {}
    domain = draft.get("domain") if draft.get("domain") in runtime.DOMAINS else "code"
    land_meta = item.get("land") or {}
    if land_meta.get("commits"):
        commits = [{"sha": c.get("sha", ""), "subject": c.get("subject", "")} for c in land_meta["commits"] if c.get("sha")]
    else:
        commits = inbox.candidate_commits(item)
    # A change stores a commit: without one, Change shows disabled, with the reason.
    kinds = runtime.KINDS if commits else tuple(name for name in runtime.KINDS if name != "change")
    draft_kind = draft.get("kind")
    if draft_kind in kinds:
        kind = draft_kind
    elif commits:
        kind = "change"
    else:
        kind = "learning"
    iden = repo.read_identity()
    # As approve does: the bundle's own id, else the origin of its repo.
    remote = (land_meta.get("remote_repo") or "").strip()
    if not remote and item.get("repo") and Path(str(item["repo"])).is_dir():
        remote = repo.git_remote_repo_id(str(item["repo"]))
    choices = view.send_to_choices(status, remote) if item.get("tool") != "git" else []
    filed = render_filed_under(status, iden, remote, item.get("ended_at") or "", choices)
    person = view.identity_summary(status, iden, remote, choices)[0]
    files_as = memory_rules.document_id(
        "‹person›" if person.get("token") or not person["person"] else person["person"], kind, item["session_id"]
    )
    if index is not None:
        # The long queue's index row, from what this bundle already worked out: no more git.
        snippet = (
            draft.get("text")
            or (commits[0].get("subject") if commits else "")
            or item.get("last_assistant_message")
            or ""
        )
        index.append({
            "anchor": anchor,
            "tool": item.get("tool") or "",
            "session_id": item["session_id"],
            "repo": repo_heading(remote, item.get("repo")),
            "kind": kind,
            "text": snippet,
            "when": item.get("ended_at") or "",
        })
    # The Approve form's first button is its default, which Enter in a text field clicks. Disabled, it
    # clicks nothing: only the footer's Approve approves, as a stray approve is hard to undo. For a Kind or
    # Domain segment Chrome passes over a disabled button, so review.js stops Enter there.
    is_session = item.get("tool") not in ("git", approval.NOTE_TOOL)
    show_commit_helper = is_session and bool(commits)
    show_message_helper = is_session and bool((item.get("last_assistant_message") or "").strip())
    return f"""<article class="bundle" id="{anchor}" aria-labelledby="{anchor}-h">
{render_header(item, anchor, remote)}
<form id="approve-{anchor}" method="post" action="{form_action("/approve", include_all, next_anchor)}">
<button type="submit" disabled hidden></button>
<input type="hidden" name="session_id" value="{sid}">
<input type="hidden" name="tool" value="{tool}">
<div class="sheet">
<div class="source">
{render_source(item, commits, draft, land_meta)}
{render_note(anchor, kind, draft, files_as, show_commit_helper=show_commit_helper, show_message_helper=show_message_helper)}
</div>
<div class="side">
{segmented(anchor, "kind", "Kind", KIND_NAMES, kind, () if commits else ("change",), "" if commits else NO_CHANGE)}
{segmented(anchor, "domain", "Domain", DOMAIN_NAMES, domain)}
{filed}
{render_linked()}
</div>
</div>
</form>
<form id="reject-{anchor}" method="post" action="{form_action("/reject", include_all, next_anchor)}">
<input type="hidden" name="session_id" value="{sid}">
<input type="hidden" name="tool" value="{tool}">
</form>
{render_footer(status, anchor, remote, choices)}
</article>"""

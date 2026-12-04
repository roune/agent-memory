"""Pure HTML rendering for the local review page.

Layer 4 of the agent_memory package: depends on Layers 0-3 and review_ui.view,
with zero HTTP server or socket dependencies.
"""

import html
from pathlib import Path

import outbox
import server_client

from agent_memory import delivery, inbox, repo, runtime
from agent_memory.review_ui import view

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Agent memory</title>
<style>
  body { font: 16px/1.45 ui-sans-serif, system-ui, sans-serif; margin: 2rem auto; max-width: 46rem; color: #1c1917; background: #fafaf9; }
  h1 { font-size: 1.4rem; }
  article { background: white; border: 1px solid #e7e5e4; border-radius: 8px; padding: 1rem 1.1rem; margin: 1rem 0; }
  .meta { color: #57534e; font-size: 0.92rem; }
  pre { white-space: pre-wrap; background: #f5f5f4; padding: 0.7rem; border-radius: 6px; }
  fieldset { border: 1px solid #e7e5e4; border-radius: 6px; margin: 0.8rem 0; }
  fieldset label { font-family: ui-monospace, monospace; font-size: 0.92rem; }
  label { display: block; margin-top: 0.7rem; }
  textarea { width: 100%; min-height: 7rem; font: inherit; }
  select { font: inherit; }
  button { font: inherit; margin-right: 0.4rem; margin-top: 0.8rem; }
  a { color: #1d4ed8; }
  code { font-family: ui-monospace, monospace; font-size: 0.88rem; overflow-wrap: anywhere; }
  ul.commits { margin: 0.3rem 0; padding-left: 1.2rem; }
  .banner { border-radius: 6px; padding: 0.6rem 0.8rem; margin: 0.6rem 0; background: #f5f5f4; }
  .banner.ok { background: #ecfdf5; }
  .banner.warn { background: #fffbeb; }
  .banner.bad { background: #fef2f2; }
  input[readonly] { background: #f5f5f4; }
</style>
</head>
<body>
<h1>Review</h1>
<p class="meta">__LEAD__</p>
__BANNER__
__ITEMS__
<script>
// The long-text note follows the textarea as you type. Without JS it shows
// how the text was when the page loaded.
document.querySelectorAll("textarea[data-long-chars]").forEach(function (area) {
  var note = area.form && area.form.querySelector("[data-long-note]");
  if (!note) return;
  var limit = parseInt(area.getAttribute("data-long-chars"), 10);
  var update = function () { note.hidden = Array.from(area.value).length <= limit; };
  area.addEventListener("input", update);
  update();
});
// Send to: the identity block of the chosen server is the one sent. Without JS
// the choice stays off, and the hidden home field is sent. A change stores a
// commit, so it goes home: the other servers are offered for the other kinds.
document.querySelectorAll("select[data-send-to]").forEach(function (choice) {
  var form = choice.form;
  var blocks = form.querySelectorAll("fieldset[data-identity]");
  var home = form.querySelector("input[data-home]");
  var kind = form.querySelector("select[name=kind]");
  var show = function () {
    var change = kind && kind.value === "change";
    Array.from(choice.options).forEach(function (option, index) {
      option.disabled = change && index > 0;
    });
    if (change) choice.selectedIndex = 0;
    blocks.forEach(function (block) {
      var on = block.getAttribute("data-identity") === choice.value;
      block.disabled = !on;
      block.hidden = !on;
    });
  };
  if (home) home.disabled = true;
  choice.disabled = false;
  choice.addEventListener("change", show);
  if (kind) kind.addEventListener("change", show);
  show();
});
</script>
</body>
</html>
"""

# About 512 bge-small tokens of English prose.
LONG_TEXT_CHARS = 1800

DONE = {
    "sent": ("ok", "Approved and sent to the server."),
    "queued": ("warn", "Approved and queued: the server didn't answer. agent-memory sync sends it."),
    "rejected": ("ok", "Rejected."),
    "rejected-queued": ("warn", "Rejected and queued: the server didn't answer. agent-memory sync sends it."),
}


def pointer_block(commits, draft, land_meta):
    """The commits a land or hook bundle stores, and how to read them in git.

    Approve stores all of them, so they are listed, not offered as a choice.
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
    legend = f"Pull request #{pull_request}" if isinstance(pull_request, int) else "Commits"
    commands = ["git show --stat " + " ".join(sha[:12] for sha in shas)]
    if isinstance(pull_request, int):
        remote = (land_meta.get("remote_repo") or "").strip()
        commands.append(f"gh pr view {pull_request}" + (f" -R {remote}" if remote else ""))
    read = " · ".join(f"<code>{html.escape(command)}</code>" for command in commands)
    return (
        f'<fieldset><legend>{html.escape(legend)}</legend><ul class="commits">{items}</ul></fieldset>'
        f'<input type="hidden" name="commit" value="{html.escape(tip)}">'
        f'<p class="meta">The memory stores these commits, not their diff. Read them in git: {read}</p>'
    )


def select_options(choices, selected):
    return "".join(
        f'<option{" selected" if choice == selected else ""}>{html.escape(choice)}</option>'
        for choice in choices
    )


def _banner(kind, text):
    return f'<p class="banner {kind}">{text}</p>'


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


def render_banner(status, done="", sent_to=""):
    """Connected, offline or not configured; what waits in the outbox; and what failed for good."""
    parts = []
    if done in DONE:
        kind, text = DONE[done]
        if sent_to and done == "sent":
            text = f"Approved and sent to {sent_to}."
        elif sent_to and done == "queued":
            text = f"Approved and queued for {sent_to}: it didn't answer. agent-memory sync sends it."
        parts.append(_banner(kind, html.escape(text)))
    if status is None:
        return "\n".join(parts)
    url = html.escape(status.get("url") or "")
    if not status["configured"]:
        parts.append(_banner("bad", html.escape(status["error"]) + ". Approve and Reject need a server."))
    elif status["connected"]:
        who = status["who"] or {}
        parts.append(_banner("ok", f"Connected to <code>{url}</code> as {html.escape(delivery.describe_caller(who))}."))
    else:
        parts.append(
            _banner(
                "warn",
                f"Offline: <code>{url}</code> didn't answer ({html.escape(status['error'])}). "
                "Approve and Reject wait in the outbox until <code>agent-memory sync</code> sends them.",
            )
        )
    # Each other server a bundle on this page goes to: render_page asked it already, through server_view.
    homes = status.get("homes") or set()
    for other, who in (status.get("whos") or {}).items():
        if other == status.get("url") or other not in homes:
            continue
        shown = html.escape(other)
        if who is not None:
            parts.append(_banner("ok", f"Also connected to <code>{shown}</code> as {html.escape(delivery.describe_caller(who))}."))
        else:
            said = html.escape((status.get("errors") or {}).get(other) or "no answer")
            parts.append(
                _banner(
                    "warn",
                    f"Offline: <code>{shown}</code> didn't answer ({said}). "
                    "Approve and Reject for its repos wait in the outbox.",
                )
            )
    waiting = status["outbox"]
    if waiting["queued"]:
        parts.append(
            _banner(
                "warn",
                f"Queued: {waiting['queued']} waiting in the outbox, the oldest for "
                f"{html.escape(waiting['oldest'] or 'a while')}. <code>agent-memory sync</code> sends them.",
            )
        )
    if status["failed"]:
        parts.append(render_failed(status["failed"]))
    return "\n".join(parts)


def home_field(status, remote):
    """A hidden field naming the server whose identity the page shows: Approve checks it against the route of the
    remote id it gets, so an edited Remote repo id can't send the note to a server the page didn't show."""
    try:
        routing = server_client.read_routing() if (status or {}).get("config") else None
        route = server_client.route_for(remote, routing) if routing else None
    except server_client.ConfigError:
        return ""
    return f'<input type="hidden" name="server" value="{html.escape(route.home)}" data-home>' if route else ""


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
                f'<label>Organization <select name="org">{select_options(orgs, who.get("org"))}</select></label>\n'
                f'<label>Team <select name="team">{select_options(teams, who.get("team"))}</select></label>\n'
                f'<label>Person (id prefix) <input name="person" type="text" value="{person}" readonly></label>\n'
                '<p class="meta">Your token sets person, and the organizations and teams you may write as.</p>'
            )
        return (
            '<label>Organization <input name="org" type="text" value="" placeholder="your token\'s"></label>\n'
            '<label>Team <input name="team" type="text" value="" placeholder="your token\'s"></label>\n'
            '<label>Person (id prefix) <input name="person" type="text" value="" '
            'placeholder="set by your token" readonly></label>\n'
            '<p class="meta">Your token sets person. Blank organization and team mean your token\'s.</p>'
        )
    org_d = html.escape(iden.get("org") or "")
    team_d = html.escape(iden.get("team") or "")
    person_d = html.escape(iden.get("person") or "")
    return (
        f'<label>Organization <input name="org" type="text" value="{org_d}" autocomplete="organization"></label>\n'
        f'<label>Team <input name="team" type="text" value="{team_d}" autocomplete="organization-title"></label>\n'
        f'<label>Person (id prefix) <input name="person" type="text" value="{person_d}"></label>'
    )


def send_to_fields(status, iden, remote, choices):
    """The Send to choice and one identity block per server. Without JS the choice stays off, so only home is sent."""
    options = "".join(
        f'<option value="{html.escape(name)}"{" selected" if index == 0 else ""}>{html.escape(name)}'
        f'{", home" if index == 0 else ""} ({html.escape(url)})</option>'
        for index, (name, url, _token) in enumerate(choices)
    )
    blocks = []
    for index, (name, url, token) in enumerate(choices):
        off = "" if index == 0 else " disabled hidden"
        blocks.append(
            f'<fieldset data-identity="{html.escape(name)}"{off}><legend>As on {html.escape(name)}</legend>\n'
            f"{identity_fields(status, iden, remote, url=url, token=token)}\n</fieldset>"
        )
    return (
        home_field(status, remote)
        + f'\n<label>Send to <select name="server" data-send-to disabled>{options}</select></label>\n'
        '<p class="meta">A memory that stores a commit (a change) goes to the home server, where commit dedupe looks.</p>\n'
        + "\n".join(blocks)
    )


def render_page(items, include_all, status=None, done="", sent_to=""):
    lead = "Sessions whose work is on the default branch, plus anything you pinned."
    if include_all:
        lead = "Every inbox bundle."
    if not items:
        body = "<p>Nothing to review.</p>"
    else:
        blocks = []
        for item in items:
            sid = html.escape(item["session_id"])
            tool = html.escape(item.get("tool") or "")
            draft = item.get("draft") or {}
            domain = draft.get("domain") if draft.get("domain") in runtime.DOMAINS else "code"
            draft_text = html.escape(draft.get("text") or "")
            land_meta = item.get("land") or {}
            if land_meta.get("commits"):
                commits = [
                    {"sha": c.get("sha", ""), "subject": c.get("subject", "")}
                    for c in land_meta["commits"]
                    if c.get("sha")
                ]
            else:
                commits = inbox.candidate_commits(item)
            kinds = runtime.KINDS if commits else tuple(name for name in runtime.KINDS if name != "change")
            draft_kind = draft.get("kind")
            if draft_kind in kinds:
                kind = draft_kind
            elif commits:
                kind = "change"
            else:
                kind = "learning"
            if commits and item.get("tool") == "git":
                commit_block = pointer_block(commits, draft, land_meta)
            elif commits:
                radios = []
                default_sha = (draft.get("commit") or "").strip()
                if not any(commit["sha"] == default_sha for commit in commits):
                    default_sha = commits[0]["sha"]
                for commit in commits:
                    checked = " checked" if commit["sha"] == default_sha else ""
                    short = html.escape(commit["sha"][:10])
                    subj = html.escape(commit.get("subject") or "")
                    sha = html.escape(commit["sha"])
                    radios.append(
                        f'<label><input type="radio" name="commit" value="{sha}"{checked}> {short} {subj}</label>'
                    )
                commit_block = "<fieldset><legend>Commit</legend>" + "".join(radios) + "</fieldset>"
            else:
                commit_block = "<p class=\"meta\">No commit yet. A change needs one. The working tree diff stays in git.</p>"
            message = item.get("last_assistant_message") or ""
            message_block = ""
            if message:
                message_block = f"<pre>{html.escape(message[:4000])}</pre>"
            text_label = "Context of this commit" if kind == "change" else "Keep this text"
            # Rendered for every form, and hidden while the text is short. The
            # page script follows the textarea; without JS it shows the load state.
            hidden = "" if len(draft.get("text") or "") > LONG_TEXT_CHARS else " hidden"
            long_note = (
                f'<p class="meta" data-long-note aria-live="polite"{hidden}>This text is long. '
                "The embedding reads only about the first 512 tokens. "
                "Trim it, or keep what matters first.</p>"
            )
            iden = repo.read_identity()
            # As approve does: the bundle's own id, else the origin of its repo.
            rr_default = (land_meta.get("remote_repo") or "").strip()
            if not rr_default and item.get("repo") and Path(str(item["repo"])).is_dir():
                rr_default = repo.git_remote_repo_id(str(item["repo"]))
            remote_d = html.escape(rr_default)
            occurred_default = html.escape(item.get("ended_at") or "")
            record_val = ""
            record_block = (
                '<label>Record <select name="record">'
                + "".join(
                    f'<option value="{html.escape(r)}"{" selected" if r == record_val else ""}>{html.escape(r or "(none)")}</option>'
                    for r in runtime.RECORDS
                )
                + "</select></label>"
            )
            choices = view.send_to_choices(status, rr_default) if item.get("tool") != "git" else []
            who_fields = (
                send_to_fields(status, iden, rr_default, choices)
                if choices
                else home_field(status, rr_default) + "\n" + identity_fields(status, iden, rr_default)
            )
            extra_fields = f"""
{who_fields}
<label>Occurred at <input name="occurred_at" type="text" value="{occurred_default}"></label>
<label>Remote repo id <input name="remote_repo" type="text" value="{remote_d}" placeholder="github.com/owner/repo"></label>
{record_block}
<label>Subject <input name="subject" type="text" value=""></label>
<label>Alarm <input name="alarm" type="text" value=""></label>
<label>Look at <input name="look_at" type="text" value=""></label>
<label>Supersedes (document id) <input name="supersedes" type="text" value=""></label>
<label>Superseded by <input name="superseded_by" type="text" value=""></label>
<label>Updates (document id) <input name="updates" type="text" value=""></label>
"""
            blocks.append(
                f"""<article>
<p><strong>{html.escape(item.get("repo") or "")}</strong></p>
<p class="meta">{tool} · {sid} · {html.escape(item.get("ended_at") or "")}</p>
<p class="meta">A change stores the context of its commits. The diff stays in git.</p>
<form method="post" action="/approve">
<input type="hidden" name="session_id" value="{sid}">
<input type="hidden" name="tool" value="{tool}">
{commit_block}
{message_block}
<label>Kind <select name="kind">{select_options(kinds, kind)}</select></label>
<label>Domain <select name="domain">{select_options(runtime.DOMAINS, domain)}</select></label>
{extra_fields}
<label>{text_label} <textarea name="text" data-long-chars="{LONG_TEXT_CHARS}">{draft_text}</textarea></label>
{long_note}
<button type="submit">Approve</button>
</form>
<form method="post" action="/reject">
<input type="hidden" name="session_id" value="{sid}">
<input type="hidden" name="tool" value="{tool}">
<button type="submit">Reject</button>
</form>
</article>"""
            )
        body = "\n".join(blocks)
    toggle = "Show the hidden sessions" if not include_all else "Show the default queue"
    href = "/?all=1" if not include_all else "/"
    body += f'<p><a href="{href}">{toggle}</a></p>'
    return (
        PAGE.replace("__LEAD__", html.escape(lead))
        .replace("__BANNER__", render_banner(status, done, sent_to))
        .replace("__ITEMS__", body)
    )

"""The admin panel at /admin (docs/sso-plan.md, A1): members, sign-in settings, audit log. Needs Starlette.

Plain HTML forms built on the server: no script, every value escaped, the
headers in pages.py. Signing in goes through the provider, as the CLI's
sign-in does (oauth.PANEL_CLIENT), and leaves a browser session.

- Every request reads the person's role again, so a demotion or removal
  applies at the next click. Admins and owners only.
- A session unused for an hour asks for a new sign-in.
- Every POST must come from the public URL's Origin and carry the session's
  form value. No GET changes anything but the sign-in page's pending row.
- Owners change owners, admins and the sign-in settings. Admins manage
  Members and Readers. Nobody can demote, remove or rebind the first owner
  here; only the host can.
- Every change goes to the audit log. CSV exports escape cells that start
  with = + - or @.
"""

import csv
import io
import json
from urllib.parse import parse_qs, urlencode

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response
from starlette.routing import Route

from agent_memory_server import browser_session, members, oauth, oauth_store, oidc, pages

MAX_FORM = 64 * 1024
# For BrowserRules: the panel's POSTs are forms.
FORM_PATHS = frozenset(
    {
        "/admin/members/invite",
        "/admin/members/change",
        "/admin/members/sign-out",
        "/admin/members/rebind",
        "/admin/members/remove",
        "/admin/sign-in",
        "/admin/sign-out",
    }
)
DONE = {
    "invited": "Invited.",
    "changed": "Changed.",
    "signed-out": "Signed out everywhere: their tokens are revoked and their browser sessions ended.",
    "rebound": "Their next verified sign-in with that email binds the new provider account.",
    "removed": "Removed: their tokens are revoked, and they can't sign in until they're invited again.",
    "saved": "Saved. The settings apply at the next sign-in.",
}
SETTING_LABELS = (
    ("provisioning", "Provisioning"),
    ("domains", "Domains"),
    ("default_role", "Default role"),
    ("default_team", "Default team"),
    ("groups_claim", "Groups claim"),
    ("group_mappings", "Group mappings"),
    ("person_name", "Person name"),
    ("default_lifetime", "Default lifetime"),
    ("mcp_clients", "MCP clients"),
    ("registration", "Dynamic registration"),
)


class Refusal(Exception):
    """A panel action this person may not take, or bad input. status is 403 or 400."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def may_manage(actor, target):
    """Whether actor may change, sign out, rebind or remove target from the panel."""
    if target.first_owner:
        return False
    return actor.role == "owner" or target.role in ("member", "reader")


def may_give(actor, role):
    return actor.role == "owner" or role in ("member", "reader")


def csv_cell(value):
    """A cell a spreadsheet won't run as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def csv_response(name, header, rows):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    for row in rows:
        writer.writerow([csv_cell(value) for value in row])
    return Response(
        out.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{name}"', **pages.security_headers()},
    )


def _e(value):
    return pages.escape("" if value is None else value)


def _options(choices, chosen):
    return "".join(
        f'<option value="{_e(value)}"{" selected" if value == chosen else ""}>{_e(label)}</option>'
        for value, label in choices
    )


async def read_form(request):
    """A form post as {name: [values]}."""
    raw = await request.body()
    if len(raw) > MAX_FORM:
        raise Refusal("the form is too large")
    try:
        return parse_qs(raw.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError:
        raise Refusal("the form must be UTF-8") from None


def one(form, name):
    values = form.get(name) or [""]
    if len(values) > 1:
        raise Refusal(f"{name} may appear only once")
    return values[0].strip()


def routes(settings, store, provider):
    issuer = settings.public_url
    public_origin = pages.origin(issuer).lower()

    async def signin_page(request, status=200, problem=None, action="continue"):
        """Sign in to the panel, through the provider, coming back to this page.

        action "another" ends this browser's session first, for someone signed
        in here who isn't an admin.
        """
        path = request.url.path if request.method == "GET" else "/admin"
        try:
            await run_in_threadpool(provider.configuration)
        except oidc.ProviderError:
            return pages.page("Can't sign in", "<p>The sign-in provider can't be reached. Try again soon.</p>", status=502)
        pending_id, value = await run_in_threadpool(
            oauth_store.start, store, oauth.PANEL_CLIENT, issuer + path, None, "-", issuer, ("read",), "never"
        )
        label = "Sign in with another account" if action == "another" else "Sign in"
        body = (
            (f'<p class="error">{_e(problem)}</p>' if problem else "")
            + "<p>The admin panel is for this server's admins and owners. Sign in with your organization's account.</p>"
            + '<form method="post" action="/oauth/consent">'
            + f'<input type="hidden" name="pending" value="{_e(pending_id)}">'
            + f'<input type="hidden" name="value" value="{_e(value)}">'
            + f'<button class="primary" name="action" value="{action}">{label}</button></form>'
        )
        return pages.page("agent-memory admin", body, status=status)

    async def who(request):
        """(member, cookie) for an admin or owner with a live session; else (None, a response)."""
        cookie = request.cookies.get(oauth.SESSION_COOKIE)
        session = await run_in_threadpool(browser_session.find, store, cookie)
        if session is None or session["idle"]:
            if request.method != "GET":
                return None, pages.page("Signed out", "<p>Your session has ended. Sign in again.</p>", status=403)
            return None, await signin_page(request)
        member = await run_in_threadpool(members.member_by_person, store, session["person"])
        if member is None or member.status != "active" or member.role not in ("admin", "owner"):
            if request.method != "GET":
                return None, pages.page("Not allowed", "<p>The admin panel is for this server's admins and owners.</p>", status=403)
            problem = f"You're signed in as {session['person']}, who can't use the admin panel."
            return None, await signin_page(request, status=403, problem=problem, action="another")
        await run_in_threadpool(browser_session.seen, store, session)
        return (member, cookie), None

    async def posted(request):
        """(member, cookie, form) for a panel POST, or (None, None, a response)."""
        if (request.headers.get("origin") or "").lower() != public_origin:
            return None, None, pages.page("Refused", "<p>This form can only be sent from this server's own pages.</p>", status=403)
        found, response = await who(request)
        if response is not None:
            return None, None, response
        member, cookie = found
        try:
            form = await read_form(request)
            if not browser_session.form_ok(cookie, one(form, "form")):
                raise Refusal("this form has expired; reload the page", status=403)
        except Refusal as refusal:
            return None, None, pages.page("Refused", f"<p>{_e(refusal)}</p>", status=refusal.status)
        return member, cookie, form

    def frame(member, cookie, title, body, status=200):
        tabs = [("/admin/members", "Members")]
        if member.role == "owner":
            tabs.append(("/admin/sign-in", "Sign-in"))
        tabs.append(("/admin/audit", "Audit log"))
        nav = "".join(f'<a href="{path}">{_e(label)}</a> ' for path, label in tabs)
        signout = (
            '<form method="post" action="/admin/sign-out" class="inline">'
            f'<input type="hidden" name="form" value="{_e(browser_session.form_value(cookie))}">'
            f"<span class=\"note\">{_e(member.person)}, {_e(member.role)}</span> <button>Sign out</button></form>"
        )
        return pages.page(title, f"<nav>{nav}{signout}</nav>{body}", status=status)

    def hidden(cookie):
        return f'<input type="hidden" name="form" value="{_e(browser_session.form_value(cookie))}">'

    def role_choices(actor):
        return [(role, role.capitalize()) for role in members.ROLES if may_give(actor, role)]

    async def index(request):
        return pages.redirect("/admin/members")

    async def members_page(request, notice="", status=200):
        found, response = await who(request)
        if response is not None:
            return response
        member, cookie = found
        params = request.query_params if request.method == "GET" else {}
        role_filter, team_filter = params.get("role", ""), params.get("team", "")
        everyone = await run_in_threadpool(members.list_members, store)
        counts = await run_in_threadpool(members.token_counts, store)
        shown = [
            person
            for person in everyone
            if (not role_filter or person.role == role_filter) and (not team_filter or team_filter in (person.team, *person.other_teams))
        ]
        done = DONE.get(params.get("done", ""), "")
        notice = notice or done
        roles = role_choices(member)
        rows = []
        for person in shown:
            manage = may_manage(member, person)
            check = f'<input type="checkbox" name="person" value="{_e(person.person)}" form="bulk">' if manage else ""
            actions = ""
            if manage:
                actions = (
                    '<form method="post" action="/admin/members/change" class="inline">'
                    + hidden(cookie)
                    + f'<input type="hidden" name="person" value="{_e(person.person)}">'
                    + f'<select name="role" aria-label="role">{_options(roles, person.role)}</select>'
                    + f'<input name="team" value="{_e(person.team)}" aria-label="team" size="10">'
                    + "<button>Save</button></form>"
                )
                for action, label in (("sign-out", "Sign out everywhere"), ("rebind", "Reconnect sign-in"), ("remove", "Remove")):
                    actions += (
                        f'<form method="post" action="/admin/members/{action}" class="inline">'
                        + hidden(cookie)
                        + f'<input type="hidden" name="person" value="{_e(person.person)}"><button>{label}</button></form>'
                    )
            teams = ", ".join((person.team, *person.other_teams))
            owner = " (first owner)" if person.first_owner else ""
            rows.append(
                "<tr>"
                f"<td>{check}</td><td>{_e(person.person)}</td><td>{_e(person.email)}</td>"
                f"<td>{_e(person.role)}{owner}</td><td>{_e(teams)}</td><td>{_e(person.provisioning)}</td>"
                f"<td>{_e(person.status)}</td><td>{_e(person.last_signin_at or 'never')}</td>"
                f"<td>{counts.get(person.person, 0)}</td><td>{actions}</td>"
                "</tr>"
            )
        filter_roles = [("", "Any role"), *[(role, role.capitalize()) for role in members.ROLES]]
        query = urlencode({name: value for name, value in (("role", role_filter), ("team", team_filter)) if value})
        body = (
            (f'<p class="notice">{_e(notice)}</p>' if notice else "")
            + "<h2>Invite</h2>"
            + '<form method="post" action="/admin/members/invite">'
            + hidden(cookie)
            + '<input name="email" type="email" placeholder="email" aria-label="email" required>'
            + '<input name="person" placeholder="person name" aria-label="person name" required>'
            + f'<select name="role" aria-label="role">{_options(roles, "member")}</select>'
            + '<input name="team" placeholder="team" aria-label="team" required>'
            + "<button>Invite</button></form>"
            + '<p class="note">No mail is sent: tell them to sign in.</p>'
            + "<h2>Members</h2>"
            + '<form method="get" action="/admin/members">'
            + f'<select name="role" aria-label="filter by role">{_options(filter_roles, role_filter)}</select>'
            + f'<input name="team" value="{_e(team_filter)}" placeholder="team" aria-label="filter by team">'
            + f'<button>Filter</button> <a href="/admin/members.csv{"?" + query if query else ""}">CSV</a></form>'
            + '<form id="bulk" method="post" action="/admin/members/change">'
            + hidden(cookie)
            + f'For the ones ticked: <select name="role" aria-label="new role"><option value="">same role</option>{_options(roles, None)}</select>'
            + '<input name="team" placeholder="same team" aria-label="new team"><button>Change</button></form>'
            + "<table><thead><tr><th></th><th>Person</th><th>Email</th><th>Role</th><th>Teams</th><th>Joined by</th>"
            + "<th>Status</th><th>Last sign-in</th><th>Tokens</th><th></th></tr></thead><tbody>"
            + "".join(rows)
            + "</tbody></table>"
        )
        return frame(member, cookie, "Members", body, status=status)

    async def members_csv(request):
        found, response = await who(request)
        if response is not None:
            return response
        params = request.query_params
        everyone = await run_in_threadpool(members.list_members, store)
        counts = await run_in_threadpool(members.token_counts, store)
        rows = [
            (m.person, m.email, m.role, m.team, " ".join(m.other_teams), m.provisioning, m.status, m.last_signin_at, counts.get(m.person, 0))
            for m in everyone
            if (not params.get("role") or m.role == params["role"])
            and (not params.get("team") or params["team"] in (m.team, *m.other_teams))
        ]
        header = ("person", "email", "role", "team", "other_teams", "provisioning", "status", "last_signin_at", "active_tokens")
        return csv_response("members.csv", header, rows)

    async def member_action(request):
        action = request.path_params["action"]
        actor, cookie, form = await posted(request)
        if actor is None:
            return form
        try:
            if action == "invite":
                role = one(form, "role")
                if not may_give(actor, role):
                    raise Refusal(f"only an owner can make someone an {role}", status=403)
                # The name's member, and the email's: inviting a removed member's email under
                # another name changes their record too (members.invite).
                for existing in (
                    await run_in_threadpool(members.member_by_person, store, one(form, "person")),
                    await run_in_threadpool(members.member_by_email, store, one(form, "email")),
                ):
                    if existing is not None and not may_manage(actor, existing):
                        raise Refusal(f"you can't change {existing.person}", status=403)
                await run_in_threadpool(
                    lambda: members.invite(store, one(form, "email"), one(form, "person"), role, one(form, "team"), actor=actor.person)
                )
                return pages.redirect("/admin/members?done=invited")
            people = [value.strip() for value in form.get("person", []) if value.strip()]
            if not people:
                raise Refusal("choose someone first")
            if action != "change" and len(people) > 1:
                raise Refusal("one person at a time")
            targets = []
            for name in people:
                target = await run_in_threadpool(members.member_by_person, store, name)
                if target is None:
                    raise Refusal(f"no member is called {name}")
                if not may_manage(actor, target):
                    first = " The first owner is changed only on the host." if target.first_owner else ""
                    raise Refusal(f"you can't change {name}.{first}", status=403)
                targets.append(target)
            if action == "change":
                role, team = one(form, "role"), one(form, "team")
                if role and not may_give(actor, role):
                    raise Refusal(f"only an owner can make someone an {role}", status=403)
                for target in targets:
                    await run_in_threadpool(lambda: members.change(store, target.person, role or None, team or None, actor=actor.person))
                return pages.redirect("/admin/members?done=changed")
            target = targets[0]
            if action == "sign-out":
                await run_in_threadpool(members.sign_out_everywhere, store, target.person, actor.person)
                return pages.redirect("/admin/members?done=signed-out")
            if action == "rebind":
                await run_in_threadpool(members.rebind, store, target.email, actor.person)
                return pages.redirect("/admin/members?done=rebound")
            if action == "remove":
                await run_in_threadpool(members.remove, store, target.person, actor.person)
                return pages.redirect("/admin/members?done=removed")
            raise Refusal("unknown action", status=404)
        except (Refusal, ValueError) as problem:
            status = problem.status if isinstance(problem, Refusal) else 400
            return await members_page(request, notice=f"Not done: {problem}", status=status)

    def settings_form(current, cookie, notice=""):
        mappings = "\n".join(
            ", ".join(value for value in (m["group"], m.get("role") or "", m.get("team") or "")).rstrip(", ")
            for m in current["group_mappings"]
        )
        rule = current["person_name"]
        claim = rule[len("claim:"):] if rule.startswith("claim:") else ""
        rule_choice = "claim" if claim else rule
        roles = [(role, role.capitalize()) for role in members.ROLES]
        provider_rows = (
            f"<tr><th>Issuer</th><td>{_e(settings.oidc_issuer)}</td></tr>"
            f"<tr><th>Client ID</th><td>{_e(settings.oidc_client_id)}</td></tr>"
            f"<tr><th>Client secret</th><td>in {_e(settings.oidc_client_secret_file)}</td></tr>"
            f"<tr><th>Public URL</th><td>{_e(settings.public_url)}</td></tr>"
            f"<tr><th>Org</th><td>{_e(current['org'])}</td></tr>"
        )
        return (
            (f'<p class="notice">{_e(notice)}</p>' if notice else "")
            + "<h2>Provider</h2><p class=\"note\">Set in .env on the host.</p>"
            + f"<table>{provider_rows}</table>"
            + "<h2>Settings</h2>"
            + '<form method="post" action="/admin/sign-in" class="stack">'
            + hidden(cookie)
            + f'<label>Provisioning <select name="provisioning">{_options((("invite", "Invite only"), ("automatic", "Automatic")), current["provisioning"])}</select></label>'
            + f'<label>Domains <input name="domains" value="{_e(" ".join(current["domains"]))}"></label>'
            + f'<label>Default role <select name="default_role">{_options(roles, current["default_role"])}</select></label>'
            + f'<label>Default team <input name="default_team" value="{_e(current["default_team"])}"></label>'
            + f'<label>Groups claim <input name="groups_claim" value="{_e(current["groups_claim"])}"></label>'
            + f'<label>Group mappings, one per line: group, role, team <textarea name="group_mappings" rows="4">{_e(mappings)}</textarea></label>'
            + f'<label>Person name <select name="person_name">{_options((("email-local", "the email before @"), ("email", "the whole email"), ("claim", "a claim")), rule_choice)}</select></label>'
            + f'<label>Claim for the person name <input name="person_claim" value="{_e(claim)}"></label>'
            + f'<label>Default lifetime <input name="default_lifetime" value="{_e(current["default_lifetime"])}"></label>'
            + f'<label>MCP clients <select name="mcp_clients">{_options((("any", "any client with a metadata document"), ("allowed", "only clients an admin allowed")), current["mcp_clients"])}</select></label>'
            + f'<label>Dynamic registration <select name="registration">{_options((("off", "off"), ("on", "on")), current["registration"])}</select></label>'
            + '<button class="primary">Save</button></form>'
        )

    async def signin_settings(request):
        found, response = await who(request)
        if response is not None:
            return response
        member, cookie = found
        if member.role != "owner":
            return frame(member, cookie, "Not allowed", "<p>Only owners change the sign-in settings.</p>", status=403)
        current = await run_in_threadpool(members.settings, store)
        notice = DONE.get(request.query_params.get("done", ""), "")
        return frame(member, cookie, "Sign-in", settings_form(current, cookie, notice))

    def parse_settings(form):
        values = {
            "provisioning": one(form, "provisioning"),
            "domains": one(form, "domains").replace(",", " ").split(),
            "default_role": one(form, "default_role"),
            "default_team": one(form, "default_team"),
            "groups_claim": one(form, "groups_claim"),
            "default_lifetime": one(form, "default_lifetime").lower(),
            "mcp_clients": one(form, "mcp_clients"),
            "registration": one(form, "registration"),
        }
        rule = one(form, "person_name")
        values["person_name"] = f"claim:{one(form, 'person_claim')}" if rule == "claim" else rule
        mappings = []
        for line in one(form, "group_mappings").splitlines():
            if not line.strip():
                continue
            parts = [part.strip() for part in line.split(",")]
            if len(parts) > 3:
                raise Refusal(f"a mapping is group, role, team: {line!r}")
            parts += [""] * (3 - len(parts))
            mappings.append({"group": parts[0], "role": parts[1] or None, "team": parts[2] or None})
        values["group_mappings"] = mappings
        for name, value in values.items():
            members.check_setting(name, value)
        return values

    async def save_settings(request):
        actor, cookie, form = await posted(request)
        if actor is None:
            return form
        if actor.role != "owner":
            return frame(actor, cookie, "Not allowed", "<p>Only owners change the sign-in settings.</p>", status=403)
        current = await run_in_threadpool(members.settings, store)
        try:
            values = parse_settings(form)
        except (Refusal, ValueError) as problem:
            return frame(actor, cookie, "Sign-in", settings_form(current, cookie, f"Not saved: {problem}"), status=400)
        for name, value in values.items():
            if members.check_setting(name, value) != current[name]:
                await run_in_threadpool(members.set_setting, store, name, value, actor.person)
        return pages.redirect("/admin/sign-in?done=saved")

    async def audit_page(request):
        found, response = await who(request)
        if response is not None:
            return response
        member, cookie = found
        params = request.query_params
        filters = {name: params.get(name) or None for name in ("action", "actor", "target")}
        entries = await run_in_threadpool(lambda: members.audit_log(store, limit=500, **filters))
        rows = "".join(
            f"<tr><td>{_e(entry['at'])}</td><td>{_e(entry['actor'])}</td><td>{_e(entry['action'])}</td>"
            f"<td>{_e(entry['target'])}</td><td><code>{_e(json.dumps(entry['detail'], sort_keys=True))}</code></td></tr>"
            for entry in entries
        )
        query = urlencode({name: value for name, value in filters.items() if value})
        body = (
            '<form method="get" action="/admin/audit">'
            + "".join(
                f'<input name="{name}" value="{_e(filters[name] or "")}" placeholder="{name}" aria-label="{name}">'
                for name in ("action", "actor", "target")
            )
            + f'<button>Filter</button> <a href="/admin/audit.csv{"?" + query if query else ""}">CSV</a></form>'
            + '<p class="note">The newest 500. The log keeps a year.</p>'
            + "<table><thead><tr><th>When</th><th>Who</th><th>What</th><th>On</th><th>Detail</th></tr></thead>"
            + f"<tbody>{rows}</tbody></table>"
        )
        return frame(member, cookie, "Audit log", body)

    async def audit_csv(request):
        found, response = await who(request)
        if response is not None:
            return response
        params = request.query_params
        filters = {name: params.get(name) or None for name in ("action", "actor", "target")}
        entries = await run_in_threadpool(lambda: members.audit_log(store, limit=None, **filters))
        rows = [(e["at"], e["actor"], e["action"], e["target"], json.dumps(e["detail"], sort_keys=True)) for e in entries]
        return csv_response("audit.csv", ("at", "actor", "action", "target", "detail"), rows)

    async def sign_out(request):
        actor, cookie, form = await posted(request)
        if actor is None:
            return form
        await run_in_threadpool(browser_session.end, store, cookie)
        response = pages.redirect("/admin")
        pages.clear_cookie(response, oauth.SESSION_COOKIE)
        return response

    return [
        Route("/admin", index, methods=["GET"]),
        Route("/admin/members", members_page, methods=["GET"]),
        Route("/admin/members.csv", members_csv, methods=["GET"]),
        Route("/admin/members/{action}", member_action, methods=["POST"]),
        Route("/admin/sign-in", signin_settings, methods=["GET"]),
        Route("/admin/sign-in", save_settings, methods=["POST"]),
        Route("/admin/audit", audit_page, methods=["GET"]),
        Route("/admin/audit.csv", audit_csv, methods=["GET"]),
        Route("/admin/sign-out", sign_out, methods=["POST"]),
    ]

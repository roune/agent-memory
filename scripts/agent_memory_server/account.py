"""The account page at /account (docs/sso-plan.md, A2). Needs Starlette.

For every signed-in member, as Claude's settings show a person their own
sessions: who they are here, their tokens, the MCP clients they approved,
and signing out. The same rules as the admin panel (panel.py): a browser
session through the provider, the role read again on every request, and
every POST from the public URL's Origin with the session's form value.

A person sees and revokes only their own tokens, and withdraws only their
own grants. Withdrawing a grant revokes the tokens it gave, so the app asks
for consent again next time.
"""

import json

from starlette.concurrency import run_in_threadpool
from starlette.routing import Route

from agent_memory_server import browser_session, grants, members, oauth, pages
from agent_memory_server.panel import Gate, Refusal, active_token, e, one, token_cells

FORM_PATHS = frozenset({"/account/revoke", "/account/withdraw", "/account/sign-out-everywhere", "/account/sign-out"})
DONE = {
    "revoked": "Revoked, with every token made from it.",
    "withdrawn": "Withdrawn: its tokens are revoked, and it asks you again next time.",
}


def routes(settings, store, provider):
    gate = Gate(
        settings,
        store,
        provider,
        roles=members.ROLES,
        title="agent-memory account",
        place="this server",
        intro="Your account on this agent-memory server: your tokens and the apps you connected. Sign in with your organization's account.",
        refused="This page is for this server's active members.",
    )

    def frame(member, cookie, body, status=200):
        nav = '<a href="/account">Your account</a> '
        if member.role in ("admin", "owner"):
            nav += '<a href="/admin">Admin panel</a> '
        signout = (
            '<form method="post" action="/account/sign-out" class="inline">'
            + gate.hidden(cookie)
            + f'<span class="note">{e(member.person)}, {e(member.role)}</span> <button>Sign out</button></form>'
        )
        return pages.page("Your account", f"<nav>{nav}{signout}</nav>{body}", status=status)

    async def account_page(request, notice="", status=200):
        found, response = await gate.who(request)
        if response is not None:
            return response
        member, cookie = found
        notice = notice or DONE.get(request.query_params.get("done", "") if request.method == "GET" else "", "")
        tokens = [
            {**row, "scopes": json.loads(row["scopes"])}
            for row in await run_in_threadpool(store.list_tokens)
            if row["person"] == member.person and active_token(row)
        ]
        token_rows = "".join(
            f"<tr>{token_cells(row)}<td>{gate.button('/account/revoke', cookie, 'Revoke', (('token', row['id']),))}</td></tr>"
            for row in tokens
        )
        approved = await run_in_threadpool(grants.for_person, store, member.person)
        app_rows = "".join(
            f"<tr><td>{e(grant['client_name'])}</td><td><code>{e(grant['client_id'])}</code></td><td>{e(grant['redirect_key'])}</td>"
            f"<td>{e(grant['approved_at'])}</td><td>{e(grant['lifetime'])}</td><td>{e(grant['used_at'] or 'never')}</td>"
            f"<td>{gate.button('/account/withdraw', cookie, 'Withdraw', (('grant', grant['id']),))}</td></tr>"
            for grant in approved
        )
        teams = ", ".join(member.other_teams) or "none"
        body = (
            (f'<p class="notice">{e(notice)}</p>' if notice else "")
            + "<table>"
            + f"<tr><th>Name</th><td>{e(member.person)}</td></tr>"
            + f"<tr><th>Email</th><td>{e(member.email)}</td></tr>"
            + f"<tr><th>Role</th><td>{e(member.role)}</td></tr>"
            + f"<tr><th>Team</th><td>{e(member.team)}</td></tr>"
            + f"<tr><th>Other teams you may write as</th><td>{e(teams)}</td></tr>"
            + "</table>"
            + "<h2>Your tokens</h2>"
            + '<p class="note">CLI sign-ins, setup tokens, read-only children, MCP clients and tokens an admin made for you.</p>'
            + "<table><thead><tr><th>Source</th><th>Label</th><th>Scopes</th><th>Resource</th><th>Created</th>"
            + "<th>Ends</th><th>Last used</th><th></th></tr></thead>"
            + f"<tbody>{token_rows}</tbody></table>"
            + "<h2>Connected apps</h2>"
            + '<p class="note">MCP clients you approved. Withdrawing one revokes its tokens; it asks you again next time.</p>'
            + "<table><thead><tr><th>App</th><th>Client ID</th><th>Redirect</th><th>Approved</th><th>For</th>"
            + "<th>Last used</th><th></th></tr></thead>"
            + f"<tbody>{app_rows}</tbody></table>"
            + "<h2>Sign out everywhere</h2>"
            + "<p>Revoke every token you hold and end every browser session, on every machine. You stay a member.</p>"
            + gate.button("/account/sign-out-everywhere", cookie, "Sign out everywhere")
        )
        return frame(member, cookie, body, status=status)

    async def account_action(request):
        action = request.path_params["action"]
        member, cookie, form = await gate.posted(request)
        if member is None:
            return form
        try:
            if action == "revoke":
                token_id = one(form, "token")
                row = next((row for row in await run_in_threadpool(store.list_tokens) if row["id"] == token_id), None)
                if row is None or row["person"] != member.person:
                    raise Refusal("that isn't one of your tokens", status=403)
                await run_in_threadpool(lambda: store.revoke_token(token_id, actor=member.person))
                return pages.redirect("/account?done=revoked")
            if action == "withdraw":
                grant_id = one(form, "grant")
                mine = await run_in_threadpool(grants.for_person, store, member.person)
                if grant_id not in {grant["id"] for grant in mine}:
                    raise Refusal("that isn't one of your connected apps", status=403)
                await run_in_threadpool(grants.withdraw, store, grant_id, member.person)
                return pages.redirect("/account?done=withdrawn")
            if action == "sign-out-everywhere":
                tokens, sessions = await run_in_threadpool(members.sign_out_everywhere, store, member.person, member.person)
                body = (
                    f"<p>Done: {tokens} token(s) revoked and {sessions} browser session(s) ended, this one too.</p>"
                    '<p><a href="/account">Sign in again</a></p>'
                )
                response = pages.page("Signed out everywhere", body)
                pages.clear_cookie(response, oauth.SESSION_COOKIE)
                return response
            if action == "sign-out":
                await run_in_threadpool(browser_session.end, store, cookie)
                response = pages.redirect("/account")
                pages.clear_cookie(response, oauth.SESSION_COOKIE)
                return response
            raise Refusal("unknown action", status=404)
        except (Refusal, ValueError) as problem:
            status = problem.status if isinstance(problem, Refusal) else 400
            return await account_page(request, notice=f"Not done: {problem}", status=status)

    return [
        Route("/account", account_page, methods=["GET"]),
        Route("/account/{action}", account_action, methods=["POST"]),
    ]

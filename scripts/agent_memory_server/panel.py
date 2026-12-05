"""What the admin panel and the account page share (docs/sso-plan.md, A1 and A2). Needs Starlette.

- Signing in goes through the provider, as the CLI's sign-in does
  (oauth.PANEL_CLIENT), and comes back to the page asked for.
- A Gate lets in people with a live browser session and one of its roles.
  It reads the person's role again on every request, and asks for a new
  sign-in after an hour without use.
- Every POST must come from the public URL's Origin and carry the
  session's form value.
- Pages are plain HTML, every value escaped; CSV exports escape cells a
  spreadsheet would run as a formula.
"""

import csv
import io
import secrets
import time
from urllib.parse import parse_qs

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from agent_memory_server import auth, browser_session, members, oauth, oauth_store, oidc, pages

MAX_FORM = 64 * 1024


class Refusal(Exception):
    """An action this person may not take, or bad input. status is 403 or 400."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class Once:
    """One-time values for the forms whose answer shows a secret once (a token, a client's secret).

    The answer to such a POST can't be a redirect, so a reload sends the form
    again; its one-time value is spent by then, and nothing is made twice.
    The values live in memory for KEEP seconds: one from before a restart is
    refused the same way, and the page that says so has a fresh form.
    """

    KEEP = 3600
    MOST = 10000

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._issued = {}

    def new(self):
        self._prune()
        value = secrets.token_urlsafe(16)
        self._issued[value] = self._clock()
        return value

    def spend(self, value):
        """Whether value was issued, unspent and fresh. Spends it."""
        self._prune()
        return isinstance(value, str) and self._issued.pop(value, None) is not None

    def _prune(self):
        cutoff = self._clock() - self.KEEP
        for value in [value for value, issued in self._issued.items() if issued < cutoff]:
            del self._issued[value]
        while len(self._issued) >= self.MOST:
            del self._issued[next(iter(self._issued))]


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


def e(value):
    return pages.escape("" if value is None else value)


def options(choices, chosen):
    return "".join(
        f'<option value="{e(value)}"{" selected" if value == chosen else ""}>{e(label)}</option>' for value, label in choices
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


def active_token(row):
    """Whether a list_tokens row still works: not revoked, and neither it nor its parent expired."""
    return row["revoked_at"] is None and not auth.is_expired(row)


def token_cells(row):
    """Source, label, scopes, resource, created, ends and last used, escaped, as table cells."""
    ends = auth.ends_at(row)
    return (
        f"<td>{e(row['source'])}</td><td>{e(row['label'])}</td><td>{e(' '.join(row['scopes']))}</td>"
        f"<td>{e(row['resource'] or 'everywhere')}</td><td>{e(row['created_at'])}</td>"
        f"<td>{e(auth.stamp(ends) if ends else 'never')}</td><td>{e(row['last_used_at'] or 'never')}</td>"
    )


class Gate:
    """Who may see a set of pages: people with a live session and one of roles.

    title and place name the pages ("the admin panel"); intro is the text on
    their sign-in page; refused, the text for a signed-in person it doesn't
    let in.
    """

    def __init__(self, settings, store, provider, roles, title, place, intro, refused):
        self.store = store
        self.provider = provider
        self.issuer = settings.public_url
        self.public_origin = pages.origin(self.issuer).lower()
        self.roles = tuple(roles)
        self.title = title
        self.place = place
        self.intro = intro
        self.refused = refused

    async def signin_page(self, request, status=200, problem=None, action="continue"):
        """Sign in through the provider, coming back to this page.

        action "another" ends this browser's session first, for someone
        signed in here whom the gate doesn't let in.
        """
        path = request.url.path
        try:
            await run_in_threadpool(self.provider.configuration)
        except oidc.ProviderError:
            return pages.page("Can't sign in", "<p>The sign-in provider can't be reached. Try again soon.</p>", status=502)
        pending_id, value = await run_in_threadpool(
            oauth_store.start, self.store, oauth.PANEL_CLIENT, self.issuer + path, None, "-", self.issuer, ("read",), "never"
        )
        label = "Sign in with another account" if action == "another" else "Sign in"
        body = (
            (f'<p class="error">{e(problem)}</p>' if problem else "")
            + f"<p>{e(self.intro)}</p>"
            + '<form method="post" action="/oauth/consent">'
            + f'<input type="hidden" name="pending" value="{e(pending_id)}">'
            + f'<input type="hidden" name="value" value="{e(value)}">'
            + f'<button class="primary" name="action" value="{action}">{label}</button></form>'
        )
        return pages.page(self.title, body, status=status)

    async def who(self, request):
        """(member, cookie) for a person the gate lets in, with a live session; else (None, a response)."""
        cookie = request.cookies.get(oauth.SESSION_COOKIE)
        session = await run_in_threadpool(browser_session.find, self.store, cookie)
        if session is None or session["idle"]:
            if request.method != "GET":
                return None, pages.page("Signed out", "<p>Your session has ended. Sign in again.</p>", status=403)
            return None, await self.signin_page(request)
        member = await run_in_threadpool(members.member_by_person, self.store, session["person"])
        if member is None or member.status != "active" or member.role not in self.roles:
            if request.method != "GET":
                return None, pages.page("Not allowed", f"<p>{e(self.refused)}</p>", status=403)
            problem = f"You're signed in as {session['person']}, who can't use {self.place}."
            return None, await self.signin_page(request, status=403, problem=problem, action="another")
        await run_in_threadpool(browser_session.seen, self.store, session)
        return (member, cookie), None

    async def posted(self, request):
        """(member, cookie, form) for a POST, or (None, None, a response)."""
        if (request.headers.get("origin") or "").lower() != self.public_origin:
            return None, None, pages.page("Refused", "<p>This form can only be sent from this server's own pages.</p>", status=403)
        found, response = await self.who(request)
        if response is not None:
            return None, None, response
        member, cookie = found
        try:
            form = await read_form(request)
            if not browser_session.form_ok(cookie, one(form, "form")):
                raise Refusal("this form has expired; reload the page", status=403)
        except Refusal as refusal:
            return None, None, pages.page("Refused", f"<p>{e(refusal)}</p>", status=refusal.status)
        return member, cookie, form

    @staticmethod
    def hidden(cookie):
        return f'<input type="hidden" name="form" value="{e(browser_session.form_value(cookie))}">'

    @staticmethod
    def button(action, cookie, label, fields=()):
        """A one-button form that posts fields (name, value pairs) to action."""
        inputs = "".join(f'<input type="hidden" name="{e(name)}" value="{e(value)}">' for name, value in fields)
        return f'<form method="post" action="{e(action)}" class="inline">{Gate.hidden(cookie)}{inputs}<button>{e(label)}</button></form>'

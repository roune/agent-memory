"""The authorization endpoints (docs/sso-plan.md, S2b and S3a). Needs the server extra.

The server is an OAuth 2.1 authorization server for itself. It sends people
to the organization's provider to sign in, applies members.admit, and issues
its own am_ tokens. Its clients:

- agent-memory-cli, the public client `agent-memory login` uses, built in,
  with a confirmation page at every sign-in;
- MCP clients that name themselves by a client ID metadata document
  (client_documents.py), with a consent page once per client and redirect
  URI (grants.py). They get one-hour read tokens bound to /mcp.

  GET  /.well-known/oauth-authorization-server       RFC 8414 metadata
  GET  /.well-known/oauth-protected-resource         RFC 9728, for the whole server
  GET  /.well-known/oauth-protected-resource/mcp     RFC 9728, for /mcp
  GET  /oauth/authorize   checks the request, shows the confirmation or consent page
  POST /oauth/consent     Continue or Allow: to the provider, with __Host-am_signin
  GET  /oauth/callback    the provider's answer: checks, admit, a code to the client
  GET  /oauth/code        the redirect URI for login --no-browser; the code
                          itself is shown by the page that ends the sign-in
  POST /oauth/token       the code and its PKCE verifier, for an am_ token
  POST /oauth/revoke      RFC 7009, from a public client with no secret

They are the server's own handlers rather than the MCP SDK's: the SDK matches
redirect URIs exactly (a loopback port must be free), drops the token
request's resource, has no iss on its redirects, and asks a revoke for a
client secret.

Every redirect back to the client carries iss (RFC 9207). Errors before the
redirect URI is known are an HTML page, never a redirect. The consent form's
answers move on by pages.forward(), not a redirect (see pages.py).

Every provider sign-in leaves a browser session (browser_session.py) in
__Host-am_session. Continue on the confirmation page skips the provider when
that session's provider sign-in is less than an hour old. The admin panel
signs in through the same pages as PANEL_CLIENT, which ends with the session
and a redirect to the panel instead of a code.

For an MCP client, the grant is looked for before the provider sign-in:
through this browser's session when it is fresh, else through its
__Host-am_consent cookie. With none, the consent page comes first. After the
sign-in, a person who has no grant and didn't approve gets the consent page
then, before any code.
"""

import base64
import binascii
import contextlib
import json
import logging
import re
from collections import deque
from datetime import datetime, timedelta, timezone
from time import monotonic
from urllib.parse import parse_qs, unquote_plus, urlencode, urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from store_core import StoreError

from agent_memory_server import auth, browser_session, client_documents, clients, grants, members, oauth_store, oidc, pages
from agent_memory_server.client_documents import DocumentError, is_client_id_url, redirect_registered

log = logging.getLogger("agent_memory_server")

CLI_CLIENT = "agent-memory-cli"
CLI_SCOPES = ("read", "write")
LOOPBACK_PATH = "/callback"
SIGNIN_COOKIE = "__Host-am_signin"
SESSION_COOKIE = "__Host-am_session"
# The admin panel signs in through the same pages, as this client, and ends
# with a browser session instead of a code.
PANEL_CLIENT = "agent-memory-panel"
PROVIDER_SCOPES = "openid email profile"
# Okta puts groups in the ID token only when asked for this scope; Google
# refuses it. So it is asked for only with a groups claim set and the
# provider listing it in scopes_supported.
GROUPS_SCOPE = "groups"
CALLBACK_PATH = "/oauth/callback"
CODE_PATH = "/oauth/code"
LOGIN_LABEL = "agent-memory login"
SETUP_LABEL = "agent-memory setup-token"
# agent-memory setup-token's tokens last a year unless the person chooses, as Claude's do.
SETUP_LIFETIME = "365d"
PURPOSES = ("login", "setup")
MCP_PATH = "/mcp"
MCP_SCOPES = ("read",)
# Okta zero-touch (S5): the RFC 7523 grant that carries an ID-JAG, advertised as the ID-JAG profile.
JWT_BEARER = "urn:ietf:params:oauth:grant-type:jwt-bearer"
ID_JAG_PROFILE = "urn:ietf:params:oauth:grant-profile:id-jag"
# An MCP client's access token. Refresh tokens come with S3b; until then the client signs in again.
ACCESS_FOR = timedelta(hours=1)
# Why grants.issue refused, when something ended the sign-in while its token was being made.
ENDED_MEANWHILE = {
    "reused": "this refresh token was already used, so its sign-in is revoked",
    "revoked": "this sign-in was revoked while the token was being made",
    "withdrawn": "the approval for this app was withdrawn",
}
CONSENT_COOKIE = grants.COOKIE
# The lifetimes the consent page offers, besides the server's default. A grant's lifetime ends its refresh family.
LIFETIMES = (("1d", "a day"), ("7d", "a week"), ("30d", "30 days"), ("90d", "90 days"), ("365d", "a year"), ("never", "no end"))
# Dynamic registrations a minute, for the whole server.
REGISTER_PER_MINUTE = 10
MAX_REGISTRATION = 16 * 1024
MAX_FORM = 16 * 1024
# The longest client state and redirect URI /oauth/authorize keeps.
MAX_STATE = 512
MAX_REDIRECT = 512
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43,128}")
_ONE_OF_EACH = (
    "client_id",
    "redirect_uri",
    "response_type",
    "code_challenge",
    "code_challenge_method",
    "state",
    "scope",
    "resource",
    "lifetime",
    "purpose",
)

# For BrowserRules: these take any Origin (they use no cookie), and these take form posts.
ANY_ORIGIN_PATHS = frozenset(
    {
        "/oauth/token",
        "/oauth/revoke",
        "/oauth/register",
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource" + MCP_PATH,
    }
)
FORM_PATHS = frozenset({"/oauth/token", "/oauth/revoke", "/oauth/consent"})


class OAuthError(Exception):
    """An answer from /oauth/token or /oauth/revoke, as RFC 6749 section 5.2 JSON."""

    def __init__(self, error, description, status=400):
        super().__init__(description)
        self.error = error
        self.status = status


challenge_of = oauth_store.challenge_of


def is_loopback_redirect(uri):
    """http to 127.0.0.1, localhost or [::1], on any port, at /callback, with nothing else (RFC 8252).

    Matched by client_documents' strict pattern, not urlsplit alone, which
    reads a backslash or a user name differently from a browser.
    """
    if client_documents.redirect_problem(uri) is not None or not client_documents.is_loopback(uri):
        return False
    parts = urlsplit(uri)
    return parts.path == LOOPBACK_PATH and not parts.query


def with_query(uri, values):
    joiner = "&" if urlsplit(uri).query else "?"
    return uri + joiner + urlencode({name: value for name, value in values.items() if value is not None})


async def read_form(request):
    """An application/x-www-form-urlencoded body as a dict. A repeated or oversized one is invalid_request."""
    raw = await request.body()
    if len(raw) > MAX_FORM:
        raise OAuthError("invalid_request", "the request body is too large")
    try:
        parsed = parse_qs(raw.decode("utf-8"), keep_blank_values=True, strict_parsing=False)
    except UnicodeDecodeError:
        raise OAuthError("invalid_request", "the body must be UTF-8") from None
    repeated = sorted(name for name, values in parsed.items() if len(values) > 1)
    if repeated:
        raise OAuthError("invalid_request", f"{', '.join(repeated)} may appear only once")
    return {name: values[0] for name, values in parsed.items()}


def _day(stamp_text):
    moment = auth.parse_time(stamp_text)
    return f"{moment.day} {moment:%B %Y}"


def basic_credentials(header):
    """(client_id, secret) from Authorization: Basic (RFC 6749 2.3.1), or None without one. Raises OAuthError."""
    if not header:
        return None
    kind, _, value = header.strip().partition(" ")
    if kind.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(value.strip(), validate=True).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise OAuthError("invalid_client", "the Basic credentials can't be read", status=401) from None
    client_id, colon, secret = decoded.partition(":")
    if not colon:
        raise OAuthError("invalid_client", "the Basic credentials can't be read", status=401)
    return unquote_plus(client_id), unquote_plus(secret)


def refusal(client, current):
    """Why this client can't sign in now, or None: blocked, or not allowed under mcp_clients = allowed."""
    if client.status == "blocked":
        return f"{client.name} is blocked on this server"
    if current["mcp_clients"] == "allowed" and client.status != "allowed":
        return f"this server takes only apps an admin allowed, and {client.name} isn't one yet"
    return None


def _oauth_answer(error):
    headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
    if error.status == 401:
        headers["WWW-Authenticate"] = 'Basic realm="agent-memory"'
    return JSONResponse({"error": error.error, "error_description": str(error)}, status_code=error.status, headers=headers)


def routes(settings, store, provider, documents=None):
    """The /oauth and metadata routes for this server's settings, store and oidc.Provider.

    documents: the client_documents.Documents that fetches MCP clients'
    metadata documents (tests pass one with their own resolve and connect).
    """
    issuer = settings.public_url
    whole_server = settings.public_url
    mcp_resource = whole_server + MCP_PATH
    documents = documents or client_documents.Documents()
    own_host = urlsplit(issuer).hostname

    def resource_of(client_id, value):
        """The CLI may ask only for the whole server, an MCP client only for /mcp. None for anything else."""
        allowed = whole_server if client_id == CLI_CLIENT else mcp_resource
        if value is None:
            return allowed
        return allowed if value.rstrip("/") == allowed else None

    def redirect_ok(uri):
        return uri == issuer + CODE_PATH or is_loopback_redirect(uri)

    def on_this_server(uri):
        parts = urlsplit(uri)
        return parts.scheme in ("http", "https") and parts.hostname == own_host

    async def lookup(client_id, record=False, request=None):
        """An MCP client's Client: from its metadata document, or registered here. Raises DocumentError.

        record: remember a metadata document client the first time it asks
        (and its current name), so an admin can allow or block it.
        request: whose address counts against the document fetches' PER_CALLER.
        """
        if is_client_id_url(client_id):
            caller = request.client.host if request is not None and request.client is not None else None
            document = await run_in_threadpool(documents.get, client_id, caller)
            row = await run_in_threadpool(clients.get, store, client_id)
            if record and (row is None or row["name"] != document.name or row["redirect_uris"] != document.redirect_uris):
                await run_in_threadpool(clients.seen, store, document)
            return clients.from_document(document, row)
        row = await run_in_threadpool(clients.get, store, client_id) if isinstance(client_id, str) and client_id else None
        if row is None or row["kind"] == "document":
            raise clients.ClientError("this server doesn't know this client ID")
        return clients.from_row(row)

    def command_of(row):
        """The CLI command a pending sign-in came from."""
        return SETUP_LABEL if row.get("purpose") == "setup" else LOGIN_LABEL

    def back_to_client(redirect_uri, client_state, after_form=False, command=LOGIN_LABEL, **values):
        """The answer to the client: a code, or error and error_description, with state and iss.

        For login --no-browser, this server shows it, so a code never sits in
        a URL and no link can make the paste page show its own text. After
        the consent form, a forward page rather than a redirect. command:
        what the paste page names, agent-memory login or setup-token.
        """
        if redirect_uri == issuer + CODE_PATH:
            return paste_page(values, client_state, command)
        url = with_query(redirect_uri, {**values, "state": client_state, "iss": issuer})
        if after_form:
            return pages.forward(url, note="Going back to the app that asked you to sign in.")
        return pages.redirect(url)

    def paste_page(values, client_state, command):
        if values.get("error"):
            return pages.page(
                "The sign-in didn't finish",
                f"<p>{pages.escape(values.get('error_description') or values['error'])}</p>"
                f"<p>Run {pages.escape(command)} --no-browser again.</p>",
                status=400,
            )
        pasted = f"{values['code']}#{client_state}" if client_state else values["code"]
        body = (
            f"<p>Paste this into the terminal where you just ran <code>{pages.escape(command)}</code>, "
            "and nowhere else. It works once, for five minutes.</p>"
            f"<p class=\"code\">{pages.escape(pasted)}</p>"
            f"<p class=\"note\">If you didn't just run {pages.escape(command)}, close this page: someone may be "
            "trying to sign in as you.</p>"
        )
        return pages.page("Your sign-in code", body)

    def no_redirect(title, message, status=400):
        return pages.page(title, f"<p>{pages.escape(message)}</p>", status=status)

    def refuse(row, error, description, after_form=False):
        """A sign-in that ends in an error: back to the client, or for the panel, a page here.

        The panel's own error isn't put in its URL, so no link can make the
        panel show text of someone else's choosing.
        """
        if row["client_id"] == PANEL_CLIENT:
            # The panel's or the account page's own address, which this server set.
            path = urlsplit(row["redirect_uri"]).path
            place = "the admin panel" if path.startswith("/admin") else "your account"
            body = f'<p>{pages.escape(description)}</p><p><a href="{pages.escape(path)}">Back to {place}</a></p>'
            return pages.page(f"Can't sign in to {place}", body, status=403)
        return back_to_client(
            row["redirect_uri"],
            row["client_state"],
            after_form=after_form,
            command=command_of(row),
            error=error,
            error_description=description,
        )

    async def signed_in(request):
        """The Member behind this browser's session when its provider sign-in is fresh and they are active."""
        session = await run_in_threadpool(browser_session.find, store, request.cookies.get(SESSION_COOKIE))
        if session is None or not session["fresh"]:
            return None
        member = await run_in_threadpool(members.member_by_person, store, session["person"])
        return member if member is not None and member.status == "active" else None

    async def complete(row, member, new_session, after_form=False, approved=False, lifetime=None):
        """The end of a sign-in: the code back to the client, or the panel. A new provider sign-in starts a session.

        after_form: it answers a form, so a client outside this server gets a
        forward page, not a redirect. For an MCP client, the person needs a
        grant, or to have approved just now (approved, or the row's
        approved_for: them, or "" for whoever signed in); else the consent
        page is shown to them first. lifetime: the one chosen on the page
        shown after the sign-in.
        """
        remember = False
        if row["client_id"] == PANEL_CLIENT:
            response = pages.redirect(row["redirect_uri"])
        else:
            if row["client_id"] != CLI_CLIENT:
                try:
                    client = await lookup(row["client_id"])
                except DocumentError as error:
                    return refuse(row, "access_denied", f"this app can't be used here: {error}", after_form)
                refused = refusal(client, await run_in_threadpool(members.settings, store))
                if refused:
                    return refuse(row, "access_denied", refused, after_form)
                if approved or row.get("approved_for") in ("", member.person):
                    await run_in_threadpool(
                        grants.approve, store, member.person, client, row["redirect_uri"], lifetime or row["lifetime"]
                    )
                    remember = True
                else:
                    grant = await run_in_threadpool(
                        grants.find, store, member.person, row["client_id"], row["redirect_uri"], client.fingerprint
                    )
                    if grant is None:
                        value = await run_in_threadpool(oauth_store.ask_after, store, row["id"], member.person)
                        current = (await run_in_threadpool(members.settings, store))["default_lifetime"]
                        response = consent_page(client, row["redirect_uri"], row["id"], value, member.person, current, after=True)
                        return await with_session(response, member, new_session)
            scopes = tuple(scope for scope in row["scopes"] if scope in member.scopes)
            if not scopes:
                return refuse(row, "access_denied", f"a {member.role} can't {' or '.join(row['scopes'])}", after_form)
            code = await run_in_threadpool(oauth_store.issue_code, store, row, member.person, scopes)
            response = back_to_client(
                row["redirect_uri"], row["client_state"], after_form=after_form, command=command_of(row), code=code
            )
        if remember:
            value = await run_in_threadpool(grants.new_cookie, store, member.person)
            pages.set_cookie(response, CONSENT_COOKIE, value, grants.COOKIE_FOR)
        return await with_session(response, member, new_session)

    async def with_session(response, member, new_session):
        if new_session:
            value = await run_in_threadpool(browser_session.create, store, member.person)
            pages.set_cookie(response, SESSION_COOKIE, value, browser_session.SESSION_FOR)
        return response

    def consent_page(client, redirect_uri, pending_id, value, person, default_lifetime, after=False):
        """Asks the person to allow an MCP client, once for this client and redirect URI, and for how long."""
        who = person or "the person who signs in next"
        if client.kind == "document":
            where = (
                f"<p>The app is at <strong>{pages.escape(client.host)}</strong>: "
                f"<code>{pages.escape(client.client_id)}</code></p>"
            )
        elif client.kind == "registered":
            where = f"<p>An owner registered this app on this server, as <code>{pages.escape(client.client_id)}</code>.</p>"
        else:
            where = (
                f"<p>This app registered itself on this server, as <code>{pages.escape(client.client_id)}</code>. "
                "Nobody here vouches for its name.</p>"
            )
        choices = LIFETIMES if any(value == default_lifetime for value, _ in LIFETIMES) else (
            (default_lifetime, default_lifetime),
            *LIFETIMES,
        )
        options = "".join(
            f'<option value="{pages.escape(choice)}"{" selected" if choice == default_lifetime else ""}>{pages.escape(label)}</option>'
            for choice, label in choices
        )
        body = (
            f"<p><strong>{pages.escape(client.name)}</strong> asks to <strong>read the memories on this server</strong> "
            f"as {pages.escape(who)}.</p>"
            + where
            + f"<p>When you allow it, this server sends you on to <code>{pages.escape(redirect_uri)}</code></p>"
            + (
                "<p class=\"notice\">That address is on this computer, so the app runs here. "
                "Allow it only if you just started it.</p>"
                if client_documents.is_loopback(redirect_uri)
                else ""
            )
            + "<p class=\"note\">It can read every memory you can read here. You're asked once for this app and "
            "address; a change to the app's name or addresses asks again.</p>"
            "<p class=\"note\">If you didn't just connect an app to agent-memory, close this page.</p>"
            "<form method=\"post\" action=\"/oauth/consent\">"
            f"<p><label>Keep it connected for <select name=\"lifetime\">{options}</select></label></p>"
            f"<input type=\"hidden\" name=\"pending\" value=\"{pages.escape(pending_id)}\">"
            f"<input type=\"hidden\" name=\"value\" value=\"{pages.escape(value)}\">"
            + ("<input type=\"hidden\" name=\"step\" value=\"after\">" if after else "")
            + "<button class=\"primary\" name=\"action\" value=\"allow\">Allow</button>"
            + (
                "<button name=\"action\" value=\"another\">Use another account</button>"
                if person is not None and not after
                else ""
            )
            + "<button name=\"action\" value=\"cancel\">Cancel</button>"
            "</form>"
        )
        return pages.page(f"Allow {client.name}?", body)

    def provider_scopes(configuration, current):
        offered = configuration.get("scopes_supported")
        if current["groups_claim"] and isinstance(offered, list) and GROUPS_SCOPE in offered:
            return f"{PROVIDER_SCOPES} {GROUPS_SCOPE}"
        return PROVIDER_SCOPES

    def provider_url(configuration, row, state, scopes):
        return with_query(
            configuration["authorization_endpoint"],
            {
                "response_type": "code",
                "client_id": provider.client_id,
                "redirect_uri": issuer + CALLBACK_PATH,
                "scope": scopes,
                "state": state,
                "nonce": row["nonce"],
                "code_challenge": challenge_of(row["verifier"]),
                "code_challenge_method": "S256",
            },
        )

    async def to_provider(row, state, cookie, after_form):
        """On to the provider's sign-in, with __Host-am_signin: a forward page after a form, else a redirect."""
        try:
            configuration = await run_in_threadpool(provider.configuration)
        except oidc.ProviderError as error:
            log.warning("sign-in: %s", error)
            return refuse(row, "temporarily_unavailable", "the sign-in provider can't be reached", after_form=after_form)
        current = await run_in_threadpool(members.settings, store)
        target = provider_url(configuration, row, state, provider_scopes(configuration, current))
        response = pages.forward(target) if after_form else pages.redirect(target)
        pages.set_cookie(response, SIGNIN_COOKIE, cookie, oauth_store.PENDING_FOR)
        return response

    async def authorize(request):
        params = request.query_params
        if any(len(params.getlist(name)) > 1 for name in _ONE_OF_EACH):
            return no_redirect("This sign-in can't start", "A parameter appears more than once.")
        client_id = params.get("client_id")
        client = None
        current = await run_in_threadpool(members.settings, store)
        if client_id != CLI_CLIENT:
            try:
                client = await lookup(client_id, record=True, request=request)
            except DocumentError as error:
                if not is_client_id_url(client_id):
                    return no_redirect("Unknown app", "This server doesn't know the app that sent you here.")
                return no_redirect("This app can't sign in here", f"Its client ID, {client_id}, can't be used: {error}.")
            refused = refusal(client, current)
            if refused:
                note = f" Its client ID is {client.client_id}." if client.status != "blocked" else ""
                return no_redirect("This app can't sign in here", f"{refused[0].upper()}{refused[1:]}.{note}", status=403)
        redirect_uri = params.get("redirect_uri")
        if client is None:
            if not redirect_uri or len(redirect_uri) > MAX_REDIRECT or not redirect_ok(redirect_uri):
                return no_redirect("This sign-in can't start", "Its redirect address isn't one agent-memory login uses.")
        elif not redirect_uri or not redirect_registered(redirect_uri, client.redirect_uris):
            return no_redirect("This sign-in can't start", "Its redirect address isn't one the app registered.")
        elif on_this_server(redirect_uri):
            return no_redirect("This sign-in can't start", "An app's redirect address can't be on this server.")
        client_state = params.get("state")
        if client_state is not None and len(client_state) > MAX_STATE:
            return no_redirect("This sign-in can't start", f"Its state is longer than {MAX_STATE} characters.")

        def fail(error, description):
            return back_to_client(redirect_uri, client_state, error=error, error_description=description)

        if params.get("response_type") != "code":
            return fail("unsupported_response_type", "only response_type=code is supported")
        challenge = params.get("code_challenge") or ""
        if params.get("code_challenge_method") != "S256" or not _CHALLENGE.fullmatch(challenge):
            return fail("invalid_request", "PKCE with code_challenge_method=S256 is required")
        resource = resource_of(client_id, params.get("resource"))
        if resource is None:
            if client is None:
                return fail("invalid_target", f"agent-memory-cli may ask only for {whole_server}")
            return fail("invalid_target", f"an MCP client may ask only for {mcp_resource}")
        if client is None:
            requested = tuple(dict.fromkeys((params.get("scope") or " ".join(CLI_SCOPES)).split()))
            if not requested or set(requested) - set(CLI_SCOPES):
                return fail("invalid_scope", "agent-memory-cli may ask for read and write")
            purpose = params.get("purpose") or "login"
            if purpose not in PURPOSES:
                return fail("invalid_request", "purpose is login or setup")
            default = SETUP_LIFETIME if purpose == "setup" else current["default_lifetime"]
            lifetime = (params.get("lifetime") or default).strip().lower()
        else:
            # An MCP client reads: whatever it asks for, it gets read (RFC 6749 3.3).
            requested = MCP_SCOPES
            lifetime = current["default_lifetime"]
        try:
            ends = auth.expires_after(auth.parse_lifetime(lifetime))
        except ValueError as error:
            return fail("invalid_request", str(error))
        try:
            await run_in_threadpool(provider.configuration)
        except oidc.ProviderError as error:
            log.warning("sign-in: %s", error)
            return fail("temporarily_unavailable", "the sign-in provider can't be reached")
        if client is not None:
            return await authorize_mcp(request, client, redirect_uri, client_state, challenge, resource, lifetime)
        pending_id, value = await run_in_threadpool(
            oauth_store.start, store, CLI_CLIENT, redirect_uri, client_state, challenge, resource, requested, lifetime, purpose
        )
        command = SETUP_LABEL if purpose == "setup" else LOGIN_LABEL
        what = " and ".join(requested)
        member = await signed_in(request)
        who = member.person if member is not None else "the person who signs in next"
        until = f"until {_day(ends)}" if ends else "with no end date"
        if redirect_uri == issuer + CODE_PATH:
            handoff = "The next page shows a code to paste into that terminal."
        else:
            handoff = f"It hands the sign-in back to the terminal on this computer (port {urlsplit(redirect_uri).port or 80})."
        body = (
            f"<p><strong>{pages.escape(command)}</strong>, on a terminal, asks to <strong>{pages.escape(what)}</strong> "
            f"the memories on this server as {pages.escape(who)}, {pages.escape(until)}.</p>"
            + ("<p>It prints the token, for CI, and keeps no copy.</p>" if purpose == "setup" else "")
            + f"<p>{pages.escape(handoff)}</p>"
            f"<p class=\"note\">If you didn't just run {pages.escape(command)}, close this page.</p>"
            "<form method=\"post\" action=\"/oauth/consent\">"
            f"<input type=\"hidden\" name=\"pending\" value=\"{pages.escape(pending_id)}\">"
            f"<input type=\"hidden\" name=\"value\" value=\"{pages.escape(value)}\">"
            "<button class=\"primary\" name=\"action\" value=\"continue\">Continue</button>"
            + (
                "<button name=\"action\" value=\"another\">Use another account</button>"
                if member is not None
                else ""
            )
            + "<button name=\"action\" value=\"cancel\">Cancel</button>"
            "</form>"
        )
        return pages.page("Sign in to agent-memory", body)

    async def authorize_mcp(request, client, redirect_uri, client_state, challenge, resource, lifetime):
        """An MCP client's request, checked: a code, the provider, or the consent page.

        With a fresh session whose person holds a grant, the code goes back
        now. Without a fresh session, a grant found through this browser's
        consent cookie goes straight to the provider; the person who signs in
        must hold the grant too, or they get the consent page then. Anything
        else gets the consent page first.
        """

        def start():
            return run_in_threadpool(
                oauth_store.start, store, client.client_id, redirect_uri, client_state, challenge, resource, MCP_SCOPES, lifetime
            )

        member = await signed_in(request)
        if member is not None:
            grant = await run_in_threadpool(
                grants.find, store, member.person, client.client_id, redirect_uri, client.fingerprint
            )
            if grant is not None:
                row = {
                    "client_id": client.client_id,
                    "redirect_uri": redirect_uri,
                    "client_state": client_state,
                    "code_challenge": challenge,
                    "resource": resource,
                    "scopes": MCP_SCOPES,
                    "lifetime": grant["lifetime"],
                }
                return await complete(row, member, new_session=False)
            pending_id, value = await start()
            return consent_page(client, redirect_uri, pending_id, value, member.person, lifetime)
        person = await run_in_threadpool(grants.cookie_person, store, request.cookies.get(CONSENT_COOKIE))
        grant = person and await run_in_threadpool(
            grants.find, store, person, client.client_id, redirect_uri, client.fingerprint
        )
        pending_id, value = await start()
        if not grant:
            return consent_page(client, redirect_uri, pending_id, value, None, lifetime)
        row, state, cookie = await run_in_threadpool(oauth_store.confirm, store, pending_id, value)
        return await to_provider(row, state, cookie, after_form=False)

    async def consent(request):
        if (request.headers.get("origin") or "").lower() != pages.origin(issuer).lower():
            return no_redirect("Refused", "This form can only be sent from this server's own page.", status=403)
        try:
            form = await read_form(request)
        except OAuthError as error:
            return no_redirect("Refused", str(error), status=400)
        pending_id, value, action = form.get("pending"), form.get("value"), form.get("action")
        lifetime = form.get("lifetime")
        if lifetime is not None:
            lifetime = lifetime.strip().lower()
            try:
                auth.parse_lifetime(lifetime)
            except ValueError as error:
                return no_redirect("Refused", str(error), status=400)
        if form.get("step") == "after":
            return await consent_after(pending_id, value, action, lifetime)
        if action == "cancel":
            row = await run_in_threadpool(oauth_store.cancel, store, pending_id, value)
            if row is None:
                return no_redirect("This page has expired", "Run agent-memory login again.", status=403)
            return refuse(row, "access_denied", "the sign-in was cancelled", after_form=True)
        if action not in ("continue", "allow", "another"):
            return no_redirect("Refused", "Choose Continue or Cancel.", status=400)
        # For an MCP client, Allow approves it for the person signed in here, or else for whoever signs in next.
        member = None if action == "another" else await signed_in(request)
        approved_for = None if action == "another" else (member.person if member is not None else "")
        found = await run_in_threadpool(
            oauth_store.confirm, store, pending_id, value, approved_for, lifetime if approved_for is not None else None
        )
        if found is None:
            return no_redirect(
                "This page has expired", "It was already used, or is more than ten minutes old. Start the sign-in again.", status=403
            )
        row, state, cookie = found
        if action == "another":
            # Someone else at this browser: end its session, and go to the provider.
            await run_in_threadpool(browser_session.end, store, request.cookies.get(SESSION_COOKIE))
        if member is not None:
            # A provider sign-in in this browser less than an hour ago: no need to go back.
            row, _ = await run_in_threadpool(oauth_store.finish, store, state, cookie)
            return await complete(row, member, new_session=False, after_form=True)
        return await to_provider(row, state, cookie, after_form=True)

    async def consent_after(pending_id, value, action, lifetime):
        """The consent page shown after the sign-in, to a person with no grant for this MCP client."""
        row = await run_in_threadpool(oauth_store.answer_after, store, pending_id, value)
        if row is None:
            return no_redirect(
                "This page has expired", "It was already used, or is more than ten minutes old. Start the sign-in again.", status=403
            )
        if action == "cancel":
            return refuse(row, "access_denied", "the sign-in was cancelled", after_form=True)
        if action != "allow":
            return no_redirect("Refused", "Choose Allow or Cancel.", status=400)
        member = await run_in_threadpool(members.member_by_person, store, row["person"])
        if member is None or member.status != "active":
            return refuse(row, "access_denied", "this person is not an active member of this server", after_form=True)
        return await complete(row, member, new_session=False, after_form=True, approved=True, lifetime=lifetime)

    def _clear(response):
        pages.clear_cookie(response, SIGNIN_COOKIE)
        return response

    async def callback(request):
        params = request.query_params
        row, reason = await run_in_threadpool(oauth_store.finish, store, params.get("state"), request.cookies.get(SIGNIN_COOKIE))
        if row is None:
            if reason == "cookie":
                return no_redirect(
                    "This sign-in belongs to another browser",
                    "It was started in another browser, or this one dropped its cookie. Run agent-memory login again, "
                    "and finish it in the browser it opens.",
                )
            return no_redirect(
                "This sign-in has expired", "It was already used, or is more than ten minutes old. Run agent-memory login again."
            )

        def fail(error, description):
            return _clear(refuse(row, error, description))

        try:
            configuration = await run_in_threadpool(provider.configuration)
        except oidc.ProviderError as error:
            log.warning("sign-in: %s", error)
            return fail("temporarily_unavailable", "the sign-in provider can't be reached")
        sent_issuer = params.get("iss")
        if sent_issuer is not None and sent_issuer != provider.issuer:
            return fail("access_denied", "the answer came from another issuer")
        if sent_issuer is None and configuration.get("authorization_response_iss_parameter_supported") is True:
            return fail("access_denied", "the provider's answer had no iss")
        if params.get("error"):
            refused = re.sub(r"[^a-z_]", "", params["error"].lower())[:64]
            await run_in_threadpool(members.record, store, "", "signin_refused", "provider", {"error": refused})
            current = await run_in_threadpool(members.settings, store)
            if refused == "invalid_scope" and GROUPS_SCOPE in provider_scopes(configuration, current).split():
                # Keycloak lists every scope of its realm, and refuses one not
                # given to this client. The panel needs a sign-in, so the way
                # out is on the host.
                return fail(
                    "access_denied",
                    "the provider answered invalid_scope, perhaps to the groups scope the server asks for while a "
                    "groups claim is set. Give that scope to the app at the provider, or clear the claim on the host: "
                    "agent-memory-server signin set groups_claim ''",
                )
            return fail("access_denied", f"the provider answered {refused}")
        if not params.get("code"):
            return fail("invalid_request", "the provider sent no code")
        try:
            answer = await run_in_threadpool(
                provider.exchange_code, params["code"], issuer + CALLBACK_PATH, row["verifier"], settings.client_secret()
            )
            claims = await run_in_threadpool(provider.verify_id_token, answer["id_token"], row["nonce"])
            member = await run_in_threadpool(members.admit, store, claims, provider.issuer)
        except oidc.ProviderError as error:
            log.warning("sign-in: %s", error)
            return fail("temporarily_unavailable", "the sign-in provider couldn't finish the sign-in; try again")
        except oidc.InvalidToken as error:
            log.warning("sign-in refused: %s%s", error, error.clock_note)
            await run_in_threadpool(members.record, store, "", "signin_refused", error.reason, {"message": str(error)})
            return fail("access_denied", str(error))
        except members.Refused as refused:
            return fail("access_denied", str(refused))
        except OSError as error:
            log.error("sign-in: can't read the client secret file: %s", error)
            return fail("server_error", "the server can't read its client secret")
        return _clear(await complete(row, member, new_session=True))

    async def code_page(request):
        # The code is shown by the page that ends the sign-in, never read from this URL.
        return no_redirect("No code here", "Run agent-memory login --no-browser: the sign-in it opens shows the code.")

    async def token(request):
        try:
            form = await read_form(request)
            client = await client_of(form, request)
            if form.get("grant_type") == "authorization_code":
                answer = await code_grant(form, client)
            elif form.get("grant_type") == "refresh_token" and client is not None:
                answer = await refresh_grant(form, client)
            elif form.get("grant_type") == JWT_BEARER and settings.ema_on:
                answer = await assertion_grant(form, client)
            else:
                raise OAuthError("unsupported_grant_type", "grant_type is authorization_code, or refresh_token for an MCP client")
        except OAuthError as error:
            return _oauth_answer(error)
        return JSONResponse(answer, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    async def code_grant(form, client):
        """A code and its verifier, for a token; for an MCP client, a refresh token too."""
        row, reason = await run_in_threadpool(oauth_store.redeem, store, form.get("code"), form.get("code_verifier"))
        if reason == "reused":
            if row.get("token_id"):
                await run_in_threadpool(store.revoke_token, row["token_id"], "oauth")
            raise OAuthError("invalid_grant", "this code was already used, so the token it gave is revoked")
        if reason == "verifier":
            raise OAuthError("invalid_grant", "the code_verifier doesn't match the code_challenge")
        if row is None or reason:
            raise OAuthError("invalid_grant", "the code is unknown or has expired")
        if row["client_id"] != form["client_id"]:
            raise OAuthError("invalid_grant", "the code was issued to another client")
        if form.get("redirect_uri") != row["redirect_uri"]:
            raise OAuthError("invalid_grant", "redirect_uri differs from the authorization request's")
        if "resource" in form and resource_of(form["client_id"], form["resource"]) != row["resource"]:
            raise OAuthError("invalid_target", "resource differs from the authorization request's")
        member = await active_member(row["person"])
        scopes = tuple(scope for scope in row["scopes"] if scope in member.scopes)
        if not scopes:
            raise OAuthError("invalid_grant", f"a {member.role} can't {' or '.join(row['scopes'])}")
        org = await server_org()
        grant = family_ends = None
        if client is None:
            expires_at = auth.expires_after(auth.parse_lifetime(row["lifetime"]))
            if row.get("purpose") == "setup":
                label, resource, source = SETUP_LABEL, "/", "setup"
            else:
                label, resource, source = LOGIN_LABEL, "/", "signin"
        else:
            grant = await run_in_threadpool(
                grants.find, store, member.person, client.client_id, row["redirect_uri"], client.fingerprint
            )
            if grant is None:
                raise OAuthError("invalid_grant", "the approval for this app was withdrawn, or the app changed")
            family_ends = auth.expires_after(auth.parse_lifetime(grant["lifetime"]))
            expires_at = access_ends(family_ends)
            label, resource, source = client_label(client), MCP_PATH, "oauth"
        token_id, secret = await run_in_threadpool(
            lambda: store.create_token(
                member.person,
                org,
                member.team,
                scopes,
                allowed_teams=member.other_teams,
                label=label,
                expires_at=expires_at,
                resource=resource,
                source=source,
            )
        )
        if await run_in_threadpool(oauth_store.code_issued, store, row["hash"], token_id):
            # Presented again while this token was being made.
            await run_in_threadpool(store.revoke_token, token_id, "oauth")
            raise OAuthError("invalid_grant", "this code was already used, so the token it gave is revoked")
        answer = {"access_token": secret, "token_type": "Bearer", "scope": " ".join(scopes)}
        if client is None:
            # agent-memory login keeps these in servers.toml.
            answer.update(
                token_id=token_id, person=member.person, org=org, team=member.team, role=member.role, expires_at=expires_at
            )
        else:
            issued, why = await run_in_threadpool(grants.issue, store, grant, token_id, client.client_id, scopes, family_ends)
            if issued is None:
                raise OAuthError("invalid_grant", ENDED_MEANWHILE[why])
            await run_in_threadpool(clients.used, store, client.client_id)
            answer["refresh_token"] = issued[0]
        return with_expiry(answer, expires_at)

    async def refresh_grant(form, client):
        """A refresh token, rotated within its family, for a new one-hour access token.

        It checks again that the person is an active member, the client isn't
        blocked (client_of), and the grant hasn't been withdrawn.
        """
        if "resource" in form and resource_of(client.client_id, form["resource"]) is None:
            raise OAuthError("invalid_target", f"an MCP client may ask only for {mcp_resource}")
        asked = tuple(dict.fromkeys((form.get("scope") or " ".join(MCP_SCOPES)).split()))
        if set(asked) - set(MCP_SCOPES):
            raise OAuthError("invalid_scope", "an MCP client's refresh token is for read only")
        row, reason = await run_in_threadpool(grants.check_refresh, store, form.get("refresh_token"), client.client_id)
        if reason == "reused":
            raise OAuthError("invalid_grant", "this refresh token was already used, so its sign-in is revoked")
        if reason == "ended":
            raise OAuthError("invalid_grant", "this sign-in has ended; sign in again")
        if row is None or reason:
            raise OAuthError("invalid_grant", "the refresh token is unknown or revoked")

        async def end(error, description):
            await run_in_threadpool(grants.end_family, store, row["family"])
            raise OAuthError(error, description)

        grant = await run_in_threadpool(grants.live, store, row["grant_id"])
        if grant is None:
            await end("invalid_grant", "the approval for this app was withdrawn")
        member = await run_in_threadpool(members.member_by_person, store, row["person"])
        if member is None or member.status != "active":
            await end("invalid_grant", "this person is not an active member of this server")
        scopes = tuple(scope for scope in asked if scope in member.scopes)
        if not scopes:
            await end("invalid_grant", f"a {member.role} can't {' or '.join(asked)}")
        org = await server_org()
        expires_at = access_ends(row["ends_at"])
        token_id, secret = await run_in_threadpool(
            lambda: store.create_token(
                member.person,
                org,
                member.team,
                scopes,
                allowed_teams=member.other_teams,
                label=client_label(client),
                expires_at=expires_at,
                resource=MCP_PATH,
                source="oauth",
                audit=False,
            )
        )
        # The token is spent here, with every check made again in the same transaction.
        issued, why = await run_in_threadpool(
            grants.issue, store, grant, token_id, client.client_id, row["scopes"], row["ends_at"], row
        )
        if issued is None:
            raise OAuthError("invalid_grant", ENDED_MEANWHILE[why])
        await run_in_threadpool(clients.used, store, client.client_id)
        return with_expiry(
            {"access_token": secret, "token_type": "Bearer", "scope": " ".join(scopes), "refresh_token": issued[0]}, expires_at
        )

    async def assertion_grant(form, client):
        """Okta zero-touch: an ID-JAG from the organization's provider, for a one-hour read token for /mcp.

        Only a confidential client an owner registered may present one, as
        the MCP SDK requires. The person must have signed in once, so their
        provider account is bound to a member. No refresh token: the client
        asks the provider for a new ID-JAG.
        """
        if client is None or not client.confidential or client.kind != "registered":
            raise OAuthError("unauthorized_client", "the jwt-bearer grant needs a confidential client an owner registered")
        if "resource" in form and resource_of(client.client_id, form["resource"]) is None:
            raise OAuthError("invalid_target", f"an MCP client may ask only for {mcp_resource}")

        async def refuse(reason, description, error="invalid_grant"):
            await run_in_threadpool(
                members.record, store, "", "id_jag_refused", client.client_id, {"reason": reason, "message": description}
            )
            raise OAuthError(error, description)

        try:
            claims = await run_in_threadpool(provider.verify_id_jag, form.get("assertion"), issuer, mcp_resource, client.client_id)
        except oidc.ProviderError as error:
            log.warning("id-jag: %s", error)
            raise OAuthError("temporarily_unavailable", "the sign-in provider can't be reached") from None
        except oidc.InvalidToken as error:
            log.warning("id-jag refused: %s%s", error, error.clock_note)
            await refuse(error.reason, str(error))
        if claims.get("scope") is not None and "read" not in claims["scope"].split():
            await refuse("scope", "the assertion doesn't grant read", error="invalid_scope")
        member, why = await run_in_threadpool(members.member_by_identity, store, provider.issuer, claims["sub"])
        if why == "unbound":
            await refuse("unbound", "this person hasn't signed in to this server yet; sign in once in the browser")
        if why == "retired":
            await refuse("retired", "this provider account was replaced by another; sign in with the new one")
        if member is None or member.status != "active":
            await refuse("not_member", "this person is not an active member of this server")
        org = await server_org()
        expires_at = access_ends(None)
        token_id, secret = await run_in_threadpool(
            lambda: store.create_token(
                member.person,
                org,
                member.team,
                MCP_SCOPES,
                allowed_teams=member.other_teams,
                label=client_label(client),
                expires_at=expires_at,
                resource=MCP_PATH,
                source="oauth",
                # As a refresh adds none: one an hour per person would fill the log.
                audit=False,
            )
        )
        # Kept until the assertion ends, with the leeway it was checked with.
        seen_until = auth.stamp(datetime.fromtimestamp(claims["exp"] + oidc.LEEWAY, timezone.utc))
        try:
            refused = await run_in_threadpool(
                grants.spend_assertion, store, claims["jti"], seen_until, token_id, client.client_id, member.person
            )
        except StoreError:
            # Not linked to its client, so a block couldn't reach it: it goes now.
            with contextlib.suppress(StoreError):
                await run_in_threadpool(store.revoke_token, token_id, "oauth")
            raise
        if refused == "replay":
            await refuse("replay", "this assertion was already used")
        if refused == "client":
            await refuse("client", "this client was blocked or removed", error="unauthorized_client")
        if refused is not None:
            await refuse("revoked", "this person was signed out or removed meanwhile")
        await run_in_threadpool(clients.used, store, client.client_id)
        return with_expiry({"access_token": secret, "token_type": "Bearer", "scope": " ".join(MCP_SCOPES)}, expires_at)

    async def active_member(person):
        member = await run_in_threadpool(members.member_by_person, store, person)
        if member is None or member.status != "active":
            raise OAuthError("invalid_grant", "this person is not an active member of this server")
        return member

    async def server_org():
        org = (await run_in_threadpool(members.settings, store))["org"]
        if not org:
            raise OAuthError("invalid_grant", "this server has no org yet; its owner runs agent-memory-server owner add")
        return org

    def access_ends(family_ends):
        """An MCP access token's end: an hour from now, or its family's end when that comes first."""
        ends = auth.expires_after(ACCESS_FOR)
        return ends if family_ends is None or ends <= family_ends else family_ends

    def client_label(client):
        return auth.clean_label(f"MCP: {client.name}"[: auth.MAX_LABEL])

    def with_expiry(answer, expires_at):
        if expires_at:
            seconds = (auth.parse_time(expires_at) - datetime.now(timezone.utc)).total_seconds()
            answer["expires_in"] = max(0, int(seconds))
        return answer

    async def client_of(form, request):
        """The token or revoke request's client, authenticated: None for agent-memory-cli, else its Client.

        A confidential client sends its secret with client_secret_basic or
        client_secret_post; a public client sends none. A blocked client, or
        one not allowed under mcp_clients = allowed, is refused. Raises OAuthError.
        """
        client_id, secret = form.get("client_id"), form.get("client_secret")
        basic = basic_credentials(request.headers.get("authorization"))
        if basic is not None:
            if secret is not None or (client_id is not None and client_id != basic[0]):
                raise OAuthError("invalid_request", "send the client's credentials one way only")
            client_id, secret = basic
            form["client_id"] = client_id
        if client_id == CLI_CLIENT:
            client = None
        else:
            try:
                client = await lookup(client_id, request=request)
            except DocumentError as error:
                raise OAuthError("invalid_client", f"this client can't be used here: {error}", status=401) from None
            refused = refusal(client, await run_in_threadpool(members.settings, store))
            if refused:
                raise OAuthError("invalid_client", refused, status=401)
        if client is not None and client.confidential:
            row = await run_in_threadpool(clients.get, store, client.client_id)
            if not clients.secret_ok(row, secret):
                raise OAuthError("invalid_client", "the client secret is missing or wrong", status=401)
        elif secret:
            raise OAuthError("invalid_client", f"{client_id} is a public client and has no secret", status=401)
        return client

    async def revoke(request):
        """RFC 7009. A token issued to a client is revoked only by that client, authenticated if it is confidential."""
        try:
            form = await read_form(request)
            named = form.get("client_id") is not None or request.headers.get("authorization")
            client = await client_of(form, request) if named else None
            asking = (CLI_CLIENT if client is None else client.client_id) if named else None
            if not form.get("token"):
                raise OAuthError("invalid_request", "send the token to revoke")
            refresh = await run_in_threadpool(grants.refresh_of, store, form["token"])
            row = None if refresh else await run_in_threadpool(lambda: store.token_for_secret(form["token"], include_expired=True))
            owner = refresh["client_id"] if refresh else None
            if row is not None:
                owner = await run_in_threadpool(grants.client_of_token, store, row["id"])
            if owner is not None:
                if asking is not None and asking != owner:
                    raise OAuthError("invalid_client", "this token was issued to another client", status=401)
                registered = await run_in_threadpool(clients.get, store, owner)
                if registered is not None and registered.get("secret_hash") and asking != owner:
                    raise OAuthError("invalid_client", "this token's client is confidential: authenticate as it", status=401)
        except OAuthError as error:
            return _oauth_answer(error)
        if refresh is not None:
            # A refresh token: its whole family ends, and the access tokens it gave.
            await run_in_threadpool(grants.end_family, store, refresh["family"])
        if row is not None:
            await run_in_threadpool(store.revoke_token, row["id"], row["person"])
        # RFC 7009: the same answer whether or not the token was known.
        return Response(status_code=200, headers={"Cache-Control": "no-store"})

    async def server_metadata(request):
        methods = ["none", "client_secret_basic", "client_secret_post"]
        found = {
            "issuer": issuer,
            "authorization_endpoint": issuer + "/oauth/authorize",
            "token_endpoint": issuer + "/oauth/token",
            "revocation_endpoint": issuer + "/oauth/revoke",
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": methods,
            "revocation_endpoint_auth_methods_supported": methods,
            "scopes_supported": list(CLI_SCOPES),
            "authorization_response_iss_parameter_supported": True,
            "client_id_metadata_document_supported": True,
        }
        if (await run_in_threadpool(members.settings, store))["registration"] == "on":
            found["registration_endpoint"] = issuer + "/oauth/register"
        if settings.ema_on:
            found["grant_types_supported"].append(JWT_BEARER)
            found["authorization_grant_profiles_supported"] = [ID_JAG_PROFILE]
        return JSONResponse(found)

    registrations = deque()

    async def register(request):
        """RFC 7591, when an owner turned it on: a public client registers itself."""
        headers = {"Cache-Control": "no-store"}
        if (await run_in_threadpool(members.settings, store))["registration"] != "on":
            return JSONResponse(
                {"error": "access_denied", "error_description": "dynamic registration is off on this server"},
                status_code=403,
                headers=headers,
            )
        now = monotonic()
        while registrations and registrations[0] <= now - 60:
            registrations.popleft()
        if len(registrations) >= REGISTER_PER_MINUTE:
            return JSONResponse(
                {"error": "temporarily_unavailable", "error_description": "too many registrations; try again in a minute"},
                status_code=429,
                headers={**headers, "Retry-After": "60"},
            )
        registrations.append(now)
        raw = await request.body()
        try:
            if len(raw) > MAX_REGISTRATION:
                raise clients.ClientError("the registration is too large")
            try:
                metadata = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise clients.ClientError("send the client's metadata as JSON") from None
            answer = await run_in_threadpool(clients.register_dynamic, store, metadata, own_host)
        except clients.ClientError as error:
            kind = "invalid_redirect_uri" if isinstance(error, clients.RedirectError) else "invalid_client_metadata"
            return JSONResponse({"error": kind, "error_description": str(error)}, status_code=400, headers=headers)
        return JSONResponse(answer, status_code=201, headers=headers)

    async def resource_metadata(request):
        return JSONResponse(
            {
                "resource": whole_server,
                "authorization_servers": [issuer],
                "scopes_supported": list(CLI_SCOPES),
                "bearer_methods_supported": ["header"],
                "resource_name": "agent-memory",
            }
        )

    async def mcp_resource_metadata(request):
        return JSONResponse(
            {
                "resource": mcp_resource,
                "authorization_servers": [issuer],
                "scopes_supported": list(MCP_SCOPES),
                "bearer_methods_supported": ["header"],
                "resource_name": "agent-memory MCP",
            }
        )

    async def style(request):
        return Response(pages.STYLE, media_type="text/css", headers={"Cache-Control": "max-age=3600"})

    return [
        Route("/.well-known/oauth-authorization-server", server_metadata, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource", resource_metadata, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource" + MCP_PATH, mcp_resource_metadata, methods=["GET"]),
        Route("/oauth/authorize", authorize, methods=["GET"]),
        Route("/oauth/consent", consent, methods=["POST"]),
        Route(CALLBACK_PATH, callback, methods=["GET"]),
        Route(CODE_PATH, code_page, methods=["GET"]),
        Route("/oauth/token", token, methods=["POST"]),
        Route("/oauth/revoke", revoke, methods=["POST"]),
        Route("/oauth/register", register, methods=["POST"]),
        Route(pages.STYLE_PATH, style, methods=["GET"]),
    ]

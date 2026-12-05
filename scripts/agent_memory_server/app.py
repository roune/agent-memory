"""The HTTP app: /v1 routes for the CLI, behind the browser rules. Needs the server extra.

With auth on (the default), every route but /v1/health needs a bearer token
with the route's scope, and a write takes its person from the token (auth.py).
With AGENT_MEMORY_AUTH=off (local compose only), every caller has every scope
and identity comes from the request body. Either way, the browser rules keep
web pages on this machine out:

- a Host not in AGENT_MEMORY_ALLOWED_HOSTS gets 421 (DNS rebinding)
- an Origin not in AGENT_MEMORY_ALLOWED_ORIGINS gets 403 (any web page)
- a POST, PUT or PATCH without Content-Type: application/json gets 415
  (a cross-site form or text/plain POST needs no preflight; this one would).
  With sign-in on, the OAuth token and revoke endpoints and the metadata
  documents take any Origin, since they use no cookie, and /oauth/token,
  /oauth/revoke and /oauth/consent take form posts. /oauth/consent checks
  its own Origin and one-time value (oauth.py). Those any-Origin paths
  answer a CORS preflight and send Access-Control-Allow-Origin: *, so a
  browser-based MCP client can sign in; /mcp still needs a listed Origin.
  DELETE is left out: it has no body here (an MCP client ends its session
  with one, often without a Content-Type), and a browser preflights it.

They wrap the whole app, /mcp included, and transport_security() passes the
same hosts and origins to the MCP SDK as well.

/mcp is the MCP SDK's streamable HTTP transport with the read-only tools in
mcp_tools.py. It needs the read scope, checked on every request before the
SDK sees it. With sign-in on, its 401 names the protected resource metadata
(RFC 9728), so an MCP client can find where to sign in. Sessions are the SDK's, kept in memory: after a restart a client
gets 404 for its old session and starts a new one.
"""

import asyncio
import contextlib
import json
import logging

from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.routing import Route

from store_core import StoreError

from agent_memory_server import auth, mcp_tools, members, package_version, rules

log = logging.getLogger("agent_memory_server")

# Methods with a body. A cross-site DELETE always needs a preflight, which the server never answers.
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH"})


def transport_security(settings):
    """The MCP SDK's own Host and Origin checks, for /mcp. The SDK turns them on by
    itself only when it binds a loopback host, and the server binds 0.0.0.0."""
    from mcp.server.transport_security import TransportSecuritySettings

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(settings.allowed_hosts),
        allowed_origins=list(settings.allowed_origins),
    )


def mcp_user(who):
    """The caller as the SDK's AuthenticatedUser, keyed on the token id (never the secret)."""
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
    from mcp.server.auth.provider import AccessToken

    return AuthenticatedUser(AccessToken(token=who.token_id, client_id=who.token_id, scopes=list(who.scopes)))


CORS_HEADERS = [
    (b"access-control-allow-origin", b"*"),
    (b"access-control-allow-methods", b"GET, POST"),
    (b"access-control-allow-headers", b"Content-Type, MCP-Protocol-Version"),
    (b"access-control-max-age", b"86400"),
]


async def _preflight(send):
    await send({"type": "http.response.start", "status": 204, "headers": [*CORS_HEADERS, (b"content-length", b"0")]})
    await send({"type": "http.response.body", "body": b""})


def _with_cors(send):
    """send, adding Access-Control-Allow-Origin: * to the response."""

    async def sending(message):
        if message["type"] == "http.response.start":
            message = {**message, "headers": [*message.get("headers", []), (b"access-control-allow-origin", b"*")]}
        await send(message)

    return sending


async def _refuse(send, status, message):
    body = json.dumps({"error": message}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": body})


class BrowserRules:
    """ASGI middleware: Host, Origin, then Content-Type, on every HTTP request."""

    def __init__(self, app, allowed_hosts, allowed_origins, any_origin_paths=(), form_paths=()):
        self.app = app
        self.allowed_hosts = frozenset(host.lower() for host in allowed_hosts)
        self.allowed_origins = frozenset(origin.lower() for origin in allowed_origins)
        self.any_origin_paths = frozenset(any_origin_paths)
        self.form_paths = frozenset(form_paths)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        host = headers.get("host", "").lower()
        if host not in self.allowed_hosts:
            log.warning("refused Host %r", host)
            return await _refuse(send, 421, f"unknown Host {host!r}; see AGENT_MEMORY_ALLOWED_HOSTS")
        origin = headers.get("origin")
        path = scope.get("path", "")
        if path in self.any_origin_paths:
            # No cookie is used here, so any web page may call these, and read the answer.
            if scope["method"] == "OPTIONS":
                return await _preflight(send)
            send = _with_cors(send)
        elif origin is not None and origin.lower() not in self.allowed_origins:
            log.warning("refused Origin %r", origin)
            return await _refuse(send, 403, "requests from web pages are refused")
        if scope["method"] in WRITE_METHODS:
            kind = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if path in self.form_paths:
                if kind != "application/x-www-form-urlencoded":
                    return await _refuse(send, 415, "send Content-Type: application/x-www-form-urlencoded")
            elif kind != "application/json":
                return await _refuse(send, 415, "send Content-Type: application/json")
        return await self.app(scope, receive, send)


class ASGIEndpoint:
    """Marks an ASGI callable for Route, which treats a plain function as a request handler."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)


class BadRequest(Exception):
    pass


async def _body(request):
    raw = await request.body()
    try:
        return json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise BadRequest("the body must be JSON") from None


def create_app(settings, store, embedding, retry_seconds=None, provider=None, documents=None):
    """The ASGI app. retry_seconds=None uses settings.retry_seconds; 0 turns the retry loop off.

    With sign-in on, provider is the oidc.Provider (tests pass a fake's);
    None makes one from the settings. documents fetches MCP clients'
    metadata documents (client_documents.Documents; tests pass their own).
    """
    retry = settings.retry_seconds if retry_seconds is None else retry_seconds

    async def caller(request, scope):
        """Who is calling. Raises AuthError: 401 without a valid token, 403 without the scope.

        A valid token is known, not revoked (nor its parent), not expired (nor
        its parent: code expired), and used on its resource (code resource).
        A token from sign-in also needs its person to be an active member
        (code removed), and takes the member's role and team as they are now.
        """
        if settings.auth_off:
            return auth.Caller.local()
        secret = auth.bearer(request.headers.get("authorization"))
        if secret is None:
            raise auth.AuthError(401, "send Authorization: Bearer <token>")
        row = await run_in_threadpool(lambda: store.token_for_secret(secret, include_expired=True))
        if row is None:
            raise auth.AuthError(401, "unknown or revoked token", code="invalid")
        auth.check_live(row)
        auth.check_resource(row, request.url.path)
        found = members.live_caller(auth.Caller.from_row(row), row)
        if scope:
            found.require(scope)
        if auth.needs_touch(row.get("last_used_at")):
            try:
                await run_in_threadpool(store.token_used, row["id"])
            except StoreError as error:
                # Last use is a hint; a busy or full disk mustn't fail the request.
                log.warning("%s", error)
        return found

    async def embed_now():
        return await run_in_threadpool(embedding.embed_pending)

    async def retry_loop():
        while True:
            try:
                await embed_now()
            except Exception:  # embed_pending doesn't raise; keep the loop alive if it ever does
                log.exception("embed retry failed")
            await asyncio.sleep(retry)

    mcp_server = mcp_tools.build_server(store, embedding, fts_fallback=settings.fts_fallback)
    # Builds the SDK's session manager. Its own Starlette app is not used: /mcp
    # is a route of this app, so there is one path, one lifespan, and the auth
    # check below runs first.
    mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        transport_security=transport_security(settings),
    )
    sessions = mcp_server.session_manager

    async def mcp_endpoint(scope, receive, send):
        who = await caller(Request(scope, receive), "read")
        if who.auth:
            # The SDK ties a session to the user that opened it, and answers 404
            # to any other. Without this every session's owner is None, so any
            # read token holding a session id could use or end it.
            scope = {**scope, "user": mcp_user(who)}
        await sessions.handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(retry_loop()) if retry else None
        try:
            async with sessions.run():
                yield
        finally:
            # The retry task may be inside an embed in a threadpool thread, which
            # cancel() can't interrupt; stop() ends it after its current batch.
            embedding.stop()
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            embedding.qdrant.close()
            store.close()

    async def health(request):
        qdrant_ready = await run_in_threadpool(embedding.qdrant.ready)
        memories = await run_in_threadpool(store.count_memories)
        pending = await run_in_threadpool(store.count_pending, embedding.collection)
        return JSONResponse(
            {
                "status": "ok",
                "version": package_version(),
                "auth": "off" if settings.auth_off else "on",
                "signin": settings.signin_on,
                "public_url": settings.public_url or None,
                "qdrant": {"ready": qdrant_ready},
                "embedder": embedding.status(),
                "memories": memories,
                "pending": pending,
            }
        )

    async def whoami(request):
        who = await caller(request, None)
        return JSONResponse({**who.describe(), "embedder": embedding.status()})

    async def list_memories(request):
        await caller(request, "read")
        filters = rules.query_from_params(dict(request.query_params))
        hits = await run_in_threadpool(lambda: store.query_memories(**filters))
        return JSONResponse({"memories": hits})

    async def get_memory(request):
        await caller(request, "read")
        found = await run_in_threadpool(store.get_memory, request.path_params["memory_id"])
        if found is None:
            return JSONResponse({"error": "no memory with that id"}, status_code=404)
        return JSONResponse(found)

    async def list_repos(request):
        await caller(request, "read")
        return JSONResponse({"repos": await run_in_threadpool(store.repo_counts)})

    async def post_search(request):
        """The MCP search tool over /v1, for a client that isn't an MCP session (agent-memory mcp)."""
        await caller(request, "read")
        query, limit, filters = rules.search_from_body(await _body(request))
        try:
            answer = await run_in_threadpool(
                lambda: mcp_tools.search(store, embedding, query, limit=limit, fts_fallback=settings.fts_fallback, **filters)
            )
        except mcp_tools.QueryRefused as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        except mcp_tools.QueryError as error:
            return JSONResponse({"error": str(error)}, status_code=503)
        return JSONResponse(answer)

    async def post_memory(request):
        who = await caller(request, "write")
        document = rules.memory_from_body(auth.pin_identity(who, await _body(request)))
        outcome, stored = await run_in_threadpool(store.write_memory, document, who.token_id)
        if outcome == "conflict":
            return JSONResponse(
                {
                    "error": f"{stored['document_id']} is already kept with different content; "
                    "a newer memory replaces it through supersedes",
                    "id": stored["document_id"],
                    "updated_at": stored["updated_at"],
                    "stored": {"text": stored["text"]},
                },
                status_code=409,
            )
        await embed_now()
        embedded = await run_in_threadpool(store.is_embedded, stored["document_id"], embedding.collection)
        return JSONResponse(
            {"id": stored["document_id"], "updated_at": stored["updated_at"], "embedded": embedded},
            status_code=201 if outcome == "created" else 200,
        )

    async def post_rejections(request):
        await caller(request, "write")
        repo, shas = rules.commits_from_body(await _body(request))
        count = await run_in_threadpool(store.reject_commits, repo, shas)
        return JSONResponse({"rejected": count})

    async def commits_status(request):
        await caller(request, "read")
        repo, shas = rules.commits_from_body(await _body(request))

        def look():
            return {
                sha: {"kept": store.memory_exists_for_commit(sha), "rejected": store.commit_rejected(sha, repo)}
                for sha in shas
            }

        return JSONResponse({"commits": await run_in_threadpool(look)})

    async def admin_import(request):
        who = await caller(request, "admin")
        memories, rejections = rules.import_from_body(await _body(request))
        counts = await run_in_threadpool(store.import_rows, memories, rejections, who.token_id)
        # Embed after the reply is sent. A batch of 50 on a cold model can take
        # longer than the CLI's 10-second timeout, and migrate needs only the
        # rows: what is still pending shows in /v1/health. If another embed is
        # running, this one returns at once rather than park a threadpool
        # thread behind it; that embed or the retry loop takes these rows.
        return JSONResponse(counts, background=BackgroundTask(embedding.embed_pending_if_idle))

    async def post_tokens(request):
        """A read-only child of the caller's token, for an editor. The same label replaces the earlier one.

        It needs read as well as write: the child reads, and scopes don't imply
        each other, so a write-only token must not be able to mint read access.
        """
        who = await caller(request, "write")
        if not who.auth:
            raise BadRequest("auth is off, so editors need no token")
        who.require("read")
        body = await _body(request)
        if not isinstance(body, dict) or set(body) - {"label"}:
            raise BadRequest("send {\"label\": \"<what the token is for>\"}")
        label = auth.clean_label(body.get("label"), required=True)
        token_id, secret = await run_in_threadpool(
            lambda: store.create_token(
                who.person,
                who.org,
                who.team,
                ("read",),
                allowed_orgs=who.allowed_orgs,
                allowed_teams=who.allowed_teams,
                label=label,
                parent_id=who.token_id,
                resource=who.resource,
            )
        )
        return JSONResponse(
            {"id": token_id, "token": secret, "label": label, "person": who.person, "scopes": ["read"]},
            status_code=201,
        )

    async def refused(request, error):
        headers = None
        if settings.signin_on and error.status in (401, 403) and auth.resource_allows("/mcp", request.url.path):
            # RFC 9728: where an MCP client finds how to sign in, and the scope it needs.
            found = [f'resource_metadata="{settings.public_url}/.well-known/oauth-protected-resource/mcp"', 'scope="read"']
            if error.status == 403:
                found.insert(0, 'error="insufficient_scope"')
            elif error.code:
                found.insert(0, 'error="invalid_token"')
            headers = {"WWW-Authenticate": "Bearer " + ", ".join(found)}
        elif error.status == 401:
            # RFC 6750: a token that was sent but can't be used is invalid_token.
            headers = {"WWW-Authenticate": 'Bearer error="invalid_token"' if error.code else "Bearer"}
        body = {"error": str(error)}
        if error.code:
            body["code"] = error.code
        return JSONResponse(body, status_code=error.status, headers=headers)

    async def bad_request(request, error):
        return JSONResponse({"error": str(error)}, status_code=400)

    async def store_failed(request, error):
        log.error("store error: %s", error)
        return JSONResponse({"error": str(error)}, status_code=500)

    async def http_error(request, error):
        return JSONResponse({"error": error.detail}, status_code=error.status_code)

    app = Starlette(
        routes=[
            Route("/v1/health", health, methods=["GET"]),
            Route("/v1/whoami", whoami, methods=["GET"]),
            Route("/v1/memories", list_memories, methods=["GET"]),
            Route("/v1/memories", post_memory, methods=["POST"]),
            Route("/v1/memories/{memory_id:str}", get_memory, methods=["GET"]),
            Route("/v1/repos", list_repos, methods=["GET"]),
            Route("/v1/search", post_search, methods=["POST"]),
            Route("/v1/rejections", post_rejections, methods=["POST"]),
            Route("/v1/commits/status", commits_status, methods=["POST"]),
            Route("/v1/admin/import", admin_import, methods=["POST"]),
            Route("/v1/tokens", post_tokens, methods=["POST"]),
            Route("/mcp", ASGIEndpoint(mcp_endpoint)),
        ],
        exception_handlers={
            auth.AuthError: refused,
            BadRequest: bad_request,
            ValueError: bad_request,
            StoreError: store_failed,
            HTTPException: http_error,
        },
        lifespan=lifespan,
    )
    if not settings.signin_on:
        return BrowserRules(app, settings.allowed_hosts, settings.allowed_origins)
    from agent_memory_server import account, admin, oauth, oidc

    provider = provider or oidc.Provider(settings.oidc_issuer, settings.oidc_client_id)
    app.router.routes.extend(oauth.routes(settings, store, provider, documents))
    app.router.routes.extend(admin.routes(settings, store, provider))
    app.router.routes.extend(account.routes(settings, store, provider))
    return BrowserRules(
        app,
        settings.allowed_hosts,
        settings.allowed_origins,
        any_origin_paths=oauth.ANY_ORIGIN_PATHS,
        form_paths=oauth.FORM_PATHS | admin.FORM_PATHS | account.FORM_PATHS,
    )


"""The MCP clients this server knows (docs/sso-plan.md, S3b). Standard library only.

Three kinds, one table:

- registered: an owner registered it on the host (`agent-memory-server client
  add`), or an admin or owner on the panel's MCP clients page. Public, or
  confidential with a secret shown once and kept hashed. It is allowed from
  the start.
- dynamic: it registered itself at /oauth/register (RFC 7591), which is off
  unless an owner turns it on. Public only. One that no token used within a
  week is dropped.
- document: it names itself by a client ID metadata document. Its row is
  made the first time it asks, so an admin can allow or block it; its name
  and redirect URIs come from the document.

A client's status is allowed, blocked, or "" (neither). Blocking one
withdraws its grants, which revokes its tokens and refresh tokens. With the
sign-in setting mcp_clients = allowed, only an allowed client gets a consent
page.
"""

import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlsplit

from store_core import utc_now

from agent_memory_server import auth, grants, members
from agent_memory_server.client_documents import DocumentError, is_client_id_url, redirect_problem

KINDS = ("registered", "dynamic", "document")
STATUSES = ("allowed", "blocked", "")
UNUSED_FOR = timedelta(days=7)
MAX_REDIRECTS = 20
_CLIENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{2,99}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
BUILT_IN = ("agent-memory-cli", "agent-memory-panel")

SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_client (
  client_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  redirect_uris TEXT NOT NULL DEFAULT '[]',
  secret_hash TEXT,
  status TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  created_by TEXT NOT NULL,
  last_used_at TEXT,
  status_at TEXT,
  status_by TEXT
);
"""


class ClientError(DocumentError):
    """Why a client can't be used here. The text is safe to show on a page."""


class RedirectError(ClientError):
    """A redirect URI that can't be used (RFC 7591's invalid_redirect_uri)."""


@dataclass(frozen=True)
class Client:
    client_id: str
    name: str
    redirect_uris: tuple
    kind: str
    # Changes when the name or the redirect URIs do, so a grant made before asks again.
    fingerprint: str
    host: str = ""
    confidential: bool = False
    status: str = ""


def fingerprint(name, redirect_uris):
    return hashlib.sha256(json.dumps([name, sorted(redirect_uris)]).encode("utf-8")).hexdigest()


def clean_name(value, fallback):
    if value is None:
        return fallback
    if not isinstance(value, str):
        raise ClientError("client_name isn't text")
    name = " ".join(_CONTROL.sub(" ", value).split())
    if not name:
        return fallback
    return name if len(name) <= 80 else name[:79] + "…"


def check_redirect_uris(uris, own_host=None):
    """A checked tuple of redirect URIs. Raises ClientError."""
    if not isinstance(uris, list) or not uris or len(uris) > MAX_REDIRECTS:
        raise RedirectError(f"redirect_uris is a list of 1 to {MAX_REDIRECTS} addresses")
    for uri in uris:
        problem = redirect_problem(uri)
        if problem:
            raise RedirectError(problem)
        parts = urlsplit(uri)
        if own_host and parts.scheme in ("http", "https") and parts.hostname == own_host:
            raise RedirectError("a redirect URI can't be on this server")
    return tuple(dict.fromkeys(uris))


def _now():
    return auth.parse_time(utc_now())


def _read(store, work, empty):
    connection = store._open_existing()
    if connection is None:
        return empty
    try:
        return work(connection)
    finally:
        connection.close()


def get(store, client_id):
    """The client's row as a dict, or None."""
    return _read(
        store,
        lambda connection: _one(connection.execute("SELECT * FROM oauth_client WHERE client_id = ?", (client_id,)).fetchone()),
        None,
    )


def _one(row):
    if row is None:
        return None
    found = dict(row)
    found["redirect_uris"] = tuple(json.loads(found["redirect_uris"]))
    return found


def from_row(row):
    """A registered or dynamic client's Client."""
    return Client(
        client_id=row["client_id"],
        name=row["name"],
        redirect_uris=row["redirect_uris"],
        kind=row["kind"],
        fingerprint=fingerprint(row["name"], row["redirect_uris"]),
        confidential=bool(row["secret_hash"]),
        status=row["status"],
    )


def from_document(document, row):
    """A metadata document client's Client, with the status an admin gave it."""
    return Client(
        client_id=document.client_id,
        name=document.name,
        redirect_uris=document.redirect_uris,
        kind="document",
        fingerprint=document.fingerprint,
        host=document.host,
        status=row["status"] if row else "",
    )


def secret_ok(row, secret):
    return bool(row and row["secret_hash"]) and isinstance(secret, str) and hmac.compare_digest(
        auth.hash_secret(secret), row["secret_hash"]
    )


def register(store, name, redirect_uris, confidential=False, client_id=None, actor="host", own_host=None):
    """A client registered by an owner on the host, or an admin or owner in the panel.

    Returns (client_id, secret or None); the secret is shown once and kept hashed.
    """
    if client_id is None:
        client_id = "amc_" + secrets.token_hex(8)
    elif is_client_id_url(client_id) or client_id in BUILT_IN or not _CLIENT_ID.fullmatch(client_id):
        raise ClientError(
            "a client ID is 3 to 100 letters, digits, '.', '_', ':' or '-', not an https address or a built-in client"
        )
    uris = check_redirect_uris(list(redirect_uris), own_host)
    name = clean_name(name, client_id)
    secret = "amcs_" + secrets.token_urlsafe(32) if confidential else None
    now = auth.stamp(_now())

    def work(connection):
        if connection.execute("SELECT 1 FROM oauth_client WHERE client_id = ?", (client_id,)).fetchone():
            raise ClientError(f"{client_id} is already a client here")
        connection.execute(
            """
            INSERT INTO oauth_client (client_id, kind, name, redirect_uris, secret_hash, status, created_at, created_by,
                                      status_at, status_by)
            VALUES (?, 'registered', ?, ?, ?, 'allowed', ?, ?, ?, ?)
            """,
            (client_id, name, json.dumps(list(uris)), auth.hash_secret(secret) if secret else None, now, actor, now, actor),
        )
        members.add_audit(
            connection, actor, "client_registered", client_id, {"name": name, "confidential": confidential, "redirect_uris": list(uris)}
        )

    store._transaction(work, "could not register the client")
    return client_id, secret


def register_dynamic(store, metadata, own_host=None):
    """RFC 7591: a public client registering itself. Returns the registration answer. Raises ClientError."""
    if not isinstance(metadata, dict):
        raise ClientError("send the client's metadata as a JSON object")
    method = metadata.get("token_endpoint_auth_method") or "none"
    if method != "none":
        raise ClientError("only public clients (token_endpoint_auth_method none) can register here")
    grant_types = metadata.get("grant_types") or ["authorization_code"]
    if not isinstance(grant_types, list) or "authorization_code" not in grant_types or set(grant_types) - {
        "authorization_code",
        "refresh_token",
    }:
        raise ClientError("grant_types may be authorization_code and refresh_token")
    response_types = metadata.get("response_types") or ["code"]
    if response_types != ["code"]:
        raise ClientError("response_types is [\"code\"]")
    uris = check_redirect_uris(metadata.get("redirect_uris"), own_host)
    client_id = "amd_" + secrets.token_hex(8)
    name = clean_name(metadata.get("client_name"), client_id)
    moment = _now()
    now = auth.stamp(moment)

    def work(connection):
        _sweep(connection, moment)
        connection.execute(
            """
            INSERT INTO oauth_client (client_id, kind, name, redirect_uris, created_at, created_by)
            VALUES (?, 'dynamic', ?, ?, ?, 'registration')
            """,
            (client_id, name, json.dumps(list(uris)), now),
        )
        members.add_audit(connection, "registration", "client_registered", client_id, {"name": name, "dynamic": True})

    store._transaction(work, "could not register the client")
    return {
        "client_id": client_id,
        "client_id_issued_at": int(moment.timestamp()),
        "client_name": name,
        "redirect_uris": list(uris),
        "token_endpoint_auth_method": "none",
        "grant_types": grant_types,
        "response_types": ["code"],
    }


def _sweep(connection, moment):
    """Drop dynamic registrations that no token used within UNUSED_FOR."""
    connection.execute(
        "DELETE FROM oauth_client WHERE kind = 'dynamic' AND last_used_at IS NULL AND created_at < ?",
        (auth.stamp(moment - UNUSED_FOR),),
    )


def seen(store, document):
    """Record a metadata document client the first time it asks, and keep its name current."""
    now = auth.stamp(_now())

    def work(connection):
        connection.execute(
            """
            INSERT INTO oauth_client (client_id, kind, name, redirect_uris, created_at, created_by)
            VALUES (?, 'document', ?, ?, ?, 'document')
            ON CONFLICT (client_id) DO UPDATE SET name = excluded.name, redirect_uris = excluded.redirect_uris
            """,
            (document.client_id, document.name, json.dumps(list(document.redirect_uris)), now),
        )

    store._transaction(work, "could not record the client")


def used(store, client_id):
    now = auth.stamp(_now())
    store._transaction(
        lambda connection: connection.execute("UPDATE oauth_client SET last_used_at = ? WHERE client_id = ?", (now, client_id)),
        "could not record the client's use",
    )


def set_status(store, client_id, status, actor="host"):
    """Allow or block a client. Blocking withdraws its grants, so its tokens and refresh tokens end. Returns the grants withdrawn."""
    if status not in ("allowed", "blocked"):
        raise ValueError("a client is allowed or blocked")
    now = auth.stamp(_now())

    def work(connection):
        row = connection.execute("SELECT * FROM oauth_client WHERE client_id = ?", (client_id,)).fetchone()
        if row is None:
            if not is_client_id_url(client_id):
                raise ValueError(f"no client {client_id} here")
            # A metadata document client may be allowed or blocked before it first asks.
            connection.execute(
                "INSERT INTO oauth_client (client_id, kind, name, created_at, created_by) VALUES (?, 'document', ?, ?, ?)",
                (client_id, client_id, now, actor),
            )
        connection.execute(
            "UPDATE oauth_client SET status = ?, status_at = ?, status_by = ? WHERE client_id = ?", (status, now, actor, client_id)
        )
        withdrawn = grants.withdraw_client(store, connection, client_id, actor) if status == "blocked" else 0
        members.add_audit(connection, actor, f"client_{status}", client_id, {"grants": withdrawn})
        return withdrawn

    return store._transaction(work, "could not change the client")


def remove(store, client_id, actor="host"):
    """Remove a registered or dynamic client, withdrawing its grants. Returns the grants withdrawn."""

    def work(connection):
        row = connection.execute("SELECT kind FROM oauth_client WHERE client_id = ?", (client_id,)).fetchone()
        if row is None:
            raise ValueError(f"no client {client_id} here")
        if row["kind"] == "document":
            raise ValueError("a metadata document client can't be removed, since it can ask again; block it instead")
        withdrawn = grants.withdraw_client(store, connection, client_id, actor)
        connection.execute("DELETE FROM oauth_client WHERE client_id = ?", (client_id,))
        members.add_audit(connection, actor, "client_removed", client_id, {"grants": withdrawn})
        return withdrawn

    return store._transaction(work, "could not remove the client")


def list_clients(store, sweep=True):
    """Every client, with how many people approved it. sweep: drop unused self-registered ones first.

    The panel's page passes sweep=False, since no GET there changes anything;
    the host's client list and each registration sweep.
    """

    def work(connection):
        rows = connection.execute(
            """
            SELECT oauth_client.*, (
              SELECT count(*) FROM oauth_grant WHERE oauth_grant.client_id = oauth_client.client_id AND withdrawn_at IS NULL
            ) AS approvals
            FROM oauth_client ORDER BY created_at
            """
        ).fetchall()
        return [_one(row) for row in rows]

    if sweep:
        store._transaction(lambda connection: _sweep(connection, _now()), "could not drop unused registrations")
    return _read(store, work, [])

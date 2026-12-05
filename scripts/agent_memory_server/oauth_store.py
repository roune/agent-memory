"""Pending sign-ins and authorization codes for /oauth (docs/sso-plan.md, S2b). Standard library only.

A pending sign-in starts at /oauth/authorize and lives ten minutes:

1. start(): the client's request, checked, with a one-time value for the
   confirmation page's form.
2. confirm(): that value, once. It sets the server's own state, nonce and
   PKCE verifier for the provider, and the value of the __Host-am_signin
   cookie. Only hashes of the state, the form value and the cookie are kept.
3. finish(): the provider's callback, with that state and that cookie, once.

An authorization code lives five minutes and works once. A code presented a
second time revokes the token the first use issued (OAuth 2.1, 4.1.3).
"""

import hmac
import json
import secrets
from datetime import timedelta

from store_core import utc_now

from agent_memory_server import auth

PENDING_FOR = timedelta(minutes=10)
CODE_FOR = timedelta(minutes=5)
# Finished and expired rows are deleted this long after they end.
KEEP_FOR = timedelta(days=1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_pending (
  id TEXT PRIMARY KEY,
  client_id TEXT NOT NULL,
  redirect_uri TEXT NOT NULL,
  client_state TEXT,
  code_challenge TEXT NOT NULL,
  resource TEXT NOT NULL,
  scopes TEXT NOT NULL,
  lifetime TEXT NOT NULL,
  confirm_hash TEXT NOT NULL,
  state_hash TEXT UNIQUE,
  cookie_hash TEXT,
  nonce TEXT,
  verifier TEXT,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  confirmed_at TEXT,
  finished_at TEXT
);
CREATE TABLE IF NOT EXISTS oauth_code (
  hash TEXT PRIMARY KEY,
  client_id TEXT NOT NULL,
  redirect_uri TEXT NOT NULL,
  code_challenge TEXT NOT NULL,
  resource TEXT NOT NULL,
  scopes TEXT NOT NULL,
  lifetime TEXT NOT NULL,
  person TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  used_at TEXT,
  token_id TEXT
);
CREATE INDEX IF NOT EXISTS oauth_pending_expires ON oauth_pending (expires_at);
CREATE INDEX IF NOT EXISTS oauth_code_expires ON oauth_code (expires_at);
"""


def _now():
    return auth.parse_time(utc_now())


def _same(value, stored_hash):
    return isinstance(value, str) and bool(value) and hmac.compare_digest(auth.hash_secret(value), stored_hash or "")


def _sweep(connection, now):
    cutoff = auth.stamp(now - KEEP_FOR)
    connection.execute("DELETE FROM oauth_pending WHERE expires_at < ?", (cutoff,))
    connection.execute("DELETE FROM oauth_code WHERE expires_at < ?", (cutoff,))


def start(store, client_id, redirect_uri, client_state, code_challenge, resource, scopes, lifetime):
    """Record a checked authorization request. Returns (pending id, the form's one-time value)."""
    pending_id = secrets.token_urlsafe(18)
    value = secrets.token_urlsafe(32)
    now = _now()

    def work(connection):
        _sweep(connection, now)
        connection.execute(
            """
            INSERT INTO oauth_pending (id, client_id, redirect_uri, client_state, code_challenge, resource, scopes,
                                       lifetime, confirm_hash, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pending_id,
                client_id,
                redirect_uri,
                client_state,
                code_challenge,
                resource,
                json.dumps(list(scopes)),
                lifetime,
                auth.hash_secret(value),
                auth.stamp(now),
                auth.stamp(now + PENDING_FOR),
            ),
        )

    store._transaction(work, "could not start the sign-in")
    return pending_id, value


def _row(row):
    found = dict(row)
    found["scopes"] = tuple(json.loads(found["scopes"]))
    return found


def pending(store, pending_id):
    """A pending sign-in that hasn't expired, as a dict, or None. Changes nothing."""
    connection = store._open_existing()
    if connection is None:
        return None
    try:
        row = connection.execute(
            "SELECT * FROM oauth_pending WHERE id = ? AND expires_at > ?", (pending_id, utc_now())
        ).fetchone()
    finally:
        connection.close()
    return None if row is None else _row(row)


def cancel(store, pending_id, value):
    """Cancel on the confirmation page: the row if the one-time value matched, now spent; else None."""
    return _confirm(store, pending_id, value, cancel=True)


def confirm(store, pending_id, value):
    """Continue on the confirmation page, once. Returns (row, state, cookie) or None.

    row carries the nonce and the PKCE verifier for the provider. Only the
    hashes of state and cookie are kept.
    """
    return _confirm(store, pending_id, value, cancel=False)


def _confirm(store, pending_id, value, cancel):
    state = secrets.token_urlsafe(32)
    cookie = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    now = auth.stamp(_now())

    def work(connection):
        row = connection.execute(
            "SELECT * FROM oauth_pending WHERE id = ? AND expires_at > ? AND confirmed_at IS NULL", (pending_id, now)
        ).fetchone()
        if row is None or not _same(value, row["confirm_hash"]):
            return None
        if cancel:
            connection.execute(
                "UPDATE oauth_pending SET confirmed_at = ?, finished_at = ? WHERE id = ?", (now, now, pending_id)
            )
            return _row(row)
        connection.execute(
            """
            UPDATE oauth_pending SET confirmed_at = ?, state_hash = ?, cookie_hash = ?, nonce = ?, verifier = ?
            WHERE id = ?
            """,
            (now, auth.hash_secret(state), auth.hash_secret(cookie), nonce, verifier, pending_id),
        )
        return {**_row(row), "nonce": nonce, "verifier": verifier}

    found = store._transaction(work, "could not confirm the sign-in")
    if cancel or found is None:
        return found
    return found, state, cookie


def finish(store, state, cookie):
    """The provider's callback: (row, None) once for this state and cookie, else (None, reason).

    reason is "unknown" (no such state, expired, or already used) or
    "cookie" (another browser, or none). A wrong cookie doesn't spend the state.
    """
    if not isinstance(state, str) or not state:
        return None, "unknown"
    now = auth.stamp(_now())

    def work(connection):
        row = connection.execute(
            "SELECT * FROM oauth_pending WHERE state_hash = ? AND expires_at > ? AND finished_at IS NULL",
            (auth.hash_secret(state), now),
        ).fetchone()
        if row is None:
            return None, "unknown"
        if not _same(cookie, row["cookie_hash"]):
            return None, "cookie"
        connection.execute("UPDATE oauth_pending SET finished_at = ? WHERE id = ?", (now, row["id"]))
        return _row(row), None

    return store._transaction(work, "could not finish the sign-in")


def issue_code(store, row, person, scopes):
    """An authorization code for this finished sign-in and person. Returns the code; only its hash is kept."""
    code = secrets.token_urlsafe(32)
    now = _now()

    def work(connection):
        connection.execute(
            """
            INSERT INTO oauth_code (hash, client_id, redirect_uri, code_challenge, resource, scopes, lifetime,
                                    person, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                auth.hash_secret(code),
                row["client_id"],
                row["redirect_uri"],
                row["code_challenge"],
                row["resource"],
                json.dumps(list(scopes)),
                row["lifetime"],
                person,
                auth.stamp(now),
                auth.stamp(now + CODE_FOR),
            ),
        )

    store._transaction(work, "could not issue the code")
    return code


def redeem(store, code):
    """Spend a code. Returns (row, None), or (row or None, reason): unknown, expired or reused.

    A reused code's row carries token_id, the token its first use issued.
    """
    if not isinstance(code, str) or not code:
        return None, "unknown"
    now = auth.stamp(_now())

    def work(connection):
        row = connection.execute("SELECT * FROM oauth_code WHERE hash = ?", (auth.hash_secret(code),)).fetchone()
        if row is None:
            return None, "unknown"
        if row["used_at"] is not None:
            return _row(row), "reused"
        connection.execute("UPDATE oauth_code SET used_at = ? WHERE hash = ?", (now, row["hash"]))
        if row["expires_at"] <= now:
            return _row(row), "expired"
        return _row(row), None

    return store._transaction(work, "could not redeem the code")


def code_issued(store, code_hash, token_id):
    """Record the token a code's use issued, so a second use can revoke it."""
    store._transaction(
        lambda connection: connection.execute("UPDATE oauth_code SET token_id = ? WHERE hash = ?", (token_id, code_hash)),
        "could not record the code's token",
    )

"""Pending sign-ins and authorization codes for /oauth (docs/sso-plan.md, S2b). Standard library only.

A pending sign-in starts at /oauth/authorize and lives ten minutes:

1. start(): the client's request, checked, with a one-time value for the
   confirmation page's form.
2. confirm(): that value, once. It sets the server's own state, nonce and
   PKCE verifier for the provider, and the value of the __Host-am_signin
   cookie. Only hashes of the state, the form value and the cookie are kept.
3. finish(): the provider's callback, with that state and that cookie, once.

For an MCP client, confirm() also records whom the consent page's Allow was
for (approved_for: a person, or "" for whoever signs in next). When the
person who signed in has no grant and didn't approve, ask_after() gives a
second one-time value, for the consent page shown to them after the sign-in,
and answer_after() takes it once.

An authorization code lives five minutes and works once, with its PKCE
verifier. A code presented again with its verifier, within its five minutes,
revokes the token the first use issued (OAuth 2.1, 4.1.3): at once when that
token exists, or as soon as code_issued records it.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
from datetime import timedelta

from store_core import utc_now

from agent_memory_server import auth

PENDING_FOR = timedelta(minutes=10)
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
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
  purpose TEXT NOT NULL DEFAULT 'login',
  confirm_hash TEXT NOT NULL,
  state_hash TEXT UNIQUE,
  cookie_hash TEXT,
  nonce TEXT,
  verifier TEXT,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  confirmed_at TEXT,
  finished_at TEXT,
  approved_for TEXT,
  person TEXT,
  after_hash TEXT,
  answered_at TEXT
);
CREATE TABLE IF NOT EXISTS oauth_code (
  hash TEXT PRIMARY KEY,
  client_id TEXT NOT NULL,
  redirect_uri TEXT NOT NULL,
  code_challenge TEXT NOT NULL,
  resource TEXT NOT NULL,
  scopes TEXT NOT NULL,
  lifetime TEXT NOT NULL,
  purpose TEXT NOT NULL DEFAULT 'login',
  person TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  used_at TEXT,
  reused_at TEXT,
  token_id TEXT
);
CREATE INDEX IF NOT EXISTS oauth_pending_expires ON oauth_pending (expires_at);
CREATE INDEX IF NOT EXISTS oauth_code_expires ON oauth_code (expires_at);
"""


def _now():
    return auth.parse_time(utc_now())


def _same(value, stored_hash):
    return isinstance(value, str) and bool(value) and hmac.compare_digest(auth.hash_secret(value), stored_hash or "")


def challenge_of(verifier):
    """The S256 code challenge of a PKCE verifier."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def verifier_matches(verifier, challenge):
    return (
        isinstance(verifier, str)
        and bool(_VERIFIER.fullmatch(verifier))
        and hmac.compare_digest(challenge_of(verifier), challenge)
    )


def _sweep(connection, now):
    cutoff = auth.stamp(now - KEEP_FOR)
    connection.execute("DELETE FROM oauth_pending WHERE expires_at < ?", (cutoff,))
    connection.execute("DELETE FROM oauth_code WHERE expires_at < ?", (cutoff,))


def start(store, client_id, redirect_uri, client_state, code_challenge, resource, scopes, lifetime, purpose="login"):
    """Record a checked authorization request. Returns (pending id, the form's one-time value).

    purpose: login, or setup for agent-memory setup-token, whose token is a setup token.
    """
    pending_id = secrets.token_urlsafe(18)
    value = secrets.token_urlsafe(32)
    now = _now()

    def work(connection):
        _sweep(connection, now)
        connection.execute(
            """
            INSERT INTO oauth_pending (id, client_id, redirect_uri, client_state, code_challenge, resource, scopes,
                                       lifetime, purpose, confirm_hash, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                purpose,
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


def confirm(store, pending_id, value, approved_for=None, lifetime=None):
    """Continue on the confirmation page, once. Returns (row, state, cookie) or None.

    row carries the nonce and the PKCE verifier for the provider. Only the
    hashes of state and cookie are kept. approved_for: for an MCP client,
    whom Allow approved it for (a person, or "" for whoever signs in next),
    and lifetime, the one chosen on its consent page.
    """
    return _confirm(store, pending_id, value, cancel=False, approved_for=approved_for, lifetime=lifetime)


def _confirm(store, pending_id, value, cancel, approved_for=None, lifetime=None):
    state = secrets.token_urlsafe(32)
    cookie = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    moment = _now()
    now, ends = auth.stamp(moment), auth.stamp(moment + PENDING_FOR)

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
        # The provider's ten minutes start now, as the cookie's do.
        connection.execute(
            """
            UPDATE oauth_pending SET confirmed_at = ?, state_hash = ?, cookie_hash = ?, nonce = ?, verifier = ?,
                                     expires_at = ?, approved_for = ?, lifetime = coalesce(?, lifetime)
            WHERE id = ?
            """,
            (now, auth.hash_secret(state), auth.hash_secret(cookie), nonce, verifier, ends, approved_for, lifetime, pending_id),
        )
        found = {**_row(row), "nonce": nonce, "verifier": verifier, "approved_for": approved_for}
        if lifetime is not None:
            found["lifetime"] = lifetime
        return found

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


def ask_after(store, pending_id, person):
    """After the sign-in: a one-time value for the consent page shown to person. Lives PENDING_FOR."""
    value = secrets.token_urlsafe(32)
    moment = _now()

    def work(connection):
        connection.execute(
            "UPDATE oauth_pending SET person = ?, after_hash = ?, expires_at = ? WHERE id = ? AND finished_at IS NOT NULL",
            (person, auth.hash_secret(value), auth.stamp(moment + PENDING_FOR), pending_id),
        )

    store._transaction(work, "could not ask for consent")
    return value


def answer_after(store, pending_id, value):
    """The consent page after the sign-in, answered once: the row, with person, or None."""
    now = auth.stamp(_now())

    def work(connection):
        row = connection.execute(
            """
            SELECT * FROM oauth_pending
            WHERE id = ? AND expires_at > ? AND finished_at IS NOT NULL AND person IS NOT NULL AND answered_at IS NULL
            """,
            (pending_id, now),
        ).fetchone()
        if row is None or not _same(value, row["after_hash"]):
            return None
        connection.execute("UPDATE oauth_pending SET answered_at = ? WHERE id = ?", (now, pending_id))
        return _row(row)

    return store._transaction(work, "could not take the answer")


def issue_code(store, row, person, scopes):
    """An authorization code for this finished sign-in and person. Returns the code; only its hash is kept."""
    code = secrets.token_urlsafe(32)
    now = _now()

    def work(connection):
        connection.execute(
            """
            INSERT INTO oauth_code (hash, client_id, redirect_uri, code_challenge, resource, scopes, lifetime,
                                    purpose, person, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                auth.hash_secret(code),
                row["client_id"],
                row["redirect_uri"],
                row["code_challenge"],
                row["resource"],
                json.dumps(list(scopes)),
                row["lifetime"],
                row.get("purpose") or "login",
                person,
                auth.stamp(now),
                auth.stamp(now + CODE_FOR),
            ),
        )

    store._transaction(work, "could not issue the code")
    return code


def redeem(store, code, verifier):
    """Spend a code with its PKCE verifier. Returns (row, None), or (row or None, reason).

    reason is unknown, verifier, expired or reused. A wrong verifier spends
    nothing. A reuse with the right verifier, within the code's five
    minutes, is recorded, and its row carries token_id, the token the first
    use issued, when there is one yet; an expired code is only expired.
    """
    if not isinstance(code, str) or not code:
        return None, "unknown"
    now = auth.stamp(_now())

    def work(connection):
        row = connection.execute("SELECT * FROM oauth_code WHERE hash = ?", (auth.hash_secret(code),)).fetchone()
        if row is None:
            return None, "unknown"
        if not verifier_matches(verifier, row["code_challenge"]):
            return _row(row), "verifier"
        if row["expires_at"] <= now:
            connection.execute("UPDATE oauth_code SET used_at = coalesce(used_at, ?) WHERE hash = ?", (now, row["hash"]))
            return _row(row), "expired"
        if row["used_at"] is not None:
            connection.execute("UPDATE oauth_code SET reused_at = ? WHERE hash = ?", (now, row["hash"]))
            return _row(row), "reused"
        connection.execute("UPDATE oauth_code SET used_at = ? WHERE hash = ?", (now, row["hash"]))
        return _row(row), None

    return store._transaction(work, "could not redeem the code")


def code_issued(store, code_hash, token_id):
    """Record the token a code's first use issued. True when the code was presented again meanwhile.

    Then the caller revokes that token: the reuse came before the token
    existed, so it couldn't.
    """

    def work(connection):
        connection.execute("UPDATE oauth_code SET token_id = ? WHERE hash = ?", (token_id, code_hash))
        row = connection.execute("SELECT reused_at FROM oauth_code WHERE hash = ?", (code_hash,)).fetchone()
        return row is not None and row["reused_at"] is not None

    return store._transaction(work, "could not record the code's token")

"""Browser sessions: who a browser signed in as (docs/sso-plan.md, "Rules for the browser pages"). Standard library only.

Every sign-in through the provider, for the CLI, an MCP client or the panel,
leaves a session in that browser: the __Host-am_session cookie holds a random
value, and only its hash is kept here, with the time of the provider sign-in.

- A session ends after SESSION_FOR, at sign-out, or when its person is signed
  out everywhere or removed.
- The panel treats a session unused for IDLE_FOR as gone, and asks again.
- /oauth/consent skips the provider when the session's provider sign-in is
  less than REUSE_FOR old.

The panel's forms carry form_value(cookie): an HMAC of the session's own
secret, so only a page that browser loaded can post as it.
"""

import hashlib
import hmac
import logging
import secrets
import sqlite3
from datetime import timedelta

from store_core import utc_now

from agent_memory_server import auth

SESSION_FOR = timedelta(hours=8)
IDLE_FOR = timedelta(hours=1)
REUSE_FOR = timedelta(hours=1)
# last_seen_at is written at most this often, so a page view is rarely a write.
SEEN_EVERY = timedelta(minutes=1)
# How long a page view waits for the write lock to record a use; then it goes on without.
SEEN_WAIT_MS = 250
log = logging.getLogger("agent_memory_server")

SCHEMA = """
CREATE TABLE IF NOT EXISTS browser_session (
  hash TEXT PRIMARY KEY,
  person TEXT NOT NULL,
  created_at TEXT NOT NULL,
  signed_in_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  ended_at TEXT
);
CREATE INDEX IF NOT EXISTS browser_session_person ON browser_session (person);
"""


def _now():
    return auth.parse_time(utc_now())


def form_value(cookie):
    """The value the panel's forms carry for this session."""
    return hmac.new(cookie.encode("utf-8"), b"agent-memory form", hashlib.sha256).hexdigest()


def form_ok(cookie, value):
    return (
        bool(cookie)
        and isinstance(value, str)
        and hmac.compare_digest(form_value(cookie).encode("utf-8"), value.encode("utf-8", "replace"))
    )


def create(store, person):
    """A new session for person, signed in at the provider just now. Returns the cookie's value."""
    value = secrets.token_urlsafe(32)
    now = _now()

    def work(connection):
        connection.execute(
            "DELETE FROM browser_session WHERE expires_at < ? OR ended_at IS NOT NULL AND ended_at < ?",
            (auth.stamp(now - timedelta(days=1)), auth.stamp(now - timedelta(days=1))),
        )
        connection.execute(
            """
            INSERT INTO browser_session (hash, person, created_at, signed_in_at, last_seen_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (auth.hash_secret(value), person, auth.stamp(now), auth.stamp(now), auth.stamp(now), auth.stamp(now + SESSION_FOR)),
        )

    store._transaction(work, "could not start the session")
    return value


def find(store, cookie):
    """The live session for this cookie, as a dict with idle and fresh, or None.

    idle: unused for IDLE_FOR, so the panel asks again. fresh: its provider
    sign-in is less than REUSE_FOR old, so /oauth/consent may skip the provider.
    """
    if not cookie:
        return None
    connection = store._open_existing()
    if connection is None:
        return None
    now = _now()
    try:
        row = connection.execute(
            "SELECT * FROM browser_session WHERE hash = ? AND ended_at IS NULL AND expires_at > ?",
            (auth.hash_secret(cookie), auth.stamp(now)),
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        return None
    found = dict(row)
    found["idle"] = auth.parse_time(found["last_seen_at"]) <= now - IDLE_FOR
    found["fresh"] = auth.parse_time(found["signed_in_at"]) > now - REUSE_FOR
    return found


def seen(store, session):
    """Record a use of the panel, at most once per SEEN_EVERY.

    It waits at most SEEN_WAIT_MS for the write lock. A use it can't record
    is logged, and the page is shown anyway: at worst the session looks idle
    an hour after its last recorded use.
    """
    now = _now()
    if auth.parse_time(session["last_seen_at"]) > now - SEEN_EVERY:
        return
    connection = None
    try:
        connection = store._open()
        connection.execute(f"PRAGMA busy_timeout = {SEEN_WAIT_MS}")
        with connection:
            connection.execute("UPDATE browser_session SET last_seen_at = ? WHERE hash = ?", (auth.stamp(now), session["hash"]))
    except sqlite3.Error as error:
        log.warning("could not record a browser session's use: %s", error)
    finally:
        if connection is not None:
            connection.close()


def end(store, cookie):
    """Sign this browser out."""
    if not cookie:
        return
    store._transaction(
        lambda connection: connection.execute(
            "UPDATE browser_session SET ended_at = ? WHERE hash = ? AND ended_at IS NULL", (utc_now(), auth.hash_secret(cookie))
        ),
        "could not end the session",
    )


def end_person(connection, person):
    """End every session of person, inside the caller's transaction. Returns how many ended."""
    return connection.execute(
        "UPDATE browser_session SET ended_at = ? WHERE person = ? AND ended_at IS NULL", (utc_now(), person)
    ).rowcount

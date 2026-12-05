"""MCP client grants: consent, once per client (docs/sso-plan.md, "MCP authorization on /mcp"). Standard library only.

A grant says that a person approved a client, for one redirect URI, on the
consent page. It holds the client's name and the fingerprint of its metadata
document, so a document whose name or redirect URIs changed asks again. A
loopback redirect is kept without its port (client_documents.redirect_key).

The browser that approved remembers it in __Host-am_consent: a random value
kept here hashed, mapped to the person. Before the provider sign-in, the
server finds that person's grant through the cookie; after it, through the
person who signed in. A grant applies only to that person.

Withdrawing a grant revokes every token it gave (grant_token), and its
refresh tokens.

Refresh tokens (S3b) belong to a grant. Each code exchange starts a family,
which ends at the grant's lifetime. Each use rotates the token within its
family; a rotated token used again revokes the whole family and the access
tokens it gave. Only hashes are kept. Rotated tokens are kept ROTATED_KEEP;
after that, a reuse is still caught, since a refresh token's secret names
its family. Access tokens and refresh tokens are deleted a day after they
end.

A refresh is checked (check_refresh), its access token made, and then
issue() spends the refresh token, checks again that nothing ended the
sign-in meanwhile, and makes the successor, all in one transaction. A
refresh that fails before issue() leaves its token unspent, so the client
can try again.

An ID-JAG (Okta zero-touch, S5) gives an access token with no grant and no
refresh token. assertion_token links that token to its client, so blocking
the client revokes it, and assertion_seen keeps each ID-JAG's jti until it
has expired, so it is used once.
"""

import json
import secrets
from datetime import timedelta

from store_core import utc_now

from agent_memory_server import auth, members
from agent_memory_server.client_documents import redirect_key

COOKIE = "__Host-am_consent"
COOKIE_FOR = timedelta(days=365)
REFRESH_PREFIX = "amr_"
# A refresh token is amr_<its family's FAMILY_HEX hex digits>_<random>.
FAMILY_HEX = 32
ROTATED_KEEP = timedelta(days=7)
KEEP_FOR = timedelta(days=1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_grant (
  id TEXT PRIMARY KEY,
  person TEXT NOT NULL,
  client_id TEXT NOT NULL,
  client_name TEXT NOT NULL,
  redirect_key TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  lifetime TEXT NOT NULL,
  approved_at TEXT NOT NULL,
  used_at TEXT,
  withdrawn_at TEXT,
  withdrawn_by TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS oauth_grant_live ON oauth_grant (person, client_id, redirect_key)
  WHERE withdrawn_at IS NULL;
CREATE TABLE IF NOT EXISTS consent_cookie (
  hash TEXT PRIMARY KEY,
  person TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS grant_token (
  token_id TEXT PRIMARY KEY,
  grant_id TEXT NOT NULL,
  family TEXT
);
CREATE INDEX IF NOT EXISTS grant_token_grant ON grant_token (grant_id);
CREATE INDEX IF NOT EXISTS grant_token_family ON grant_token (family);
CREATE TABLE IF NOT EXISTS refresh_token (
  hash TEXT PRIMARY KEY,
  family TEXT NOT NULL,
  grant_id TEXT NOT NULL,
  client_id TEXT NOT NULL,
  person TEXT NOT NULL,
  scopes TEXT NOT NULL,
  created_at TEXT NOT NULL,
  ends_at TEXT,
  rotated_at TEXT,
  revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS refresh_token_family ON refresh_token (family);
CREATE INDEX IF NOT EXISTS refresh_token_grant ON refresh_token (grant_id);
CREATE TABLE IF NOT EXISTS assertion_seen (
  jti TEXT PRIMARY KEY,
  expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assertion_token (
  token_id TEXT PRIMARY KEY,
  client_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS assertion_token_client ON assertion_token (client_id);
"""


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


def find(store, person, client_id, redirect_uri, fingerprint):
    """person's live grant for this client and redirect URI, for this version of its document, or None."""
    if not person:
        return None

    def work(connection):
        row = connection.execute(
            """
            SELECT * FROM oauth_grant
            WHERE person = ? AND client_id = ? AND redirect_key = ? AND withdrawn_at IS NULL
            """,
            (person, client_id, redirect_key(redirect_uri)),
        ).fetchone()
        return dict(row) if row is not None and row["fingerprint"] == fingerprint else None

    return _read(store, work, None)


def approve(store, person, document, redirect_uri, lifetime):
    """Record person's approval of document's client for redirect_uri. Returns the grant id."""
    now = auth.stamp(_now())
    key = redirect_key(redirect_uri)

    def work(connection):
        row = connection.execute(
            "SELECT id FROM oauth_grant WHERE person = ? AND client_id = ? AND redirect_key = ? AND withdrawn_at IS NULL",
            (person, document.client_id, key),
        ).fetchone()
        if row is not None:
            connection.execute(
                "UPDATE oauth_grant SET client_name = ?, fingerprint = ?, lifetime = ?, approved_at = ? WHERE id = ?",
                (document.name, document.fingerprint, lifetime, now, row["id"]),
            )
            grant_id = row["id"]
        else:
            grant_id = "grant_" + secrets.token_hex(8)
            connection.execute(
                """
                INSERT INTO oauth_grant (id, person, client_id, client_name, redirect_key, fingerprint, lifetime, approved_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (grant_id, person, document.client_id, document.name, key, document.fingerprint, lifetime, now),
            )
        members.add_audit(
            connection,
            person,
            "mcp_client_approved",
            document.client_id,
            {"name": document.name, "redirect_uri": redirect_uri, "grant": grant_id},
        )
        return grant_id

    return store._transaction(work, "could not record the approval")


def _sweep(store, connection, moment):
    """Delete MCP access tokens and refresh tokens a day after they end, and rotated ones after ROTATED_KEEP.

    A rotated token used again after that is still a reuse: check_refresh
    finds its family from the secret.
    """
    cutoff = auth.stamp(moment - KEEP_FOR)
    ended = [
        row["id"]
        for row in connection.execute("SELECT id FROM token WHERE source = 'oauth' AND expires_at < ?", (cutoff,))
    ]
    for token_id in ended:
        connection.execute("DELETE FROM grant_token WHERE token_id = ?", (token_id,))
        connection.execute("DELETE FROM assertion_token WHERE token_id = ?", (token_id,))
        connection.execute("DELETE FROM token WHERE id = ?", (token_id,))
    connection.execute(
        """
        DELETE FROM refresh_token
        WHERE ends_at < ? OR revoked_at < ? OR rotated_at < ?
        """,
        (cutoff, cutoff, auth.stamp(moment - ROTATED_KEEP)),
    )


def _revoke_tokens_of(store, connection, column, value, now):
    """Revoke the access tokens linked by grant_token.column = value, and the refresh tokens with that column."""
    ids = [row["token_id"] for row in connection.execute(f"SELECT token_id FROM grant_token WHERE {column} = ?", (value,))]
    revoked = store._revoke_ids(connection, ids, now)
    connection.execute(f"UPDATE refresh_token SET revoked_at = ? WHERE {column} = ? AND revoked_at IS NULL", (now, value))
    return revoked


def end_family_of(store, connection, token_id, now):
    """End the refresh family that gave token_id, an MCP client's access token, inside the caller's transaction.

    So revoking that token ends the app's sign-in, rather than lasting until
    its next refresh. Returns whether there was a family.
    """
    row = connection.execute(
        "SELECT family FROM grant_token WHERE token_id = ? AND family IS NOT NULL", (token_id,)
    ).fetchone()
    if row is None:
        return False
    _revoke_tokens_of(store, connection, "family", row["family"], now)
    return True


def withdraw(store, grant_id, actor):
    """Withdraw a grant and revoke every token it gave. Returns how many tokens were revoked, or None if no live grant."""
    now = auth.stamp(_now())

    def work(connection):
        row = connection.execute(
            "SELECT * FROM oauth_grant WHERE id = ? AND withdrawn_at IS NULL", (grant_id,)
        ).fetchone()
        if row is None:
            return None
        connection.execute(
            "UPDATE oauth_grant SET withdrawn_at = ?, withdrawn_by = ? WHERE id = ?", (now, actor, grant_id)
        )
        revoked = _revoke_tokens_of(store, connection, "grant_id", grant_id, now)
        members.add_audit(
            connection, actor, "mcp_client_withdrawn", row["client_id"], {"person": row["person"], "grant": grant_id, "tokens": revoked}
        )
        return revoked

    return store._transaction(work, "could not withdraw the grant")


def withdraw_person(connection, person, actor):
    """Withdraw every grant of person, end their refresh tokens, and forget their consent cookies.

    Inside the caller's transaction. Their access tokens are the caller's to
    revoke (members.remove revokes them all). Returns how many grants.
    """
    now = auth.stamp(_now())
    connection.execute("DELETE FROM consent_cookie WHERE person = ?", (person,))
    end_refresh_of_person(connection, person)
    return connection.execute(
        "UPDATE oauth_grant SET withdrawn_at = ?, withdrawn_by = ? WHERE person = ? AND withdrawn_at IS NULL",
        (now, actor, person),
    ).rowcount


def end_refresh_of_person(connection, person):
    """Revoke every refresh token of person, inside the caller's transaction (sign out everywhere)."""
    return connection.execute(
        "UPDATE refresh_token SET revoked_at = ? WHERE person = ? AND revoked_at IS NULL", (utc_now(), person)
    ).rowcount


def withdraw_client(store, connection, client_id, actor):
    """Withdraw every grant of a client, revoking its tokens and refresh tokens, inside the caller's transaction."""
    now = auth.stamp(_now())
    ids = [
        row["id"]
        for row in connection.execute(
            "SELECT id FROM oauth_grant WHERE client_id = ? AND withdrawn_at IS NULL", (client_id,)
        )
    ]
    for grant_id in ids:
        connection.execute(
            "UPDATE oauth_grant SET withdrawn_at = ?, withdrawn_by = ? WHERE id = ?", (now, actor, grant_id)
        )
        _revoke_tokens_of(store, connection, "grant_id", grant_id, now)
    connection.execute("UPDATE refresh_token SET revoked_at = ? WHERE client_id = ? AND revoked_at IS NULL", (now, client_id))
    # Tokens from ID-JAGs have no grant.
    store._revoke_ids(
        connection,
        [row["token_id"] for row in connection.execute("SELECT token_id FROM assertion_token WHERE client_id = ?", (client_id,))],
        now,
    )
    return len(ids)


def _family_in(secret):
    """The family a refresh token secret names (amr_<family hex>_<random>), or None."""
    if not isinstance(secret, str) or not secret.startswith(REFRESH_PREFIX):
        return None
    named = secret[len(REFRESH_PREFIX) : len(REFRESH_PREFIX) + FAMILY_HEX]
    if len(named) != FAMILY_HEX or secret[len(REFRESH_PREFIX) + FAMILY_HEX : len(REFRESH_PREFIX) + FAMILY_HEX + 1] != "_":
        return None
    if any(ch not in "0123456789abcdef" for ch in named):
        return None
    return "fam_" + named


def _reused(store, connection, family, person, client_id, now):
    _revoke_tokens_of(store, connection, "family", family, now)
    members.add_audit(connection, person, "refresh_reused", client_id, {"family": family})


def check_refresh(store, secret, client_id):
    """Whether a refresh token can be used now: (row, None), else (row or None, reason). It isn't spent here.

    reason: unknown (no such token for this client), revoked, ended (its
    family's lifetime is over), or reused (rotated already: the whole family
    and its access tokens are revoked now). A token whose rotated row was
    swept is still caught: its secret names its family, and a family still
    alive means it was used before.
    issue() spends it, in the transaction that makes its successor.
    """
    if not isinstance(secret, str) or not secret.startswith(REFRESH_PREFIX):
        return None, "unknown"
    now = auth.stamp(_now())

    def work(connection):
        row = connection.execute("SELECT * FROM refresh_token WHERE hash = ?", (auth.hash_secret(secret),)).fetchone()
        if row is None:
            family = _family_in(secret)
            head = None
            if family is not None:
                head = connection.execute(
                    """
                    SELECT * FROM refresh_token
                    WHERE family = ? AND client_id = ? AND rotated_at IS NULL AND revoked_at IS NULL
                    """,
                    (family, client_id),
                ).fetchone()
            if head is None:
                return None, "unknown"
            _reused(store, connection, family, head["person"], client_id, now)
            return None, "reused"
        if row["client_id"] != client_id:
            return None, "unknown"
        found = dict(row)
        found["scopes"] = tuple(json.loads(found["scopes"]))
        if row["revoked_at"] is not None:
            return found, "revoked"
        if row["rotated_at"] is not None:
            _reused(store, connection, row["family"], row["person"], client_id, now)
            return found, "reused"
        if row["ends_at"] is not None and row["ends_at"] <= now:
            return found, "ended"
        return found, None

    return store._transaction(work, "could not check the refresh token")


def issue(store, grant, token_id, client_id, scopes, ends_at, used=None):
    """The last step of an MCP client's token request, in one transaction: ((refresh secret, family), None).

    For a code exchange (used None) it starts a family; for a refresh, used
    is check_refresh's row, which is spent here, and its successor joins its
    family. Either way token_id, the access token just made, is linked.

    In the time since the request's checks, the grant may have been
    withdrawn, the person signed out or removed, the client blocked, the
    family revoked, or the refresh token used by another request. Then the
    answer is (None, reason) — reused, revoked or withdrawn — and token_id
    is revoked, with the family when there is one.
    """
    family = used["family"] if used is not None else "fam_" + secrets.token_hex(FAMILY_HEX // 2)
    secret = REFRESH_PREFIX + family[len("fam_") :] + "_" + secrets.token_urlsafe(32)
    moment = _now()
    now = auth.stamp(moment)

    def refused(connection, reason):
        store._revoke_ids(connection, [token_id], now)
        if used is not None:
            _revoke_tokens_of(store, connection, "family", family, now)
        return None, reason

    def work(connection):
        _sweep(store, connection, moment)
        if used is not None:
            spent = connection.execute(
                "UPDATE refresh_token SET rotated_at = ? WHERE hash = ? AND rotated_at IS NULL AND revoked_at IS NULL",
                (now, used["hash"]),
            ).rowcount
            if not spent:
                row = connection.execute("SELECT revoked_at FROM refresh_token WHERE hash = ?", (used["hash"],)).fetchone()
                if row is not None and row["revoked_at"] is None:
                    # Another request spent it first: a reuse.
                    _reused(store, connection, family, used["person"], client_id, now)
                    return refused(connection, "reused")
                return refused(connection, "revoked")
            ended = connection.execute(
                "SELECT 1 FROM refresh_token WHERE family = ? AND revoked_at IS NOT NULL LIMIT 1", (family,)
            ).fetchone()
            if ended is not None:
                return refused(connection, "revoked")
        live = connection.execute("SELECT 1 FROM oauth_grant WHERE id = ? AND withdrawn_at IS NULL", (grant["id"],)).fetchone()
        if live is None:
            return refused(connection, "withdrawn")
        made = connection.execute("SELECT 1 FROM token WHERE id = ? AND revoked_at IS NULL", (token_id,)).fetchone()
        if made is None:
            # Revoked already: the person was signed out everywhere, or removed, meanwhile.
            return refused(connection, "revoked")
        connection.execute(
            """
            INSERT INTO refresh_token (hash, family, grant_id, client_id, person, scopes, created_at, ends_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (auth.hash_secret(secret), family, grant["id"], client_id, grant["person"], json.dumps(list(scopes)), now, ends_at),
        )
        connection.execute(
            "INSERT OR REPLACE INTO grant_token (token_id, grant_id, family) VALUES (?, ?, ?)", (token_id, grant["id"], family)
        )
        connection.execute("UPDATE oauth_grant SET used_at = ? WHERE id = ?", (now, grant["id"]))
        return (secret, family), None

    return store._transaction(work, "could not issue the refresh token")


def end_family(store, family):
    """Revoke a refresh family and the access tokens it gave."""
    now = auth.stamp(_now())
    store._transaction(lambda connection: _revoke_tokens_of(store, connection, "family", family, now), "could not end the family")


def refresh_of(store, secret):
    """A refresh token's family and client, as {"family", "client_id"}, or None."""
    if not isinstance(secret, str) or not secret.startswith(REFRESH_PREFIX):
        return None

    def work(connection):
        row = connection.execute(
            "SELECT family, client_id FROM refresh_token WHERE hash = ?", (auth.hash_secret(secret),)
        ).fetchone()
        return None if row is None else dict(row)

    return _read(store, work, None)


def client_of_token(store, token_id):
    """The client an MCP access token was issued to, through its grant, or None."""

    def work(connection):
        row = connection.execute(
            "SELECT g.client_id FROM grant_token t JOIN oauth_grant g ON g.id = t.grant_id WHERE t.token_id = ? "
            "UNION ALL SELECT client_id FROM assertion_token WHERE token_id = ?",
            (token_id, token_id),
        ).fetchone()
        return None if row is None else row["client_id"]

    return _read(store, work, None)


def spend_assertion(store, jti, expires_at, token_id, client_id, person):
    """Spend an ID-JAG's jti and link the token it gave to its client, in one transaction. None, or why not.

    jti is kept until expires_at, the assertion's own end, which the token
    endpoint already checked; older ones are dropped here, and MCP tokens
    swept as issue sweeps them. In the time since the request's checks, the
    client may have been blocked or removed, or the person signed out
    everywhere or removed. Then token_id is revoked, and the answer is
    "replay", "client" or "revoked".
    """
    moment = _now()
    now = auth.stamp(moment)

    def work(connection):
        _sweep(store, connection, moment)
        connection.execute("DELETE FROM assertion_seen WHERE expires_at < ?", (auth.stamp(moment - timedelta(minutes=5)),))
        reason = None
        if connection.execute("SELECT 1 FROM assertion_seen WHERE jti = ?", (jti,)).fetchone() is not None:
            reason = "replay"
        else:
            connection.execute("INSERT INTO assertion_seen (jti, expires_at) VALUES (?, ?)", (jti, expires_at))
            client = connection.execute("SELECT status FROM oauth_client WHERE client_id = ?", (client_id,)).fetchone()
            member = connection.execute("SELECT status FROM member WHERE person = ?", (person,)).fetchone()
            made = connection.execute("SELECT 1 FROM token WHERE id = ? AND revoked_at IS NULL", (token_id,)).fetchone()
            if client is None or client["status"] == "blocked":
                reason = "client"
            elif member is None or member["status"] != "active" or made is None:
                reason = "revoked"
        if reason is not None:
            store._revoke_ids(connection, [token_id], now)
            return reason
        connection.execute("INSERT INTO assertion_token (token_id, client_id) VALUES (?, ?)", (token_id, client_id))
        return None

    return store._transaction(work, "could not record the assertion")


def live(store, grant_id):
    """A grant by id, if not withdrawn."""

    def work(connection):
        row = connection.execute("SELECT * FROM oauth_grant WHERE id = ? AND withdrawn_at IS NULL", (grant_id,)).fetchone()
        return None if row is None else dict(row)

    return _read(store, work, None)


def for_person(store, person):
    """person's live grants, newest approval first."""

    def work(connection):
        return [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM oauth_grant WHERE person = ? AND withdrawn_at IS NULL ORDER BY approved_at DESC", (person,)
            )
        ]

    return _read(store, work, [])


def new_cookie(store, person):
    """A __Host-am_consent value for person. Only its hash is kept."""
    value = secrets.token_urlsafe(32)
    now = _now()

    def work(connection):
        connection.execute("DELETE FROM consent_cookie WHERE expires_at < ?", (auth.stamp(now),))
        connection.execute(
            "INSERT INTO consent_cookie (hash, person, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (auth.hash_secret(value), person, auth.stamp(now), auth.stamp(now + COOKIE_FOR)),
        )

    store._transaction(work, "could not remember the approval")
    return value


def cookie_person(store, value):
    """The person this browser's __Host-am_consent belongs to, or None."""
    if not value or not isinstance(value, str):
        return None

    def work(connection):
        row = connection.execute(
            "SELECT person FROM consent_cookie WHERE hash = ? AND expires_at > ?", (auth.hash_secret(value), utc_now())
        ).fetchone()
        return None if row is None else row["person"]

    return _read(store, work, None)

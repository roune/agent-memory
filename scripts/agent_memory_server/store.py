"""The server's memories.sqlite: store_core.Store plus what only the server does.

- write_memory: insert a new approved memory, or say it is an identical resend
  or a conflict. A kept memory is never edited through the API.
- memory_embedding: which rows each collection holds, so each collection knows
  what it is missing.
- embedding_state: the one active embedder and its collection.
- import_rows: the bulk upsert behind /v1/admin/import, newer updated_at wins.
- token: hashed bearer tokens, their scopes and identity (auth.py).
- member, signin_identity, signin_setting and audit: the people who sign in
  with the organization's provider, and the rules (members.py).
- oauth_pending and oauth_code: sign-ins in progress and authorization
  codes (oauth_store.py).
- browser_session: who each browser signed in as (browser_session.py).

Standard library only.
"""

import json
import sqlite3
from datetime import datetime, timedelta

from store_core import (
    COPY_COLUMNS,
    CONTENT_COLUMNS,
    Store,
    StoreError,
    _commits_by_id,
    _sha,
    _sync_fts,
    _text,
    _write_commits,
    document_from_row,
    fts_query,
    hit_from_row,
    normalize_document,
    utc_now,
)

from agent_memory_server import auth, browser_session, clients, grants, members, oauth_store

# Compared for an identical resend. superseded_by is left out: the server sets
# it on the old row when a newer memory supersedes it, so a resend of the old
# memory still matches.
_SAME_COLUMNS = tuple(name for name in CONTENT_COLUMNS if name != "superseded_by")

STATE_FIELDS = ("provider", "model", "revision", "dimension", "distance", "collection")
# How long recording a token's use waits for the write lock before it gives up.
TOUCH_WAIT_MS = 250


def _value(value):
    return "" if value is None else value


def later_than(stamp, previous):
    """stamp, or a microsecond after previous when stamp isn't later.

    Timestamps have one-second resolution, so a supersede in the same second
    as the old row's last write would leave its updated_at unchanged. Then an
    embed that read the old row just before could still mark its stale
    payload as current. A changed updated_at makes that mark miss.
    """
    if not previous or stamp > previous:
        return stamp
    try:
        return (datetime.fromisoformat(previous) + timedelta(microseconds=1)).isoformat()
    except ValueError:
        return stamp


class ServerStore(Store):
    EXTRA_SCHEMA = members.SCHEMA + oauth_store.SCHEMA + browser_session.SCHEMA + grants.SCHEMA + clients.SCHEMA

    def _transaction(self, work, message):
        try:
            with self._connection(create=True) as connection:
                connection.execute("BEGIN IMMEDIATE")
                result = work(connection)
                connection.execute("COMMIT")
                return result
        except sqlite3.Error as error:
            raise StoreError(f"{message}: {error}") from error

    def write_memory(self, document, written_by):
        """Keep a new approved memory. Returns (outcome, stored).

        outcome is "created", "unchanged" (an identical resend: nothing is
        written), or "conflict" (that id holds different content, which stays).
        stored is the row as it now is, in the shape get_memory returns, plus
        updated_at.
        """
        row = normalize_document(document, utc_now())

        def work(connection):
            current = connection.execute("SELECT * FROM memory WHERE id = ?", (row["id"],)).fetchone()
            if current is not None:
                commits = _commits_by_id(connection, [row["id"]])[row["id"]]
                same = commits == row["commits"] and all(
                    _value(current[name]) == _value(row[name]) for name in _SAME_COLUMNS
                )
                return ("unchanged" if same else "conflict"), current, commits
            columns = ", ".join((*COPY_COLUMNS, "written_by"))
            marks = ", ".join("?" for _ in range(len(COPY_COLUMNS) + 1))
            connection.execute(
                f"INSERT INTO memory ({columns}) VALUES ({marks})",
                [*(row[name] for name in COPY_COLUMNS), written_by],
            )
            _write_commits(connection, row["id"], row["commits"])
            _sync_fts(connection, row, is_insert=True)
            old = None
            if row["supersedes"]:
                old = connection.execute(
                    "SELECT updated_at FROM memory WHERE id = ?", (row["supersedes"],)
                ).fetchone()
            if old is not None:
                connection.execute(
                    "UPDATE memory SET superseded_by = ?, updated_at = ? WHERE id = ?",
                    (row["id"], later_than(row["updated_at"], old["updated_at"]), row["supersedes"]),
                )
                # Its payload changed, so every collection embeds it again.
                connection.execute("DELETE FROM memory_embedding WHERE memory_id = ?", (row["supersedes"],))
            current = connection.execute("SELECT * FROM memory WHERE id = ?", (row["id"],)).fetchone()
            return "created", current, row["commits"]

        outcome, current, commits = self._transaction(work, "could not store memory")
        stored = hit_from_row(current, commits)
        stored["updated_at"] = current["updated_at"]
        return outcome, stored

    def import_rows(self, documents, rejections, written_by):
        """Upsert full rows that keep their id, person and updated_at. A newer updated_at wins.

        Returns {"written": n, "skipped": n, "rejections": n, "newer": [ids]}. newer lists
        the skipped rows the server holds at a later updated_at than the one sent,
        such as a row superseded since an earlier import, so migrate can tell
        them from rows that differ.
        """
        columns = ", ".join((*COPY_COLUMNS, "written_by"))
        marks = ", ".join("?" for _ in range(len(COPY_COLUMNS) + 1))
        assignments = ", ".join(
            f"{name}=excluded.{name}" for name in (*COPY_COLUMNS, "written_by") if name != "id"
        )
        sql = f"""
            INSERT INTO memory ({columns}) VALUES ({marks})
            ON CONFLICT(id) DO UPDATE SET {assignments}
            WHERE excluded.updated_at > memory.updated_at
        """

        def work(connection):
            written = 0
            newer = []
            for document in documents:
                row = normalize_document(document, _text(document.get("updated_at")))
                cursor = connection.execute(sql, [*(row[name] for name in COPY_COLUMNS), written_by])
                if cursor.rowcount:
                    _write_commits(connection, row["id"], row["commits"])
                    _sync_fts(connection, row)
                    written += 1
                    continue
                held = connection.execute("SELECT updated_at FROM memory WHERE id = ?", (row["id"],)).fetchone()
                if held is not None and held[0] > row["updated_at"] and row["id"] not in newer:
                    newer.append(row["id"])
            added = 0
            for rejection in rejections:
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO rejected_commit (repo, sha, rejected_at) VALUES (?, ?, ?)",
                    (_text(rejection["repo"]), _sha(rejection["sha"]), _text(rejection.get("rejected_at")) or utc_now()),
                )
                added += cursor.rowcount
            return {"written": written, "skipped": len(documents) - written, "rejections": added, "newer": newer}

        return self._transaction(work, "could not import")

    def pending_for(self, collection, limit=None):
        """Rows the collection lacks, or holds at an older updated_at, oldest first."""
        sql = """
            SELECT m.* FROM memory m
            LEFT JOIN memory_embedding e ON e.memory_id = m.id AND e.collection = ?
            WHERE e.memory_id IS NULL OR e.updated_at < m.updated_at
            ORDER BY m.updated_at, m.id
        """
        params = [collection]
        if limit:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self._connection(create=False) as connection:
            if connection is None:
                return []
            rows = connection.execute(sql, params).fetchall()
            commits = _commits_by_id(connection, [row["id"] for row in rows])
        return [document_from_row(row, commits[row["id"]]) for row in rows]

    def count_pending(self, collection):
        with self._connection(create=False) as connection:
            if connection is None:
                return 0
            return connection.execute(
                """
                SELECT count(*) FROM memory m
                LEFT JOIN memory_embedding e ON e.memory_id = m.id AND e.collection = ?
                WHERE e.memory_id IS NULL OR e.updated_at < m.updated_at
                """,
                (collection,),
            ).fetchone()[0]

    def mark_embedded_in(self, collection, pairs):
        """Record that the collection holds these rows, unless a row changed since it was read.

        Each entry is (memory_id, updated_at) or (memory_id, updated_at, chunk_count).
        """
        if not pairs:
            return

        def work(connection):
            for entry in pairs:
                if len(entry) == 3:
                    memory_id, updated_at, chunk_count = entry
                else:
                    memory_id, updated_at = entry
                    chunk_count = 1
                connection.execute(
                    """
                    INSERT INTO memory_embedding (memory_id, collection, updated_at, chunk_count)
                    SELECT id, ?, updated_at, ? FROM memory WHERE id = ? AND updated_at = ?
                    ON CONFLICT(memory_id, collection) DO UPDATE SET
                      updated_at = excluded.updated_at,
                      chunk_count = excluded.chunk_count
                    """,
                    (collection, max(int(chunk_count), 1), memory_id, updated_at),
                )

        self._transaction(work, "could not mark embedded")

    def expected_points(self, collection):
        """(embedded_rows, total_chunk_points) recorded for collection."""
        with self._connection(create=False) as connection:
            if connection is None:
                return 0, 0
            row = connection.execute(
                "SELECT count(*), COALESCE(SUM(chunk_count), 0) FROM memory_embedding WHERE collection = ?",
                (collection,),
            ).fetchone()
            return int(row[0]), int(row[1])

    def chunk_counts_for(self, collection, memory_ids):
        """{memory_id: chunk_count} already recorded for collection."""
        wanted = [memory_id for memory_id in dict.fromkeys(memory_ids) if memory_id]
        if not wanted:
            return {}
        with self._connection(create=False) as connection:
            if connection is None:
                return {}
            marks = ", ".join("?" for _ in wanted)
            rows = connection.execute(
                f"SELECT memory_id, chunk_count FROM memory_embedding WHERE collection = ? AND memory_id IN ({marks})",
                [collection, *wanted],
            ).fetchall()
            return {row["memory_id"]: int(row["chunk_count"]) for row in rows}

    def search_fts(self, query, limit=40, **filters):
        """Lexical FTS5 search, ordered best BM25 match first. Returns [document_id, ...]."""
        match = fts_query(query)
        if not match:
            return []
        clauses = ["memory_fts MATCH ?"]
        params = [match]
        for name in ("repo", "domain", "kind", "org", "team", "person"):
            value = filters.get(name)
            if value:
                clauses.append(f"m.{name} = ?")
                params.append(value)
        where = " AND ".join(clauses)
        sql = f"""
            SELECT f.memory_id
            FROM memory_fts f
            JOIN memory m ON m.id = f.memory_id
            WHERE {where}
            ORDER BY bm25(memory_fts) ASC, m.occurred_at DESC, m.id DESC
            LIMIT ?
        """
        with self._connection(create=False) as connection:
            if connection is None:
                return []
            try:
                rows = connection.execute(sql, [*params, max(int(limit), 1)]).fetchall()
            except sqlite3.Error as error:
                raise StoreError(f"lexical search failed: {error}") from error
        return [row["memory_id"] for row in rows]

    def is_embedded(self, memory_id, collection):
        with self._connection(create=False) as connection:
            if connection is None:
                return False
            found = connection.execute(
                """
                SELECT 1 FROM memory m JOIN memory_embedding e
                  ON e.memory_id = m.id AND e.collection = ? AND e.updated_at >= m.updated_at
                WHERE m.id = ?
                """,
                (collection, memory_id),
            ).fetchone()
        return found is not None

    def forget_collection(self, collection):
        """Drop the bookkeeping of a collection that was deleted from Qdrant."""
        self._transaction(
            lambda connection: connection.execute(
                "DELETE FROM memory_embedding WHERE collection = ?", (collection,)
            ),
            "could not forget collection",
        )

    def count_memories(self):
        with self._connection(create=False) as connection:
            if connection is None:
                return 0
            return connection.execute("SELECT count(*) FROM memory").fetchone()[0]

    def repo_counts(self):
        """[{repo, memories, last_occurred_at}] for each repo that has a memory, by repo. Reads only.

        The (repo, occurred_at) index covers this, so it doesn't read the rows."""
        with self._connection(create=False) as connection:
            if connection is None:
                return []
            rows = connection.execute(
                "SELECT repo, count(*), max(occurred_at) FROM memory GROUP BY repo ORDER BY repo"
            ).fetchall()
        return [{"repo": repo, "memories": count, "last_occurred_at": last} for repo, count, last in rows]

    def memories_by_ids(self, ids):
        """{id: row in get_memory's shape} for the ids that exist. Reads only.

        Search reads its hits back from here, so text and superseded_by come
        from SQLite, not from a point that may still be waiting to be embedded.
        """
        wanted = [memory_id for memory_id in dict.fromkeys(ids) if memory_id]
        if not wanted:
            return {}
        with self._connection(create=False) as connection:
            if connection is None:
                return {}
            marks = ", ".join("?" for _ in wanted)
            rows = connection.execute(f"SELECT * FROM memory WHERE id IN ({marks})", wanted).fetchall()
            commits = _commits_by_id(connection, [row["id"] for row in rows])
        return {row["id"]: hit_from_row(row, commits[row["id"]]) for row in rows}

    def embedding_state(self):
        """The active embedder and its collection, or None before the first one."""
        with self._connection(create=False) as connection:
            if connection is None:
                return None
            row = connection.execute("SELECT * FROM embedding_state WHERE id = 1").fetchone()
        if row is None:
            return None
        return {name: row[name] for name in (*STATE_FIELDS, "activated_at")}

    def set_embedding_state(self, description):
        """Make this embedder and collection the active one."""
        values = [description[name] for name in STATE_FIELDS]
        self._transaction(
            lambda connection: connection.execute(
                f"""
                INSERT INTO embedding_state (id, {", ".join(STATE_FIELDS)}, activated_at)
                VALUES (1, {", ".join("?" for _ in STATE_FIELDS)}, ?)
                ON CONFLICT(id) DO UPDATE SET
                  {", ".join(f"{name}=excluded.{name}" for name in STATE_FIELDS)},
                  activated_at=excluded.activated_at
                """,
                [*values, utc_now()],
            ),
            "could not record the embedder",
        )

    # Tokens. Secrets are never stored: only their sha256 (auth.hash_secret).

    def create_token(
        self,
        person,
        org,
        team,
        scopes,
        allowed_orgs=(),
        allowed_teams=(),
        label="",
        parent_id=None,
        same_person=False,
        expires_at=None,
        resource=None,
        source=None,
        actor=None,
        audit=True,
    ):
        """Mint a token. Returns (token id, secret); the secret is not kept.

        A top-level hand-made token for a person who already has an active
        one, or whose name is a member's, is refused unless same_person, so
        two people can't share a name by accident. Sign-in tokens skip that
        check: a member signs in from several machines, under the name their
        membership gave them. A child with the label of an active sibling
        revokes it.
        source defaults to child for a child and manual otherwise; resource is
        a path (auth.clean_resource); expires_at is an ISO time or None.
        The audit log records it under actor: host for the host's commands,
        the person otherwise. audit=False leaves it out, for the hourly
        access tokens an MCP client's refresh makes.
        """
        source = source or ("child" if parent_id is not None else "manual")
        if source not in auth.SOURCES:
            raise ValueError(f"unknown token source {source!r}")
        resource = auth.clean_resource(resource)
        if expires_at is not None:
            expires_at = auth.stamp(auth.parse_time(expires_at))
        secret = auth.new_secret()
        token_id = auth.new_token_id()
        stamp = utc_now()

        def work(connection):
            if parent_id is None and not same_person and source not in members.SIGNIN_SOURCES:
                taken = connection.execute(
                    """
                    SELECT id FROM token WHERE person = ? AND parent_id IS NULL AND revoked_at IS NULL
                      AND (expires_at IS NULL OR expires_at > ?) LIMIT 1
                    """,
                    (person, stamp),
                ).fetchone()
                if taken is not None:
                    raise auth.AuthError(
                        409,
                        f"{person} already has an active token ({taken['id']}). Pass --same-person if this is "
                        "the same person's second token, or choose another name.",
                    )
                member = connection.execute("SELECT email FROM member WHERE person = ?", (person,)).fetchone()
                if member is not None:
                    raise auth.AuthError(
                        409,
                        f"{person} is the member {member['email']}. Pass --same-person if this token is for them, "
                        "or choose another name.",
                    )
            if parent_id is not None and label:
                replaced = [
                    row["id"]
                    for row in connection.execute(
                        "SELECT id FROM token WHERE parent_id = ? AND label = ? AND revoked_at IS NULL",
                        (parent_id, label),
                    )
                ]
                self._revoke_ids(connection, replaced, stamp)
                for old_id in replaced:
                    members.add_audit(
                        connection, actor or person, "token_revoked", old_id, {"replaced_by": token_id, "label": label}
                    )
            connection.execute(
                """
                INSERT INTO token (id, hash, parent_id, label, person, org, team,
                                   allowed_orgs, allowed_teams, scopes, created_at,
                                   expires_at, resource, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    token_id,
                    auth.hash_secret(secret),
                    parent_id,
                    label,
                    person,
                    org,
                    team,
                    json.dumps(list(allowed_orgs)),
                    json.dumps(list(allowed_teams)),
                    json.dumps(list(scopes)),
                    stamp,
                    expires_at,
                    resource,
                    source,
                ),
            )
            if audit:
                members.add_audit(
                    connection,
                    actor or ("host" if source == "manual" else person),
                    "token_created",
                    token_id,
                    {"person": person, "source": source, "scopes": list(scopes), "parent": parent_id, "label": label},
                )

        self._transaction(work, "could not create the token")
        return token_id, secret

    @staticmethod
    def _revoke_ids(connection, ids, stamp):
        """Revoke these tokens and every descendant. Returns how many were active."""
        count = 0
        pending = list(ids)
        while pending:
            token_id = pending.pop()
            cursor = connection.execute(
                "UPDATE token SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (stamp, token_id)
            )
            count += cursor.rowcount
            pending.extend(row["id"] for row in connection.execute("SELECT id FROM token WHERE parent_id = ?", (token_id,)))
        return count

    def revoke_token(self, token_id, actor="host"):
        """Revoke a token and its children. Returns how many were revoked; 0 when none was active.

        An MCP client's access token ends its refresh family too, so the app's
        sign-in ends now rather than at its next refresh.
        """

        def work(connection):
            stamp = utc_now()
            count = self._revoke_ids(connection, [token_id], stamp)
            grants.end_family_of(self, connection, token_id, stamp)
            if count:
                members.add_audit(connection, actor, "token_revoked", token_id, {"revoked": count})
            return count

        return self._transaction(work, "could not revoke the token")

    def revoke_person(self, person, actor="host"):
        """Revoke every active token of this person, their children, and their MCP clients' refresh tokens.

        Returns how many tokens were revoked.
        """
        def work(connection):
            ids = [
                row["id"]
                for row in connection.execute(
                    "SELECT id FROM token WHERE person = ? AND revoked_at IS NULL ORDER BY created_at, id", (person,)
                )
            ]
            count = self._revoke_ids(connection, ids, utc_now())
            # An MCP client would otherwise refresh its way back in.
            grants.end_refresh_of_person(connection, person)
            if count:
                members.add_audit(connection, actor, "tokens_revoked", person, {"revoked": count})
            return count

        return self._transaction(work, "could not revoke the tokens")

    def token_used(self, token_id, now=None):
        """Record a use in last_used_at, at most once per auth.TOUCH_EVERY. Returns whether it wrote.

        It waits at most TOUCH_WAIT for the write lock, since a read is
        waiting on it; StoreError when it can't write.
        """
        moment = auth.parse_time(now) if now else None
        moment = moment or auth.parse_time(utc_now())
        cutoff = auth.stamp(moment - auth.TOUCH_EVERY)
        connection = self._open()
        try:
            connection.execute(f"PRAGMA busy_timeout = {TOUCH_WAIT_MS}")
            return bool(
                connection.execute(
                    "UPDATE token SET last_used_at = ? WHERE id = ? AND (last_used_at IS NULL OR last_used_at <= ?)",
                    (auth.stamp(moment), token_id, cutoff),
                ).rowcount
            )
        except sqlite3.Error as error:
            raise StoreError(f"could not record the token's use: {error}") from error
        finally:
            connection.close()

    def token_for_secret(self, secret, include_expired=False):
        """The token with this secret, unless it or its parent is revoked or expired; else None.

        The row carries its parent's expires_at as parent_expires_at, its
        parent's source as parent_source, and the person's membership, for
        members.live_caller. Only the request check passes include_expired,
        to answer 401 with code expired (auth.check_live) rather than
        "unknown"; every other lookup gets None for an expired token.
        """
        with self._connection(create=False) as connection:
            if connection is None:
                return None
            row = connection.execute(
                """
                SELECT t.*, p.expires_at AS parent_expires_at, p.source AS parent_source,
                       m.role AS member_role, m.team AS member_team, m.other_teams AS member_other_teams,
                       m.status AS member_status
                FROM token t LEFT JOIN token p ON p.id = t.parent_id LEFT JOIN member m ON m.person = t.person
                WHERE t.hash = ? AND t.revoked_at IS NULL
                  AND (t.parent_id IS NULL OR (p.id IS NOT NULL AND p.revoked_at IS NULL))
                """,
                (auth.hash_secret(secret),),
            ).fetchone()
        if row is None:
            return None
        row = dict(row)
        return row if include_expired or not auth.is_expired(row) else None

    def list_tokens(self):
        """Every token, oldest first, without hashes."""
        with self._connection(create=False) as connection:
            if connection is None:
                return []
            rows = connection.execute(
                """
                SELECT t.id, t.parent_id, t.label, t.person, t.org, t.team, t.allowed_orgs, t.allowed_teams,
                       t.scopes, t.created_at, t.revoked_at, t.expires_at, t.resource, t.source, t.last_used_at,
                       p.expires_at AS parent_expires_at
                FROM token t LEFT JOIN token p ON p.id = t.parent_id ORDER BY t.created_at, t.id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def count_active_tokens(self):
        with self._connection(create=False) as connection:
            if connection is None:
                return 0
            return connection.execute(
                "SELECT count(*) FROM token WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)",
                (utc_now(),),
            ).fetchone()[0]

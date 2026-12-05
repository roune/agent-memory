"""The approved-memory store, on one SQLite file at a path you give it.

This module knows nothing about ~/.config, per-repo mode, or Qdrant. The
laptop's memory_store.py resolves which file to open and calls Store. The
server opens its own file with the same class, so both use one schema and one
set of queries.
"""

import contextlib
import os
import re
import sqlite3
import stat
import threading
import weakref
from datetime import datetime, timezone
from pathlib import Path

COPY_COLUMNS = (
    "id",
    "kind",
    "domain",
    "repo",
    "tool",
    "session_id",
    "text",
    "commit_sha",
    "pull_request",
    "org",
    "team",
    "person",
    "occurred_at",
    "record",
    "subject",
    "alarm",
    "look_at",
    "supersedes",
    "superseded_by",
    "updates",
    "updated_at",
)


CONTENT_COLUMNS = tuple(name for name in COPY_COLUMNS if name != "updated_at")


OPTIONAL_FIELDS = (
    "record",
    "subject",
    "alarm",
    "look_at",
    "supersedes",
    "superseded_by",
    "updates",
)


SCHEMA = """
CREATE TABLE IF NOT EXISTS memory (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  domain TEXT NOT NULL,
  repo TEXT NOT NULL,
  tool TEXT NOT NULL,
  session_id TEXT NOT NULL,
  text TEXT NOT NULL,
  commit_sha TEXT NOT NULL DEFAULT '',
  pull_request INTEGER,
  org TEXT NOT NULL,
  team TEXT NOT NULL,
  person TEXT NOT NULL,
  occurred_at TEXT,
  record TEXT NOT NULL DEFAULT '',
  subject TEXT NOT NULL DEFAULT '',
  alarm TEXT NOT NULL DEFAULT '',
  look_at TEXT NOT NULL DEFAULT '',
  supersedes TEXT NOT NULL DEFAULT '',
  superseded_by TEXT NOT NULL DEFAULT '',
  updates TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL,
  embedded_at TEXT,
  flushed_at TEXT,
  written_by TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS memory_team_occurred ON memory (team, occurred_at);
CREATE INDEX IF NOT EXISTS memory_org_occurred ON memory (org, occurred_at);
CREATE INDEX IF NOT EXISTS memory_repo_occurred ON memory (repo, occurred_at);
CREATE INDEX IF NOT EXISTS memory_commit_sha ON memory (commit_sha);
CREATE TABLE IF NOT EXISTS memory_commit (
  memory_id TEXT NOT NULL,
  sha TEXT NOT NULL,
  position INTEGER NOT NULL,
  PRIMARY KEY (memory_id, sha)
);
CREATE INDEX IF NOT EXISTS memory_commit_by_sha ON memory_commit (sha);
CREATE TABLE IF NOT EXISTS rejected_commit (
  repo TEXT NOT NULL,
  sha TEXT NOT NULL,
  rejected_at TEXT NOT NULL,
  PRIMARY KEY (repo, sha)
);
CREATE TABLE IF NOT EXISTS embedding_state (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  revision TEXT NOT NULL,
  dimension INTEGER NOT NULL,
  distance TEXT NOT NULL,
  collection TEXT NOT NULL,
  activated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_embedding (
  memory_id TEXT NOT NULL,
  collection TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  chunk_count INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (memory_id, collection)
);
CREATE INDEX IF NOT EXISTS memory_embedding_by_collection ON memory_embedding (collection);
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
  memory_id UNINDEXED,
  text,
  subject,
  alarm,
  look_at,
  repo,
  tokenize = 'unicode61 tokenchars ''_'''
);
CREATE TABLE IF NOT EXISTS token (
  id TEXT PRIMARY KEY,
  hash TEXT NOT NULL UNIQUE,
  parent_id TEXT,
  label TEXT NOT NULL DEFAULT '',
  person TEXT NOT NULL,
  org TEXT NOT NULL,
  team TEXT NOT NULL,
  allowed_orgs TEXT NOT NULL DEFAULT '[]',
  allowed_teams TEXT NOT NULL DEFAULT '[]',
  scopes TEXT NOT NULL,
  created_at TEXT NOT NULL,
  revoked_at TEXT,
  expires_at TEXT,
  resource TEXT,
  source TEXT NOT NULL DEFAULT 'manual',
  last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS token_parent ON token (parent_id);
CREATE INDEX IF NOT EXISTS token_person ON token (person);
"""


# 2: memory.pull_request and memory_commit.
# 3: memory.written_by, embedding_state and memory_embedding, for the server.
#    The server's token table (PR 2c) is new, so SCHEMA creates it; no bump.
# 4: memory_embedding.chunk_count and memory_fts (FTS5 lexical index).
# 5: token.expires_at, resource, source and last_used_at (docs/sso-plan.md, S1).
#    New tables need no bump: SCHEMA creates them. New columns do.
SCHEMA_VERSION = 5

# The columns version 5 adds to token, with their definitions for ALTER TABLE.
TOKEN_COLUMNS_V5 = (
    ("expires_at", "TEXT"),
    ("resource", "TEXT"),
    ("source", "TEXT NOT NULL DEFAULT 'manual'"),
    ("last_used_at", "TEXT"),
)


class StoreError(Exception):
    pass


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


BUSY_TIMEOUT_MS = 5000


def _configure(connection):
    connection.row_factory = sqlite3.Row
    connection.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA synchronous=NORMAL")
    return connection


def ensure_schema(connection):
    connection.execute("PRAGMA journal_mode=WAL")
    connection.executescript(SCHEMA)
    _migrate(connection)


def _file_key(path):
    try:
        info = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return (info.st_dev, info.st_ino)


def _close_conn(conn):
    try:
        conn.close()
    except Exception:
        pass


def _is_transient_lock_error(error):
    if not isinstance(error, sqlite3.OperationalError):
        return False
    message = str(error).lower()
    return "locked" in message or "busy" in message


class _Handle:
    """Thread-owned SQLite connection wrapper with checkout tracking and GC finalizer."""

    __slots__ = ("conn", "file_key", "gen", "in_use", "retired", "_finalizer", "__weakref__")

    def __init__(self, conn, file_key, gen):
        self.conn = conn
        self.file_key = file_key
        self.gen = gen
        self.in_use = False
        self.retired = False
        self._finalizer = weakref.finalize(self, _close_conn, conn)

    def close_now(self):
        self.retired = True
        self._finalizer()


def connect(path, create=True, init_schema=True):
    if not create and not path.is_file():
        raise FileNotFoundError(path)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False lets Store.close() on the main thread close
    # thread-local connections created by worker threads. Each thread still
    # uses only its own handle through Store._local.
    connection = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    try:
        _configure(connection)
        if init_schema:
            ensure_schema(connection)
    except BaseException:
        connection.close()
        raise
    return connection


def _migrate(connection):
    """Bring an older file up to date. Safe to run every time.

    Version 2 adds memory.pull_request and the memory_commit table, filled from
    each row's commit_sha. Version 3 adds memory.written_by; its tables come
    from SCHEMA. The laptop never writes them, so a v3 file still works with
    the v2 code. Version 4 adds memory_embedding.chunk_count and fills the
    memory_fts keyword index from every row. Version 5 adds the token columns
    the server's sign-in needs; an existing child token gets source 'child',
    every other row 'manual'. The laptop never reads the token table.
    """
    if connection.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
        return
    connection.execute("BEGIN IMMEDIATE")
    try:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version < SCHEMA_VERSION:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(memory)")}
            if version < 2:
                if "pull_request" not in columns:
                    connection.execute("ALTER TABLE memory ADD COLUMN pull_request INTEGER")
                connection.execute(
                    """
                    INSERT OR IGNORE INTO memory_commit (memory_id, sha, position)
                    SELECT id, lower(trim(commit_sha)), 0 FROM memory
                    WHERE length(trim(commit_sha)) >= 7
                    """
                )
            if "written_by" not in columns:
                connection.execute("ALTER TABLE memory ADD COLUMN written_by TEXT NOT NULL DEFAULT ''")
            if version < 4:
                embed_columns = {row[1] for row in connection.execute("PRAGMA table_info(memory_embedding)")}
                if "chunk_count" not in embed_columns:
                    connection.execute("ALTER TABLE memory_embedding ADD COLUMN chunk_count INTEGER NOT NULL DEFAULT 1")
                connection.execute("DELETE FROM memory_fts")
                connection.execute(
                    """
                    INSERT INTO memory_fts (rowid, memory_id, text, subject, alarm, look_at, repo)
                    SELECT rowid, id, text, subject, alarm, look_at, repo FROM memory
                    """
                )
            if version < 5:
                token_columns = {row[1] for row in connection.execute("PRAGMA table_info(token)")}
                for name, definition in TOKEN_COLUMNS_V5:
                    if name not in token_columns:
                        connection.execute(f"ALTER TABLE token ADD COLUMN {name} {definition}")
                if "source" not in token_columns:
                    connection.execute("UPDATE token SET source = 'child' WHERE parent_id IS NOT NULL")
            connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        connection.execute("COMMIT")
    except sqlite3.Error:
        connection.execute("ROLLBACK")
        raise


_HEX = frozenset("0123456789abcdef")


def _sha(value):
    text = _text(value).lower()
    if len(text) < 7 or any(char not in _HEX for char in text):
        return ""
    return text


def commit_list(document):
    """Every commit a document explains, oldest first, tip last.

    `commits` wins. A document with only `commit` (or `commit_sha`) has that one.
    """
    raw = document.get("commits")
    items = list(raw) if isinstance(raw, (list, tuple)) else []
    if not items:
        items = [document.get("commit") if "commit" in document else document.get("commit_sha")]
    found = []
    for item in items:
        sha = _sha(item)
        if sha and sha not in found:
            found.append(sha)
    return found


def _pull_request(value):
    if value is None or value == "":
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


_FTS_TOKEN_RE = re.compile(r"[\w.\-]+", flags=re.UNICODE)
MAX_FTS_TOKENS = 32


def fts_query(raw):
    """Turn arbitrary query text into a safe FTS5 MATCH expression, or "" when no tokens remain.

    Each token is double-quoted so FTS5 operators (AND, OR, NOT, NEAR) and
    punctuation like colons or hyphens stay literal. Joining with OR lets
    natural-language questions match via BM25 even when stop words are absent.
    """
    seen = []
    for match in _FTS_TOKEN_RE.findall(raw or ""):
        token = match.strip(".-")
        if not token:
            continue
        lowered = token.lower()
        if lowered not in seen:
            seen.append(lowered)
            if len(seen) >= MAX_FTS_TOKENS:
                break
    if not seen:
        return ""
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in seen)


def _sync_fts(connection, row, is_insert=False):
    found = connection.execute("SELECT rowid FROM memory WHERE id = ?", (row["id"],)).fetchone()
    if found is None:
        return
    rowid = found[0]
    if not is_insert:
        connection.execute("DELETE FROM memory_fts WHERE rowid = ?", (rowid,))
    connection.execute(
        "INSERT INTO memory_fts (rowid, memory_id, text, subject, alarm, look_at, repo) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (rowid, row["id"], row["text"], row["subject"], row["alarm"], row["look_at"], row["repo"]),
    )


def _write_commits(connection, memory_id, commits):
    connection.execute("DELETE FROM memory_commit WHERE memory_id = ?", (memory_id,))
    connection.executemany(
        "INSERT INTO memory_commit (memory_id, sha, position) VALUES (?, ?, ?)",
        [(memory_id, sha, position) for position, sha in enumerate(commits)],
    )


def _commits_by_id(connection, ids):
    found = {memory_id: [] for memory_id in ids}
    if not found:
        return found
    for start in range(0, len(ids), 500):
        chunk = list(ids[start:start + 500])
        marks = ", ".join("?" for _ in chunk)
        rows = connection.execute(
            f"""
            SELECT memory_id, sha FROM memory_commit
            WHERE memory_id IN ({marks})
            ORDER BY memory_id, position
            """,
            chunk,
        ).fetchall()
        for row in rows:
            found[row["memory_id"]].append(row["sha"])
    return found


def _text(value):
    if value is None:
        return ""
    return str(value).strip()


def normalize_document(document, updated_at):
    occurred = document.get("occurred_at")
    if isinstance(occurred, str) and occurred.strip():
        occurred_at = occurred.strip()
    elif occurred is None or occurred == "":
        occurred_at = None
    else:
        occurred_at = str(occurred).strip() or None
    row = {
        "id": _text(document.get("id")),
        "kind": _text(document.get("kind")),
        "domain": _text(document.get("domain")),
        "repo": _text(document.get("repo")),
        "tool": _text(document.get("tool")),
        "session_id": _text(document.get("session_id")),
        "text": _text(document.get("text")),
        "commit_sha": _text(document.get("commit") if "commit" in document else document.get("commit_sha")),
        "pull_request": _pull_request(document.get("pull_request")),
        "org": _text(document.get("org")),
        "team": _text(document.get("team")),
        "person": _text(document.get("person")),
        "occurred_at": occurred_at,
        "updated_at": updated_at,
    }
    for name in OPTIONAL_FIELDS:
        row[name] = _text(document.get(name))
    row["commits"] = commit_list(document)
    if not row["commit_sha"] and row["commits"]:
        row["commit_sha"] = row["commits"][-1]
    return row


def _reject_blank(name, value):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        raise ValueError(f"{name} filter is blank")
    return text


def hit_from_row(row, commits=None):
    hit = {
        "document_id": row["id"],
        "kind": row["kind"],
        "domain": row["domain"],
        "repo": row["repo"],
        "tool": row["tool"],
        "session_id": row["session_id"],
        "commit": row["commit_sha"] or "",
        "commits": list(commits or []),
        "pull_request": row["pull_request"],
        "text": row["text"],
        "org": row["org"] or "",
        "team": row["team"] or "",
        "person": row["person"] or "",
        "occurred_at": row["occurred_at"],
    }
    for name in OPTIONAL_FIELDS:
        value = row[name]
        if value:
            hit[name] = value
    return hit


def document_from_row(row, commits=None):
    """Shape scripts/embed.py already upserts, plus updated_at for the bookkeeping."""
    document = {
        "id": row["id"],
        "kind": row["kind"],
        "domain": row["domain"],
        "repo": row["repo"],
        "tool": row["tool"],
        "session_id": row["session_id"],
        "text": row["text"],
        "commit": row["commit_sha"] or "",
        "commits": list(commits or []),
        "org": row["org"] or "",
        "team": row["team"] or "",
        "person": row["person"] or "",
        "updated_at": row["updated_at"],
    }
    if row["pull_request"] is not None:
        document["pull_request"] = row["pull_request"]
    if row["occurred_at"]:
        document["occurred_at"] = row["occurred_at"]
    for name in OPTIONAL_FIELDS:
        if row[name]:
            document[name] = row[name]
    return document


def _content(row):
    values = []
    for name in CONTENT_COLUMNS:
        value = row[name]
        values.append("" if value is None else value)
    return tuple(values)


def _pending_flush(connection):
    return connection.execute(
        f"""
        SELECT {", ".join(COPY_COLUMNS)}
        FROM memory
        WHERE flushed_at IS NULL OR flushed_at < updated_at
        """
    ).fetchall()


def _upsert_shared(connection, row, commits):
    columns = ", ".join(COPY_COLUMNS)
    placeholders = ", ".join("?" for _ in COPY_COLUMNS)
    assignments = ", ".join(f"{name}=excluded.{name}" for name in COPY_COLUMNS if name != "id")
    connection.execute(
        f"""
        INSERT INTO memory ({columns})
        VALUES ({placeholders})
        ON CONFLICT(id) DO UPDATE SET {assignments}
        """,
        [row[name] for name in COPY_COLUMNS],
    )
    _write_commits(connection, row["id"], commits)
    _sync_fts(connection, row)


class Store:
    """One memories.sqlite file. Reads of a missing file return nothing; writes create it.

    Schema initialization runs once per file identity, and each thread reuses
    its own connection until close(), thread exit, or the underlying file is replaced.
    """

    # Tables a subclass adds, such as the server's sign-in tables: created
    # with the schema, on every connection that initializes it.
    EXTRA_SCHEMA = ""

    def __init__(self, path):
        self.path = Path(path)
        self._local = threading.local()
        self._conn_lock = threading.Lock()
        self._handles = weakref.WeakSet()
        self._initialized_key = None
        self._generation = 0

    def _acquire(self, create=True):
        """Checkout this thread's reusable handle, or None when create=False and missing."""
        stale = None
        while True:
            with self._conn_lock:
                key = _file_key(self.path)
                if key is None:
                    self._initialized_key = None
                    handle = getattr(self._local, "handle", None)
                    if handle is not None:
                        self._local.handle = None
                        handle.retired = True
                        self._handles.discard(handle)
                        stale = handle
                    if not create:
                        break
                else:
                    handle = getattr(self._local, "handle", None)
                    if handle is not None:
                        if not handle.retired and handle.gen == self._generation and handle.file_key == key:
                            handle.in_use = True
                            return handle
                        self._local.handle = None
                        handle.retired = True
                        self._handles.discard(handle)
                        stale = handle

                need_schema = key is None or self._initialized_key != key
                gen = self._generation
                if need_schema:
                    # Serialize first-open schema init so concurrent threads do not race migrations.
                    conn = connect(self.path, create=create, init_schema=True)
                    if self.EXTRA_SCHEMA:
                        try:
                            conn.executescript(self.EXTRA_SCHEMA)
                        except BaseException:
                            _close_conn(conn)
                            raise
                    key = _file_key(self.path)
                    self._initialized_key = key
                    handle = _Handle(conn, key, gen)
                    handle.in_use = True
                    self._handles.add(handle)
                    self._local.handle = handle
                    if stale is not None:
                        stale.close_now()
                    return handle

            if stale is not None:
                stale.close_now()
                stale = None

            # Schema is already initialized; open outside _conn_lock so busy_timeout
            # never stalls unrelated threads.
            try:
                conn = connect(self.path, create=create, init_schema=False)
            except FileNotFoundError:
                if not create:
                    return None
                raise

            with self._conn_lock:
                current_key = _file_key(self.path)
                if self._generation != gen or current_key != key or self._initialized_key != current_key:
                    _close_conn(conn)
                    continue
                handle = _Handle(conn, current_key, gen)
                handle.in_use = True
                self._handles.add(handle)
                self._local.handle = handle
                return handle

        if stale is not None:
            stale.close_now()
        return None

    @contextlib.contextmanager
    def _connection(self, create=True):
        """Yield this thread's reusable connection (or None when missing and create=False)."""
        handle = self._acquire(create=create)
        if handle is None:
            yield None
            return
        conn = handle.conn
        evict = False
        try:
            yield conn
        except sqlite3.Error as error:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except Exception:
                evict = True
            if not _is_transient_lock_error(error):
                evict = True
            raise
        except BaseException:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except Exception:
                evict = True
            raise
        finally:
            should_close = False
            with self._conn_lock:
                handle.in_use = False
                if evict or handle.retired:
                    handle.retired = True
                    self._handles.discard(handle)
                    if getattr(self._local, "handle", None) is handle:
                        self._local.handle = None
                    should_close = True
            if should_close:
                handle.close_now()

    def close(self):
        """Close idle connections immediately and retire active ones to close on release."""
        to_close = []
        with self._conn_lock:
            self._generation += 1
            self._initialized_key = None
            for handle in list(self._handles):
                handle.retired = True
                if not handle.in_use:
                    self._handles.discard(handle)
                    to_close.append(handle)
            local = getattr(self._local, "handle", None)
            if local is not None and local.retired:
                self._local.handle = None
        for handle in to_close:
            handle.close_now()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _open(self):
        connection = connect(self.path)
        if self.EXTRA_SCHEMA:
            connection.executescript(self.EXTRA_SCHEMA)
        return connection

    def _open_existing(self):
        """A connection, or None when the file is missing."""
        if not self.path.is_file():
            return None
        connection = connect(self.path, create=False)
        if self.EXTRA_SCHEMA:
            connection.executescript(self.EXTRA_SCHEMA)
        return connection

    def save_approved(self, document):
        """Insert or replace one approved memory. Does not touch the inbox or Qdrant."""
        updated_at = utc_now()
        row = normalize_document(document, updated_at)
        columns = ", ".join(COPY_COLUMNS)
        placeholders = ", ".join("?" for _ in COPY_COLUMNS)
        assignments = ", ".join(
            f"{name}=excluded.{name}" for name in COPY_COLUMNS if name != "id"
        )
        sql = f"""
            INSERT INTO memory ({columns}, embedded_at, flushed_at)
            VALUES ({placeholders}, NULL, NULL)
            ON CONFLICT(id) DO UPDATE SET
              {assignments},
              embedded_at=NULL,
              flushed_at=NULL
        """
        values = [row[name] for name in COPY_COLUMNS]
        try:
            with self._connection(create=True) as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(sql, values)
                _write_commits(connection, row["id"], row["commits"])
                _sync_fts(connection, row)
                if row["supersedes"]:
                    connection.execute(
                        "UPDATE memory SET superseded_by = ?, updated_at = ? WHERE id = ?",
                        (row["id"], row["updated_at"], row["supersedes"]),
                    )
                connection.execute("COMMIT")
        except sqlite3.Error as error:
            raise StoreError(f"could not store memory: {error}") from error
        return row

    def memory_exists_for_commit(self, sha):
        """True when a kept row explains this commit.

        A stored abbreviated hash matches the full id, and the other way around.
        Both lookups use the memory_commit index.
        """
        return self._commit_in("memory_commit", sha)

    def commit_rejected(self, sha, repo):
        """True when this commit of this remote was rejected in review."""
        return self._commit_in("rejected_commit", sha, repo=_text(repo))

    def _commit_in(self, table, sha, repo=None):
        """True when `table` has this commit, matching abbreviated hashes either way."""
        needle = _sha(sha)
        if not needle:
            return False
        prefixes = [needle[:size] for size in range(7, len(needle) + 1)]
        marks = ", ".join("?" for _ in prefixes)
        where_repo = "" if repo is None else "repo = ? AND "
        params = ([] if repo is None else [repo]) + [*prefixes, needle, needle + "g"]
        with self._connection(create=False) as connection:
            if connection is None:
                return False
            # Every hex string that starts with needle sorts between needle and
            # needle + "g", because "g" is above every hex digit.
            found = connection.execute(
                f"""
                SELECT 1 FROM {table}
                WHERE {where_repo}(sha IN ({marks}) OR (sha > ? AND sha < ?))
                LIMIT 1
                """,
                params,
            ).fetchone()
        return found is not None

    def reject_commits(self, repo, shas):
        """Remember commits a person rejected in review, so land and hooks skip them."""
        repo = _text(repo)
        found = [sha for sha in (_sha(item) for item in shas) if sha]
        if not found:
            return 0
        stamp = utc_now()
        try:
            with self._connection(create=True) as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.executemany(
                    "INSERT OR REPLACE INTO rejected_commit (repo, sha, rejected_at) VALUES (?, ?, ?)",
                    [(repo, sha, stamp) for sha in found],
                )
                connection.execute("COMMIT")
        except sqlite3.Error as error:
            raise StoreError(f"could not record rejection: {error}") from error
        return len(found)

    def query_memories(
        self,
        team=None,
        org=None,
        repo=None,
        person=None,
        since=None,
        until=None,
        kind=None,
        domain=None,
        tool=None,
        session_id=None,
        limit=20,
        offset=0,
    ):
        """Metadata query. Team, org, and repo each use their composite index.

        team and org together are an AND. Asking both populations is two calls.
        A missing occurred_at does not match since or until. Rows with the same
        occurred_at come in id order, newest-first like the rest, whichever
        index the query uses, so offset pages don't overlap or skip.
        """
        clauses = []
        params = []
        for name, value in (
            ("team", team),
            ("org", org),
            ("repo", repo),
            ("person", person),
            ("kind", kind),
            ("domain", domain),
            ("tool", tool),
            ("session_id", session_id),
        ):
            text = _reject_blank(name, value)
            if text is None:
                continue
            clauses.append(f"{name} = ?")
            params.append(text)
        since_text = _reject_blank("since", since)
        if since_text is not None:
            clauses.append("occurred_at >= ?")
            params.append(since_text)
        until_text = _reject_blank("until", until)
        if until_text is not None:
            clauses.append("occurred_at <= ?")
            params.append(until_text)
        limit = min(max(int(limit or 20), 1), 100)
        offset = max(int(offset or 0), 0)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"""
            SELECT id, kind, domain, repo, tool, session_id, commit_sha, pull_request,
                   text, org, team, person, occurred_at, record, subject, alarm,
                   look_at, supersedes, superseded_by, updates
            FROM memory
            {where}
            ORDER BY occurred_at DESC, id DESC
            LIMIT ? OFFSET ?
        """
        with self._connection(create=False) as connection:
            if connection is None:
                return []
            rows = connection.execute(sql, [*params, limit, offset]).fetchall()
            commits = _commits_by_id(connection, [row["id"] for row in rows])
        return [hit_from_row(row, commits[row["id"]]) for row in rows]

    def get_memory(self, document_id):
        """One approved memory by id, in the shape query_memories returns.

        None when the file or the row is missing. Reads only.
        """
        wanted = _reject_blank("document_id", document_id)
        if wanted is None:
            raise ValueError("document_id is required")
        with self._connection(create=False) as connection:
            if connection is None:
                return None
            row = connection.execute("SELECT * FROM memory WHERE id = ?", (wanted,)).fetchone()
            if row is None:
                return None
            commits = _commits_by_id(connection, [row["id"]])[row["id"]]
        return hit_from_row(row, commits)

    def pending_documents(self, repo_filter=None, rebuild=False):
        """Rows to embed: changed since they were last embedded, or all of them with rebuild."""
        clauses = []
        params = []
        if not rebuild:
            clauses.append("(embedded_at IS NULL OR embedded_at < updated_at)")
        if repo_filter:
            clauses.append("repo = ?")
            params.append(repo_filter)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connection(create=False) as connection:
            if connection is None:
                return []
            rows = connection.execute(f"SELECT * FROM memory{where}", params).fetchall()
            commits = _commits_by_id(connection, [row["id"] for row in rows])
        return [document_from_row(row, commits[row["id"]]) for row in rows]

    def mark_embedded(self, pairs):
        """Stamp embedded_at, but only on rows that have not changed since they were read."""
        if not pairs:
            return
        try:
            with self._connection(create=True) as connection:
                connection.execute("BEGIN IMMEDIATE")
                for document_id, updated_at in pairs:
                    connection.execute(
                        """
                        UPDATE memory
                        SET embedded_at = updated_at
                        WHERE id = ? AND updated_at = ?
                        """,
                        (document_id, updated_at),
                    )
                connection.execute("COMMIT")
        except sqlite3.Error as error:
            raise StoreError(f"could not mark embedded: {error}") from error


def snapshot(path):
    """Every row and rejection of a memories.sqlite file, without writing to it.

    Returns (documents in document_from_row's shape, rejections as {repo, sha,
    rejected_at}). The file is opened read-only and copied into memory, and
    the schema is brought up to date on the copy, so an older file reads the
    same as a current one and is left as it was. migrate reads the laptop's
    store this way.
    """
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(path)
    copy = sqlite3.connect(":memory:", isolation_level=None)
    try:
        source = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            source.backup(copy)
        except sqlite3.Error as error:
            raise StoreError(f"could not read {path}: {error}") from error
        finally:
            source.close()
        copy.row_factory = sqlite3.Row
        copy.executescript(SCHEMA)
        _migrate(copy)
        rows = copy.execute("SELECT * FROM memory ORDER BY updated_at, id").fetchall()
        commits = _commits_by_id(copy, [row["id"] for row in rows])
        documents = [document_from_row(row, commits[row["id"]]) for row in rows]
        rejections = [
            {"repo": row["repo"], "sha": row["sha"], "rejected_at": row["rejected_at"]}
            for row in copy.execute("SELECT repo, sha, rejected_at FROM rejected_commit ORDER BY repo, sha")
        ]
    finally:
        copy.close()
    return documents, rejections


def supersedes_first(results, key=None, newer=None):
    """results in score order, except that a superseded hit never comes before its newer hit.

    A hit moves only when its superseded_by is a hit that scored lower: then it
    goes to just after that newer hit. So it only ever moves down, nothing is
    dropped, no score changes, and the others keep their order. A chain
    v1 -> v2 -> v3, scored in that order, comes out v3, v2, v1 at v3's place.
    When the newer hit already comes first, or isn't a hit, the old one keeps
    its place; its superseded_by says to get the newer one. Because a move
    always points further down the list, links that loop can't move a hit
    twice.

    key and newer name a hit and the hit it is superseded by; by default its
    document_id and superseded_by. Results merged from several servers pass
    (server, id) for both, since a supersede links two memories on one server.
    """
    key = key or (lambda hit: hit["document_id"])
    newer = newer or (lambda hit: hit.get("superseded_by"))
    position = {key(hit): index for index, hit in enumerate(results)}
    older = {}
    for index, hit in enumerate(results):
        target = newer(hit)
        if target is not None and position.get(target, -1) > index:
            older.setdefault(target, []).append(hit)
    moved = {key(hit) for hits in older.values() for hit in hits}
    ordered = []

    def place(hit):
        ordered.append(hit)
        for old in older.get(key(hit), ()):
            place(old)

    for hit in results:
        if key(hit) not in moved:  # a moved hit is placed after its newer hit
            place(hit)
    return ordered

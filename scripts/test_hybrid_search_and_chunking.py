#!/usr/bin/env python3
"""Tests for hybrid FTS5 + RRF search, configurable FTS5 fallback, and multi-chunk Qdrant embedding."""

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import mcp_local
import memory_points
import store_core
from agent_memory_server import mcp_tools
from agent_memory_server.embedding import Embedding
from agent_memory_server.qdrant import Qdrant
from agent_memory_server.reindex import ReindexError, reindex
from agent_memory_server.settings import Settings
from agent_memory_server.store import ServerStore
from server_doubles import FakeQdrant, HashEmbedder


def make_doc(session_id="s1", text="a note", repo="github.com/example/proj", **extra):
    doc = {
        "id": f"miguel-learning-{session_id}",
        "kind": "learning",
        "domain": "code",
        "repo": repo,
        "tool": "git",
        "session_id": session_id,
        "text": text,
        "org": "Acme",
        "team": "Core",
        "person": "miguel",
        "occurred_at": "2026-11-20T10:00:00+00:00",
        "commits": [],
    }
    doc.update(extra)
    return doc


class FtsAndChunkingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.store = ServerStore(self.data / "memories.sqlite")
        self.addCleanup(self.store.close)
        self.fake = FakeQdrant()
        self.model = HashEmbedder()
        self.qdrant = Qdrant("http://qdrant:6333", transport=self.fake)
        self.embedding = Embedding(self.store, self.model, self.qdrant)

    def keep(self, **fields):
        self.store.write_memory(make_doc(**fields), "test")
        self.assertTrue(self.embedding.embed_pending())

    def test_fts_matches_sentence_final_words_dotfiles_flags_and_identifiers(self):
        self.keep(
            session_id="punct",
            text="Use flock. Check .env and --rebuild for bge-small-en-v1.5 with worker_pool_v2.",
        )
        for query in ("flock", "flock.", ".env", "env", "--rebuild", "rebuild", "bge-small-en-v1.5", "worker_pool_v2"):
            with self.subTest(query=query):
                self.assertEqual(self.store.search_fts(query), ["miguel-learning-punct"])

    def test_fts_query_sanitizes_operators_and_punctuation(self):
        self.assertEqual(store_core.fts_query('error: "ERR_CONN_REFUSED" NOT (foo-bar)'), '"error" OR "err_conn_refused" OR "not" OR "foo-bar"')
        self.assertEqual(store_core.fts_query("... --- !!!"), "")
        self.assertEqual(store_core.fts_query("bge-small-en-v1.5"), '"bge-small-en-v1.5"')

    def test_hybrid_rrf_surfaces_exact_identifier_match_first(self):
        for idx in range(5):
            self.keep(session_id=f"noise{idx}", text=f"unrelated deployment commentary number {idx}")
        self.keep(
            session_id="exact",
            text="Fixed PG_STAT_STATEMENTS_MAX overflow in worker_pool_v2 when batch size > 64",
            subject="worker_pool_v2",
        )
        found = mcp_tools.search(self.store, self.embedding, "PG_STAT_STATEMENTS_MAX worker_pool_v2", limit=5)
        self.assertEqual(found["search_mode"], "hybrid")
        self.assertNotIn("notice", found)
        self.assertEqual(found["results"][0]["document_id"], "miguel-learning-exact")

    def test_fts_fallback_respects_filters_and_malformed_queries(self):
        self.keep(session_id="s1", text="use ERR_TIMEOUT_42 retry policy", repo="github.com/example/a")
        self.keep(session_id="s2", text="use ERR_TIMEOUT_42 retry policy", repo="github.com/example/b")
        self.fake.down = True
        found = mcp_tools.search(self.store, self.embedding, 'ERR_TIMEOUT_42: "NOT" (OR)', repo="github.com/example/b")
        self.assertEqual(found["search_mode"], "fts_fallback")
        self.assertIn("Semantic search is unavailable", found["notice"])
        self.assertEqual([hit["document_id"] for hit in found["results"]], ["miguel-learning-s2"])

    def test_settings_parses_fts_fallback_env(self):
        self.assertTrue(Settings.from_env({}).fts_fallback)
        self.assertTrue(Settings.from_env({"AGENT_MEMORY_FTS_FALLBACK": "on"}).fts_fallback)
        self.assertTrue(Settings.from_env({"AGENT_MEMORY_FTS_FALLBACK": "true"}).fts_fallback)
        self.assertFalse(Settings.from_env({"AGENT_MEMORY_FTS_FALLBACK": "off"}).fts_fallback)
        self.assertFalse(Settings.from_env({"AGENT_MEMORY_FTS_FALLBACK": "false"}).fts_fallback)
        self.assertFalse(Settings.from_env({"AGENT_MEMORY_FTS_FALLBACK": "0"}).fts_fallback)
        with self.assertRaisesRegex(ValueError, "AGENT_MEMORY_FTS_FALLBACK"):
            Settings.from_env({"AGENT_MEMORY_FTS_FALLBACK": "maybe"})

    def test_chunk_text_splits_long_notes_and_keeps_short_ones_intact(self):
        self.assertEqual(memory_points.chunk_text("short note"), ["short note"])
        para_a = "Alpha section. " + ("word " * 180)
        para_b = "Beta section with UNIQUE_TAIL_MARKER_999. " + ("detail " * 180)
        long_text = para_a + "\n\n" + para_b
        chunks = memory_points.chunk_text(long_text)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= memory_points.CHUNK_MAX_CHARS for chunk in chunks))
        self.assertTrue(any("UNIQUE_TAIL_MARKER_999" in chunk for chunk in chunks))
        self.assertEqual(memory_points.point_id("doc-1", 0), memory_points.point_id("doc-1"))
        self.assertNotEqual(memory_points.point_id("doc-1", 0), memory_points.point_id("doc-1", 1))

    def test_multi_chunk_embedding_deduplicates_search_and_verifies_in_reindex(self):
        long_text = "\n\n".join(
            [
                "Section one covers queue backpressure. " + ("alpha " * 200).strip(),
                "Section two covers DEADLOCK_RECOVERY_TOKEN. " + ("beta " * 200).strip(),
                "Section three covers graceful drain. " + ("gamma " * 200).strip(),
            ]
        )
        self.keep(session_id="long", text=long_text)
        self.keep(session_id="short", text="short unrelated memory")

        points = self.fake.collections[self.embedding.collection]["points"]
        long_points = [pt for pt in points.values() if pt["payload"]["document_id"] == "miguel-learning-long"]
        self.assertGreater(len(long_points), 1)
        self.assertEqual({pt["payload"]["chunk_count"] for pt in long_points}, {len(long_points)})
        self.assertEqual(sorted(pt["payload"]["chunk_index"] for pt in long_points), list(range(len(long_points))))

        # Search deduplicates multiple matching chunks to one hit with the full SQLite text.
        found = mcp_tools.search(self.store, self.embedding, "DEADLOCK_RECOVERY_TOKEN", limit=10)
        doc_ids = [hit["document_id"] for hit in found["results"]]
        self.assertEqual(doc_ids.count("miguel-learning-long"), 1)
        long_hit = next(hit for hit in found["results"] if hit["document_id"] == "miguel-learning-long")
        self.assertEqual(long_hit["text"], long_text)

        # Reindex verifies expected chunk point count and prints the multi-chunk summary.
        lines = []
        self.assertEqual(reindex(self.store, self.model, self.qdrant, out=lines.append), 0)
        expected_total = len(long_points) + 1
        self.assertIn(f"holds {expected_total} points across 2 memories in memories.sqlite", "\n".join(lines))

        # Brand-new writes upsert directly without issuing any points/delete RPC.
        self.assertFalse(any(path.endswith("/points/delete") for _m, path, _d in self.fake.requests))

        # Replacing a long memory with a shorter text via import_rows upserts first,
        # then deletes only the stale tail chunk IDs.
        before_req = len(self.fake.requests)
        self.store.import_rows(
            [{**make_doc(session_id="long", text="now short"), "updated_at": "2099-01-01T00:00:00+00:00"}],
            [],
            "admin",
        )
        self.assertTrue(self.embedding.embed_pending())
        shrink_calls = [(m, path) for m, path, _d in self.fake.requests[before_req:]]
        upsert_idx = next(i for i, (m, path) in enumerate(shrink_calls) if m == "PUT" and path.endswith("/points"))
        delete_idx = next(i for i, (m, path) in enumerate(shrink_calls) if m == "POST" and path.endswith("/points/delete"))
        self.assertLess(upsert_idx, delete_idx)
        after_points = [
            pt for pt in self.fake.collections[self.embedding.collection]["points"].values()
            if pt["payload"]["document_id"] == "miguel-learning-long"
        ]
        self.assertEqual(len(after_points), 1)
        self.assertEqual(after_points[0]["payload"]["chunk_count"], 1)

        # Stray point causes ReindexError even with multi-chunk accounting.
        self.fake.collections[self.embedding.collection]["points"]["stray"] = {
            "id": "stray",
            "vector": [0.0] * self.model.dimension,
            "payload": {},
        }
        with self.assertRaises(ReindexError):
            reindex(self.store, self.model, self.qdrant, out=lambda _line: None)

    def test_v3_to_v4_migration_backfills_fts_and_chunk_count(self):
        path = self.data / "v3.sqlite"
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE memory (
              id TEXT PRIMARY KEY, kind TEXT NOT NULL, domain TEXT NOT NULL, repo TEXT NOT NULL,
              tool TEXT NOT NULL, session_id TEXT NOT NULL, text TEXT NOT NULL,
              commit_sha TEXT NOT NULL DEFAULT '', pull_request INTEGER,
              org TEXT NOT NULL, team TEXT NOT NULL, person TEXT NOT NULL, occurred_at TEXT,
              record TEXT NOT NULL DEFAULT '', subject TEXT NOT NULL DEFAULT '',
              alarm TEXT NOT NULL DEFAULT '', look_at TEXT NOT NULL DEFAULT '',
              supersedes TEXT NOT NULL DEFAULT '', superseded_by TEXT NOT NULL DEFAULT '',
              updates TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
              embedded_at TEXT, flushed_at TEXT, written_by TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE memory_commit (memory_id TEXT NOT NULL, sha TEXT NOT NULL, position INTEGER NOT NULL, PRIMARY KEY (memory_id, sha));
            CREATE TABLE rejected_commit (repo TEXT NOT NULL, sha TEXT NOT NULL, rejected_at TEXT NOT NULL, PRIMARY KEY (repo, sha));
            CREATE TABLE embedding_state (
              id INTEGER PRIMARY KEY CHECK (id = 1), provider TEXT NOT NULL, model TEXT NOT NULL,
              revision TEXT NOT NULL, dimension INTEGER NOT NULL, distance TEXT NOT NULL,
              collection TEXT NOT NULL, activated_at TEXT NOT NULL
            );
            CREATE TABLE memory_embedding (
              memory_id TEXT NOT NULL, collection TEXT NOT NULL, updated_at TEXT NOT NULL,
              PRIMARY KEY (memory_id, collection)
            );
            CREATE TABLE token (
              id TEXT PRIMARY KEY, hash TEXT NOT NULL UNIQUE, parent_id TEXT,
              label TEXT NOT NULL DEFAULT '', person TEXT NOT NULL, org TEXT NOT NULL,
              team TEXT NOT NULL, allowed_orgs TEXT NOT NULL DEFAULT '[]',
              allowed_teams TEXT NOT NULL DEFAULT '[]', scopes TEXT NOT NULL,
              created_at TEXT NOT NULL, revoked_at TEXT
            );
            INSERT INTO memory (id, kind, domain, repo, tool, session_id, text, org, team, person, updated_at)
            VALUES ('miguel-learning-legacy', 'learning', 'code', 'github.com/example/proj', 'git', 'legacy',
                    'MIGRATION_SENTINEL_V3_ROW', 'Acme', 'Core', 'miguel', '2026-11-20T10:00:00+00:00');
            INSERT INTO memory_embedding (memory_id, collection, updated_at)
            VALUES ('miguel-learning-legacy', 'memories-hash-8-00000000', '2026-11-20T10:00:00+00:00');
            PRAGMA user_version = 3;
            """
        )
        conn.commit()
        conn.close()

        migrated = ServerStore(path)
        self.addCleanup(migrated.close)
        self.assertEqual(migrated.search_fts("MIGRATION_SENTINEL_V3_ROW"), ["miguel-learning-legacy"])
        self.assertEqual(migrated.expected_points("memories-hash-8-00000000"), (1, 1))

    def test_mcp_local_propagates_fallback_notices_and_interleaves_mixed_modes(self):
        class FakeClient:
            def __init__(self, url, answer):
                self.url = url
                self.timeout = 8.0
                self._answer = answer

            def health(self):
                return {"embedder": {"collection": "memories-same"}}

            def search(self, query, limit=None, **filters):
                return self._answer

        home_ans = {
            "query": "lock",
            "filter": {},
            "results": [{"document_id": "home-1", "score": 0.032, "text": "home"}],
            "not_yet_searchable": 0,
            "search_mode": "hybrid",
        }
        team_ans = {
            "query": "lock",
            "filter": {},
            "results": [{"document_id": "team-1", "score": 0.99, "text": "team"}],
            "not_yet_searchable": 0,
            "search_mode": "fts_fallback",
            "notice": "Semantic search is unavailable (Qdrant down); showing keyword (FTS5) results only.",
        }
        clients = {
            "http://home.test": FakeClient("http://home.test", home_ans),
            "http://team.test": FakeClient("http://team.test", team_ans),
        }
        tools = mcp_local.Tools({}, str(self.data), lambda _p: "github.com/example/proj", client_for=lambda url: clients[url])
        tools.servers = lambda _args: (
            mcp_local.Project("github.com/example/proj", "test"),
            [("home", "http://home.test"), ("team", "http://team.test")],
        )
        found = tools.search({"query": "lock", "limit": 10})
        # Mixed search modes (hybrid vs fts_fallback) interleave by rank rather than comparing scores directly.
        self.assertEqual([hit["document_id"] for hit in found["results"]], ["home-1", "team-1"])
        self.assertEqual(
            found["notices"],
            [{"server": "team", "notice": team_ans["notice"]}],
        )

        # Mixed v0.3.0 server (omits search_mode, cosine score 0.95) + v0.4.0 hybrid server (RRF 0.032)
        # must interleave rather than ranking v0.3.0 cosine scores above v0.4.0 RRF scores.
        legacy_ans = {
            "query": "lock",
            "filter": {},
            "results": [{"document_id": "legacy-1", "score": 0.95, "text": "legacy"}],
            "not_yet_searchable": 0,
        }
        clients["http://team.test"] = FakeClient("http://team.test", legacy_ans)
        mixed = tools.search({"query": "lock", "limit": 10})
        self.assertEqual([hit["document_id"] for hit in mixed["results"]], ["home-1", "legacy-1"])
        self.assertNotIn("notices", mixed)


if __name__ == "__main__":
    unittest.main()

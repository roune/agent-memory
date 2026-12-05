# Research questions

Answer these before adding a dependency, a vector engine, or an embedding model. Record what you found, including the gap. Do not adopt a project because it is on this list.

Sources to check are current docs and the upstream repos. Versions move. The notes in [harnesses.md](harnesses.md) are a starting map, not a finished API reference.

## 1. What already does this

Checked on 2026-12-04 against current upstream repos and docs. None of the seven projects combine multi-harness session/git capture with a human keep/drop redaction gate before anything is stored or embedded, so all seven stay as references and none is adopted.

The job is specific: capture a session from more than one coding harness, then let a person keep or drop slices before anything is embedded.

### mem0 (`mem0ai/mem0`)

- **What it stores, and human choice before write:** Extracts facts and graph triples automatically with an LLM from messages passed to `add()` or its MCP server, storing them in a vector store (and optional graph store). No keep/drop approval gate before writes.
- **Harnesses hooked:** None natively via session-end capture hooks; integrates via Python/JS SDKs or MCP tools that an agent calls directly.
- **Rebuildable from approved documents:** No. Extracted memory rows live inside the vector/graph backend (with a SQLite history log of mutations, not a clean source-of-truth document table of human-approved notes).
- **License:** Apache-2.0 (with a managed cloud service).
- **Gap:** Automatic LLM extraction with no keep/drop review gate and no multi-harness session-end capture.

### Letta (`letta-ai/letta`, formerly MemGPT)

- **What it stores, and human choice before write:** Stateful agent runtime whose agents edit their own core, recall, and archival memory blocks directly via tool calls. No human approval step before a write lands.
- **Harnesses hooked:** Ships its own terminal coding harness (`letta-ai/letta-code`) rather than hooking Cursor, Claude Code, Codex, or Pi.
- **Rebuildable from approved documents:** No. State belongs to the Letta server's agent database and archival vector store.
- **License:** Apache-2.0 (with Letta Cloud).
- **Gap:** A separate stateful agent platform where agents write their own memory; no multi-harness capture and no keep/drop step.

### Zep (`getzep/zep`)

- **What it stores, and human choice before write:** Ingests full chat threads and structured data into a temporal knowledge graph (backed by Graphiti) with automatic entity/fact extraction and summaries. No human keep/drop step before ingestion.
- **Harnesses hooked:** None natively; integrates via SDKs and MCP servers.
- **Rebuildable from approved documents:** No. Its graph is LLM-extracted from raw chat threads rather than deterministically re-embedded from human-approved notes; the open-source Community Edition in `getzep/zep` is also deprecated and archived under `legacy/`, with active development moved to Zep Cloud and Graphiti.
- **License:** Apache-2.0 (legacy Community Edition); commercial SaaS for Zep Cloud.
- **Gap:** Deprecated self-hosted server, automatic ingestion without a keep/drop step, and no multi-harness capture.

### Graphiti (`getzep/graphiti`)

- **What it stores, and human choice before write:** Temporal knowledge graph (e.g., Neo4j or FalkorDB) populated automatically from raw "episodes" (messages or JSON) via LLM entity/edge extraction, tracking validity intervals and superseding edges over time. No human approval gate before writing episodes.
- **Harnesses hooked:** Exposes an MCP server for clients like Cursor and Claude Desktop; no multi-harness session-end or git capture hooks.
- **Rebuildable from approved documents:** Partially (re-ingesting episodes can rebuild the graph, but extraction is LLM-driven and non-deterministic rather than deterministic re-embedding of approved notes).
- **License:** Apache-2.0.
- **Gap:** Requires a graph DB and LLM extraction on write, lacks a keep/drop review step, and has no multi-harness capture spool.

### cognee (`topoteretes/cognee`)

- **What it stores, and human choice before write:** Graph-RAG pipeline (`add` -> `cognify`) that ingests documents or conversation snippets, extracts entities/relationships with an LLM, and indexes them across graph and vector stores. No human keep/drop review gate before indexing.
- **Harnesses hooked:** Exposes an MCP server (`cognee-mcp`) for Claude Code, Cursor, and other MCP clients; agents write directly through MCP tools rather than session-end capture hooks.
- **Rebuildable from approved documents:** Only by re-running the LLM `cognify` pipeline over raw source inputs, not deterministic re-embedding of human-approved notes.
- **License:** Apache-2.0 (with managed cloud tiers).
- **Gap:** Automatic graph-RAG ingestion with no keep/drop gate and no multi-harness capture.

### claude-mem (`thedotmack/claude-mem`)

- **What it stores, and human choice before write:** Runs a companion background process that automatically captures tool observations and session summaries into SQLite (with FTS5 and vector search) as you code, and injects relevant history back at session start. No human approval or redaction step before storage.
- **Harnesses hooked:** Built around Claude Code hooks with support for Cursor, Codex CLI, and OpenCode; does not cover Pi or git history capture, and injects context automatically at session start.
- **Rebuildable from approved documents:** No. Stores automatically generated observations and summaries rather than human-approved notes.
- **License:** Apache-2.0 (previously AGPL-3.0 in earlier versions).
- **Gap:** Automatic capture and automatic session-start injection—the opposite of this repo's keep/drop review gate and on-demand-only retrieval.

### basic-memory (`basicmachines-co/basic-memory`)

- **What it stores, and human choice before write:** Stores notes as local Markdown files with wikilinks and observations, indexed into a local SQLite database for search and graph traversal. Closest in spirit on human-readable source-of-truth storage, but agents write notes directly through MCP write tools without a spool-and-approve review queue.
- **Harnesses hooked:** Integrates as an MCP server across Claude, Cursor, Codex, and other MCP clients; does not install session-end or git capture hooks.
- **Rebuildable from approved documents:** Yes—the SQLite index is derived from the local Markdown files and can be rebuilt from them.
- **License:** AGPL-3.0 (with optional paid cloud workspaces).
- **Gap:** No multi-harness session/git capture spool, no keep/drop redaction gate before write, and exposes MCP write tools to agents.

## 2. Vector engine

Answered in [vector-engine.md](vector-engine.md). Chosen: Qdrant server 1.20.0 (`qdrant/qdrant:v1.20.0`). `scripts/setup` mounts storage from `data/qdrant/`.

Need a script that creates the database in this repo’s `data/` directory, and a path to run that same engine as a container later. One local data directory now. A server process later. Not a second product.

Candidates:

- Qdrant
- Chroma
- pgvector
- LanceDB
- sqlite-vec

For each one, write:

- How a setup script creates it locally, with no account.
- How the same engine runs as a container.
- Whether approved documents can be re-embedded into a fresh database.
- What you would have to throw away if you switched engines later. The documents are the source of truth, so the answer should be “the index only”.
- License, and whether the local mode is the same project as the server mode.

Prefer the engine whose local directory and server process are the same format. Recommend one. Do not add it until that recommendation is written down.

## 3. Embedding model

Answered in [embedding-model.md](embedding-model.md). Chosen: `BAAI/bge-small-en-v1.5` via ONNX revision `aa8f8b060edb00e03bfdd08813a2949946c8ba55`. `scripts/embed` fetches it and writes the `memories` collection.

An open-source model the same setup script can pull and run.

For the model you recommend, record:

- Name and exact revision or checkpoint.
- Dimension.
- License.
- Whether it needs a GPU, and what it costs to run on CPU.
- How the setup script fetches it so a second machine gets the same vectors.

If a hosted API is clearly better for a later cloud deploy, say so as a second run mode. The local script still has to work without that API.

## 4. Hook facts

Checked on 2026-11-05 against current docs. The corrected map is in [harnesses.md](harnesses.md). The install shape is in [integration.md](integration.md). The engine is Qdrant server. The embedding model is `BAAI/bge-small-en-v1.5`. Question 1 was answered on 2026-12-04 above.

Confirm against current docs, then correct [harnesses.md](harnesses.md) if the note is wrong:

- Pi’s actual hook or extension API: event name, payload, and config path for “session finished, transcript readable”.
- Cursor `sessionEnd` stdin fields. `stop` is the capture event. `sessionEnd` is only a marker until those fields are verified.
- Claude Code `Stop` versus `SessionEnd`: confirm `transcript_path` is present on `Stop` and unreliable on `SessionEnd`, including the worktree path bug.
- Codex `Stop` and `SessionEnd`: confirm the timeout cap and that `SessionEnd` is the wrong place to read a transcript.

## Done when

All four questions are answered:

- Section 1 records why none of the seven reference projects cover multi-harness capture plus a keep/drop step (2026-12-04).
- Section 2 picks Qdrant server ([vector-engine.md](vector-engine.md)).
- Section 3 picks `BAAI/bge-small-en-v1.5` ([embedding-model.md](embedding-model.md)).
- Section 4 records hook facts for Pi, Cursor `sessionEnd`, Claude Code, and Codex ([harnesses.md](harnesses.md), 2026-11-05).

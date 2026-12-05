# Agent brief

This repo ships two things: the `agent-memory` CLI and the agent-memory server in Docker.

The CLI files coding-agent sessions and git history into a local inbox (`capture`, `land`, the git hooks). On the review page a person approves or rejects each one (`review`). Approve sends the note to the server. When the server is down the note waits in the outbox, and `sync` sends it. `migrate` copies an old laptop store into the server. `connect`, `server` and `route` point the CLI at its servers (each repo writes to one, its home, and may read others), and `connect --editor` points the editors at them.

The server stores approved memories in `memories.sqlite` and takes writes on the `/v1` API. It embeds each write into Qdrant, and answers read-only MCP (`search`, `get`, `list`) over streamable HTTP at `/mcp`.

The vector engine is Qdrant server, which only the agent-memory server container in `compose.yaml` can reach. The default embedding model is `BAAI/bge-small-en-v1.5` through fastembed at a pinned revision, run inside that server. Other models plug in through `scripts/embedder.py`. See [docs/vector-engine.md](docs/vector-engine.md) and [docs/embedding-model.md](docs/embedding-model.md).

## Working here

Read [docs/context.md](docs/context.md) first. [docs/server.md](docs/server.md) describes the server: routes, auth, MCP, embedding, and `reindex`. [docs/deploy.md](docs/deploy.md) covers running it on one laptop or as a team server, and how a release is made. [docs/harnesses.md](docs/harnesses.md) and [docs/integration.md](docs/integration.md) cover the editor hooks. [docs/server-plan.md](docs/server-plan.md) is the plan the server was built from. All of its PRs are merged. [docs/distribution-plan.md](docs/distribution-plan.md) is the plan for installing without a clone: `agent-memory setup`, PyPI and a Homebrew tap. Miguel approved it; all of its PRs are merged, and v0.2.0 shipped them. [docs/multi-server-plan.md](docs/multi-server-plan.md) is the plan for several server stacks on one machine, and for repos that read more than one server, managed with `agent-memory server` and `agent-memory route`. It supersedes the server plan's per-repo parts and, with its PR C4b, the HTTP editor entries that `connect --editor` wrote. Every PR in it got an independent Opus review; all of them are merged, and v0.3.0 ships them. [docs/cli-refactor-plan.md](docs/cli-refactor-plan.md) is the plan for breaking up `scripts/agent_memory.py` into the layered `scripts/agent_memory/` package, with `scripts/test_architecture.py` enforcing the layer DAG and stdlib-only rule. It is merged, and v0.4.0 ships it. [docs/review-ui-plan.md](docs/review-ui-plan.md) is the plan for restyling the review page on a vendored Pico CSS, in PRs R1 to R4. Every PR in it got an independent Opus review; all of them are merged, and v0.4.0 ships them. [docs/sso-plan.md](docs/sso-plan.md) is the plan for signing in with the organization's own provider (Google, Okta, any OIDC), for an admin panel on the team server, and for MCP authorization on `/mcp`. Miguel approved it on 5 December 2026. Every PR in it got an independent Opus review; all of them are merged, and v0.4.0 ships them. E, built last, records in server.md which editors sign in to `/mcp` and how.

All four sections of [docs/research.md](docs/research.md) are answered: existing tools, the engine, the model, and the hook facts.

Run the tests before you open a PR:

```
python3 -m unittest discover -s scripts -p 'test_*.py'
scripts/test-server
```

The first needs only the standard library and skips the tests that need Starlette or the MCP SDK. The second runs the whole suite under `uv run --extra server`, so nothing is skipped. CI runs both. The tests make throwaway git repos, so git needs a `user.name` and `user.email`.

One PR per piece, each small enough to review on its own.

## Do not

- Swap the vector engine. It is Qdrant server.
- Change the default embedding model or its pinned revision, or implement a hosted adapter (OpenAI, Bedrock), without a plan PR first. A deployment runs one embedder. Each collection records its provider, model, revision, and dimension, and the server refuses to start on a mismatch. Switching means `agent-memory-server reindex`, which embeds every row of `memories.sqlite` that is missing from that model's collection.
- Add a third-party Python dependency for the CLI (capture, review, hooks, `mcp`). The CLI stays standard library only (`pyproject.toml` `dependencies = []`, checked by the plain-`python3` test suite and `scripts/test_architecture.py` for `scripts/agent_memory/`). One exception: the review page's stylesheet, Pico CSS 2.1.1, vendored unedited as one file in `scripts/agent_memory_assets/`, with its MIT licence next to it, and pinned by its SHA-256 (see [docs/review-ui-plan.md](docs/review-ui-plan.md)). Overrides go in `review.css`. An upgrade is a PR of its own that edits this line too. No other CSS or JS library, no Python package, and no build step.
- Install hooks into `~/.cursor`, `~/.claude`, `~/.codex`, or Pi.
- Commit transcripts, inbox dumps, or anything under `data/`.
- Reopen the decisions in [docs/context.md](docs/context.md). Those are locked.
- Add a write tool to the MCP server or to `agent-memory mcp`. Writes go through the `/v1` API, which only the CLI calls: review, `sync`, the git hooks, and `migrate`. With auth on, every write needs a token.
- Build automatic retrieval: no session-start hook that injects memories into a session. Query is on demand only, through read-only MCP tools: the server's `/mcp`, or `agent-memory mcp`, which calls the server's read routes.

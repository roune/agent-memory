# Agent Memory

**Curated, searchable memory for your coding agents—captured from sessions and git history, approved by you, and recalled on demand via MCP.**

<!-- Optional badges: CI status, PyPI version (roune-agent-memory), Python 3.11+, PolyForm Small Business 1.0.0 -->

![Captured sessions and commits flow into a review screen, where a person approves a few notes and deletes the rest. The approved notes join a brain whose regions are colored by domain.](docs/images/agent-memory-hero.png)

## Why Agent Memory?

Coding agents start every session cold. They forget why an architectural decision was made, what broke last time, or what a non-obvious workaround is protecting.

Automatically dumping raw session transcripts into a vector database isn't the answer either—it fills search results with noise and risks indexing secrets. **Agent Memory** puts a fast human review step in the middle:

- **Capture happens automatically** from coding-agent sessions and git history into a local inbox.
- **You decide what to keep** on a local review page—editing notes, redacting anything sensitive, and discarding the rest.
- **Your editors recall approved notes on demand** through read-only MCP tools. Raw transcripts never leave your laptop, nothing is injected automatically into sessions, and agents never write to memory directly.

---

## Quick start

> Requires **Docker with Compose** (macOS, Linux, or Windows via WSL 2).

```sh
brew install roune/tap/agent-memory                 # or: uv tool install roune-agent-memory / pipx install roune-agent-memory
agent-memory setup                                  # start the local server and Qdrant in Docker
agent-memory install --git-repo /path/to/repo       # install editor hooks, plus git hooks for one repo
agent-memory land /path/to/repo --since 2026-01-01  # backfill recent git history, grouped by PR
agent-memory review                                 # open the local review UI to approve or reject drafts
agent-memory connect --editor claude-code           # connect read-only MCP tools (claude-code, cursor, codex)
```

- Pick a `--since` date before the repo's first commit to backfill its history (or pass a number of hours; default is `24`).
- `--editor` accepts a comma-separated list such as `claude-code,cursor,codex`. Pi supports capture hooks only and has no MCP entry.
- From a clone of this repo, replace the first two commands with `./scripts/install` and `./scripts/setup`.
- Need `uv`, `pipx`, `mise`, or the standalone install script? See [Installation options](#installation-options).

---

## Core workflow

1. **Capture** — Hooks for **Cursor**, **Claude Code**, **Codex**, and **Pi** file a lightweight bundle into a local inbox when a session ends. Optional git hooks (`post-commit`, `post-merge`) and `agent-memory land` do the same for default-branch commits. Raw transcripts stay on your machine.
2. **Review & approve** — Run `agent-memory review` to open the local review page (`127.0.0.1:4173`). Edit the text, remove anything that shouldn't be searchable, pick a kind (`change`, `learning`, or `decision`) and domain (`code`, `architecture`, or `operations`), and approve—or reject to drop the bundle.
3. **Recall via MCP** — When you ask a question in **Claude Code**, **Cursor**, or **Codex**, the editor queries your approved notes on demand using read-only MCP tools (`search`, `get`, `list`, `repos`).

---

## What a memory note and recall look like

Every approved note is concise, human-edited, and tagged with its repository, kind, domain, author, and timestamp.

### Example approved notes

**A decision (`kind: decision`, `domain: architecture`):**

```json
{
  "document_id": "maya-decision-checkout-idempotency",
  "kind": "decision",
  "domain": "architecture",
  "repo": "github.com/acme/payments",
  "tool": "claude-code",
  "occurred_at": "2026-11-14T16:20:00+00:00",
  "text": "Charge requests require a client-supplied Idempotency-Key stored in Postgres for 24h instead of deduplicating in Redis. Redis evictions during failovers caused double charges on retry; Postgres keeps key reservation in the same transaction as the ledger row."
}
```

**A learning (`kind: learning`, `domain: operations`):**

```json
{
  "document_id": "maya-learning-worker-pool-exhaustion",
  "kind": "learning",
  "domain": "operations",
  "repo": "github.com/acme/payments",
  "tool": "cursor",
  "occurred_at": "2026-11-18T09:45:00+00:00",
  "text": "Webhook retries stall when PgBouncer runs in session pooling mode with >40 concurrent workers. Switch the worker DSN to transaction pooling and disable prepared statements in psycopg."
}
```

Approved `change` notes also store commit SHAs and PR numbers next to the text—never raw diffs—so an agent or developer can inspect the exact diff in git with `git show --stat <sha>` or `gh pr view <number>`. Notes can also link to newer replacements via `supersedes` / `superseded_by`.

### Recalling memories in your editor

Once connected with `agent-memory connect --editor`, you can ask your coding agent to check past context whenever it helps:

> **You:** Before we move idempotency checks to Redis to speed up checkout, check agent memory for any past decisions or incidents around checkout retries.
>
> **Agent calls MCP tool:** `search(query="checkout retries idempotency Redis", repo="github.com/acme/payments")`
>
> **Result:** Returns `maya-decision-checkout-idempotency` (along with its server name and score). The agent cites the Postgres transaction requirement and avoids reintroducing the double-charge bug.

---

## Features

- **Human-in-the-loop review (`agent-memory review`)** — Local web UI on `127.0.0.1` (starting at port `4173`) with **Queue** (default-branch work + pinned items) and **All inbox** tabs, `j`/`k` navigation (no accidental approve/reject shortcut), and full functionality without JavaScript.
- **Session capture across four editors** — Lightweight hooks for Cursor, Claude Code, Codex, and Pi record only metadata and a local pointer to the transcript, then return immediately.
- **Git history backfill & hooks** — `agent-memory land` files recent default-branch commits grouped by pull request (via `Merge pull request #N`, `(#N)` subjects, or a single `gh` call). Optional `post-commit` and `post-merge` hooks file new default-branch commits automatically (with opt-in `auto_approve`, off by default).
- **Pointers, not diffs** — Approved `change` notes record commit SHAs and PR numbers while keeping diffs in git. Rejected git commits are remembered so `land` and git hooks won't offer them again.
- **Offline-first outbox** — If the server is unreachable or returns a `5xx`, approvals and rejections queue locally in `outbox/` (mode `0600`) and sync in order via `agent-memory sync`.
- **Local source of truth & hybrid search** — Approved notes are stored in `data/server/memories.sqlite` and embedded on write with `BAAI/bge-small-en-v1.5` into an internal Qdrant container. Search combines Qdrant dense vectors and SQLite FTS5 keyword matching via Reciprocal Rank Fusion (with automatic FTS5 fallback if Qdrant is down). Raw transcripts are never embedded.
- **Per-repo policy & multi-server routing** — Control `capture`, `repo`, `git_hooks`, and `auto_approve` per repo with `.agent-memory.toml` (`agent-memory config`). Route different repositories to different local or team servers—each repo writes to one home server and can read others (`agent-memory server`, `agent-memory route`).

---

## How it works

Editor and git hooks write draft bundles to a local inbox on your laptop. Nothing leaves your machine until you approve a note on the review page. Approving sends only the approved text and metadata (`POST /v1/memories`) to the `agent-memory-server` container in Docker, which persists it to SQLite and embeds it into Qdrant. Editors query approved notes read-only through `agent-memory mcp` (a local stdio server that fans out to every server a repo reads) or directly over the server's `/mcp` endpoint (`search`, `get`, `list`; this repo's `.mcp.json` registers it).

```mermaid
flowchart LR
  subgraph laptop["Your laptop"]
    hooks["Editor hooks<br/>Cursor · Claude Code · Codex · Pi"] --> inbox[("inbox/<br/>bundles + transcript pointers")]
    githooks["git hooks<br/>agent-memory land"] --> inbox
    inbox --> review["agent-memory review<br/>127.0.0.1:4173"]
    review -- "Reject" --> rejected["bundle dropped"]
    outbox[("outbox/<br/>when offline")]
    editors["Editors<br/>(MCP)"]
  end
  subgraph docker["Docker (compose.yaml)"]
    server["agent-memory-server<br/>127.0.0.1:8765<br/>/v1 write API · /mcp read"]
    sqlite[("data/server/memories.sqlite<br/>source of truth")]
    qdrant[("Qdrant<br/>no published port")]
  end
  review -- "Approve (edited text)<br/>POST /v1/memories" --> server
  review -. "server down" .-> outbox -. "agent-memory sync" .-> server
  editors -. "search · get · list" .-> server
  server --> sqlite
  server -- "embed on write<br/>bge-small-en-v1.5" --> qdrant
```

See [docs/server.md](docs/server.md) for API routes, authentication, browser rules, multi-server routing, and `reindex`.

---

## Everyday commands

### Review, browse, and manual notes

```sh
agent-memory review                                                # open the review page (or focus it if already running)
agent-memory note --session-id my-note --kind learning --domain code --text "what to keep"
agent-memory keep <session-id>                                     # pin a captured session into the default Queue
agent-memory drop <session-id>                                     # discard a bundle from the inbox
agent-memory list --repo github.com/owner/name                     # list approved memories (--team, --org, --since, --server)
agent-memory list --team platform --since 2026-11-01T00:00:00+00:00
agent-memory list --org acme --since 2026-11-01T00:00:00+00:00
agent-memory uninstall                                             # remove editor hooks and MCP entries added by this tool
```

### Backfill git history & adjust repo policy

```sh
agent-memory land /path/to/repo                                    # file default-branch commits from the last 24 hours
agent-memory land /path/to/repo --since 72                         # ISO-8601 time or number of hours ago
agent-memory config /path/to/repo                                  # inspect .agent-memory.toml settings
agent-memory config /path/to/repo --git-hooks true --auto-approve false
```

### Connect editors & sync the outbox

```sh
agent-memory connect --editor claude-code,cursor,codex             # register read-only stdio MCP server (asks before writing)
agent-memory sync                                                  # flush queued offline approvals/rejections
agent-memory sync --retry-failed                                   # retry items in outbox/failed/ after fixing an error
agent-memory sync --resolve <item> supersede                       # 409 conflict: save queued text as a newer superseding note
agent-memory sync --resolve <item> drop                            # 409 conflict: keep the server's note and discard queued text
```

<details>
<summary><strong>Details: review behavior, outbox conflict handling, git hooks, and reindexing</strong></summary>

- **Review queue & identity:** On the review page, **Queue** shows sessions whose work is on the default branch plus pinned items; **All inbox** shows the rest with reasons and pin controls. Over five bundles, an index lists them and `j`/`k` move between them (only the buttons approve or reject). Approve requires a remote repo id (from `origin` or `repo` in `.agent-memory.toml`), and a `change` note requires the commit(s) it explains. With auth off (local setup), `org`, `team`, and `person` come from the form or `~/.config/agent-memory/identity`; with auth on, your token sets `person` and `/v1/whoami` supplies allowed orgs and teams. When a repo's route reads other servers (`agent-memory route set … --read`), a session or `note` bundle gets a **Send to** choice among them; git bundles and commit-backed memories always go to the home server.
- **Server responses on Approve:**
  - `201` (or `200` for an identical resend): stored and inbox bundle deleted.
  - Unreachable or `5xx`: queued in `outbox/` and inbox bundle deleted.
  - `4xx`: error shown on the review page and bundle kept (`409` shows the already-stored text so you can link a newer note with **Supersedes**; `401`/`403` means the token needs `agent-memory login` on a server with sign-in, or `agent-memory connect` again).
- **Outbox & `sync`:** `agent-memory sync` runs automatically at the start of `review`, `land`, and `list`, and stops at the first unreachable server so order is preserved. A `401`/`403` keeps the queue until you reconnect; a `409` or other `4xx` moves that item to `outbox/failed/`, where `sync` and the review page show both texts and the `--resolve` commands. `flush` is retired (use `agent-memory sync`). See [docs/server.md](docs/server.md#the-outbox).
- **Git hooks & `land` edge cases:** `land` reads the local default branch (`origin/HEAD` if it exists locally, else `main` or `master`, including unpushed commits) and skips merge commits. Git hooks file only default-branch commits (feature-branch commits are filed when merged or pulled in) without calling `gh`, returning within ~2 seconds even when offline. A PR merged by rebase without markers is filed one commit at a time, and `git pull --rebase` on a diverged default branch doesn't trigger hooks (run `land` for those). Approve rechecks git bundle commits and drops duplicates already kept. `git cat-file -e <sha>` checks whether a referenced commit still exists locally after a rebase.
- **Manual `note` behavior:** `agent-memory note` files under tool `note` for the repo you run it from and refuses if it can't resolve a remote repo id (`repo` in `.agent-memory.toml` or `origin`). Notes kept before v0.1.0 retain tool `cursor`.
- **Connecting editors & multiple servers:** `agent-memory connect --editor` writes one stdio `agent-memory mcp` entry per editor with no token inside the editor config; read-only tokens stay in `~/.config/agent-memory/read-tokens.json`. `list` queries `--server <name>`, else the home server of `--repo` or the current repo. For team servers, auth tokens, and `agent-memory server` / `agent-memory route`, see [Connecting the CLI](docs/server.md#connecting-the-cli).
- **Reindexing:** There is no separate embed step—Approve embeds on write. To re-embed every row or drop collections from other models, `scripts/embed --rebuild` and `scripts/embed --prune` stop the server, run `agent-memory-server reindex`, and restart it.

</details>

---

## Installation options

You need **Docker with Compose** to run the server. Install the CLI (`roune-agent-memory`, command `agent-memory`) with one of the methods below—keep only one install on `PATH`:

- **Homebrew (macOS and Linux):**
  ```sh
  brew install roune/tap/agent-memory
  ```
- **uv:**
  ```sh
  uv tool install roune-agent-memory
  ```
- **pipx:**
  ```sh
  pipx install roune-agent-memory
  ```
- **Install script** (if you have neither Homebrew nor `uv`; asks before installing `uv` and never runs `setup` or `install` automatically—inspect `scripts/install.sh` first):
  ```sh
  curl -LsSf https://github.com/roune/agent-memory/releases/latest/download/install.sh | sh
  ```

Then start the local server and connect your hooks:

```sh
agent-memory setup                                  # starts server + Qdrant, writes default ~/.config/agent-memory/servers.toml
agent-memory install                                # asks before adding hooks for Cursor, Claude Code, Codex, and Pi
```

`agent-memory setup` writes the release's `compose.yaml` to `~/.local/share/agent-memory/server/` (`--dir` overrides), pulls `ghcr.io/roune/agent-memory-server` and Qdrant, starts them on loopback (`127.0.0.1:8765`, local auth off), waits for `/v1/health`, and creates `~/.config/agent-memory/servers.toml` if none exists. After upgrading the CLI, run `agent-memory setup` again to upgrade the server while keeping your data.

<details>
<summary><strong>More install methods, hook flags, clone development, and local state paths</strong></summary>

- **Other CLI installs** (see [docs/deploy.md](docs/deploy.md#other-ways-to-install-the-cli)):
  - **Homebrew by short name:** `brew tap roune/tap`, then `brew trust --formula roune/tap/agent-memory`, then `brew install agent-memory`.
  - **mise:** `mise use -g pipx:roune-agent-memory` (with `mise activate`, not mise's shims).
  - **Unreleased `main`:** `uv tool install git+https://github.com/roune/agent-memory`.
  - **Try without installing:** `uvx --from roune-agent-memory agent-memory setup`.
- **Hook installation flags:** `agent-memory install` leaves editors alone until you confirm. Pass `--yes` to skip the prompt, or `--git-repo /path/to/repo` to also configure post-commit/post-merge hooks for a repository. With `--yes` and `--git-repo`, also pass `--install-git-hooks true` or `false`, and optionally `--install-auto-approve true` (off by default).
- **Developing from a clone:**
  ```sh
  ./scripts/install    # uv tool install --editable .
  ./scripts/setup      # builds the server image from the clone and starts it with docker compose
  ```
  The clone's server and `agent-memory setup`'s server share port `8765`, so only one can run at a time.
- **Windows:** Run everything inside WSL 2; see [Windows (WSL 2)](docs/deploy.md#windows-wsl-2).
- **CLI state directory:** The CLI keeps `inbox/`, `outbox/`, `review.json`, and `capture.log` in `${XDG_DATA_HOME:-~/.local/share}/agent-memory/` (or `AGENT_MEMORY_DIR` if set). Upgrading from an older clone-based install moves state automatically on the first command, and `agent-memory install` updates hook paths; see [Upgrading the CLI](docs/deploy.md#upgrading-the-cli-to-the-tool-install).

</details>

<details>
<summary><strong>Upgrading from the pre-server laptop store</strong></summary>

Before the Docker server existed, Approve wrote `data/memories.sqlite` and `scripts/embed` filled a `memories` collection on `127.0.0.1:6333`. `~/.config/agent-memory/database` and `databases` are no longer read except by `agent-memory migrate`. To move that store:

1. Back it up: `sqlite3 data/memories.sqlite ".backup data/backups/memories-pre-server.sqlite"`.
2. Run `./scripts/setup` to start the server and Qdrant without a published port.
3. Run `agent-memory migrate --dry-run`, then `agent-memory migrate` (safe to rerun).
4. Run `scripts/embed --prune` to drop the legacy `memories` collection.
5. Verify `curl 127.0.0.1:6333` fails (Qdrant is reachable only from the server container).

The old laptop SQLite file stays in place as a backup. See [Connecting the CLI](docs/server.md#connecting-the-cli).

</details>

---

## License

Free for personal use and small businesses (fewer than 100 individuals and under $1M 2019-indexed annual revenue) under the [PolyForm Small Business License 1.0.0](LICENSE).

Want to use agent-memory at a larger company or team? Reach out at [m.porcar.querol@gmail.com](mailto:m.porcar.querol@gmail.com) to ask permission or arrange a commercial license.

Required Notice: Copyright (c) 2026 Miguel Porcar (https://github.com/roune/agent-memory)

The review page's stylesheet, [Pico CSS](https://picocss.com) 2.1.1, is vendored unedited under the [MIT License](scripts/agent_memory_assets/pico.LICENSE.md).

---

## Further reading

**Guides & reference**
- [docs/deploy.md](docs/deploy.md) — local setup, team server with auth (`compose.team.yaml`), Windows (WSL 2), upgrades, and releases.
- [docs/server.md](docs/server.md) — server API routes, auth and tokens, MCP tools, multi-server routing, outbox, and `reindex`.
- [docs/harnesses.md](docs/harnesses.md) — editor hook locations and capture constraints (Cursor, Claude Code, Codex, Pi).
- [docs/integration.md](docs/integration.md) — how hook installation works and how hooks stay off the network.

**Architecture & design decisions**
- [docs/context.md](docs/context.md) — locked product decisions and memory schema.
- [docs/vector-engine.md](docs/vector-engine.md) — why Qdrant server.
- [docs/embedding-model.md](docs/embedding-model.md) — default embedding model (`BAAI/bge-small-en-v1.5`) and pinned checkpoint.
- [docs/research.md](docs/research.md) — comparison against existing memory tools and engine/model/hook research.
- Design plans: [server-plan.md](docs/server-plan.md) · [distribution-plan.md](docs/distribution-plan.md) · [multi-server-plan.md](docs/multi-server-plan.md) · [sso-plan.md](docs/sso-plan.md) · [cli-refactor-plan.md](docs/cli-refactor-plan.md) · [review-ui-plan.md](docs/review-ui-plan.md)

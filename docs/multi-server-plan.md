# Multi-server plan

Status: drafted on 30 November 2026 from Miguel's answers on 29 and 30 November, and approved by him as an outline the same day. Three read-only checks of the code and the editors' behaviour fed it (see [What was checked](#what-was-checked)). This PR is the plan; the work is the PRs below. PRs 0 to C4b are merged (#40 to #49, 3 December 2026), and v0.3.0 ships them. C4b's editor probe ran only in the Claude Code CLI; Cursor, Codex and the Claude desktop app are still unconfirmed (see [Editors](#editors)).

This plan covers two things:

- **Several server stacks on one machine.** Today one machine runs one agent-memory server: one compose project, one folder, one Qdrant, port 8765. A person who works for two clients, or keeps work and personal memories apart, can't run a second one without editing files by hand.
- **A repo that reads more than one server.** Today the CLI sends each repo to one server, through per-repo mode (`servers` and `tokens` in `~/.config/agent-memory/`). The editor sees every server as a separate MCP entry, with no hint of which repos each one holds. From the backend repo you can't easily ask how something is done in the frontend repo when the frontend's memories live on another server.

It ends in an ordered list of PRs, in the style of [server-plan.md](server-plan.md) and [distribution-plan.md](distribution-plan.md). The server-side PRs (S1–S3) and the client-side PRs (C1–C4b) are separate. Each PR can be reviewed on its own, and `python3 -m unittest discover -s scripts -p 'test_*.py'` and `scripts/test-server` pass at every commit.

This plan supersedes two parts of [server-plan.md](server-plan.md):

- **Its per-repo parts:** the `servers` file, `mode = per-repo`, and its promise that "the MCP instructions text says which repos each server holds", which never shipped.
- **With C4b, its editor entries:** the HTTP entries `connect --editor` writes and their per-editor `editor-<tool>` tokens give way to one local `agent-memory mcp` entry. The server's `/mcp` stays, for direct HTTP clients such as this repo's `agent-memory-dev`.

## What stays locked

These come from [context.md](context.md) and the "Do not" list in `AGENTS.md`. This plan doesn't reopen them:

- **Qdrant server, private to its stack.** Each stack keeps its own Qdrant, which only that stack's server container reaches. No Qdrant is shared between servers.
- **The default model and its revision.** Unchanged. Each stack runs the published image.
- **One store per server, repos as tags.** A route splits repos by who owns them or who may read them, such as one client and another. It is not a server per repo, which would be the per-repo database `context.md` rules out.
- **No write tool on MCP.** The new `agent-memory mcp` is read-only. Writes still go only through `/v1`, from Approve, `sync`, the git hooks and `migrate`.
- **No automatic retrieval.** Queries stay on demand, through MCP tools the agent chooses to call.
- **No runtime dependencies for the CLI.** The package keeps `dependencies = []`. `agent-memory mcp` is written with the standard library.
- **Editor files change only after a yes.** `connect --editor` keeps its preview and its question.
- **One PR per piece.**

Two more, decided here:

- **Routing stays on the laptop.** `.agent-memory.toml` gets no `server` key. A repo you clone can't send your approved notes to a URL it names.
- **Config is managed through the CLI.** Every client setting in this plan has a command. The files under `~/.config/agent-memory/` are the CLI's storage. They stay readable, but the docs never ask anyone to edit them.

No wording in `context.md` needs to change.

## Decisions

From Miguel's answers on 29 and 30 November 2026:

| Question | Decision |
| --- | --- |
| Server stacks | **Separate stacks, made configurable.** Each instance has its own compose project, folder, `data/`, Qdrant and host port. A shared Qdrant and a server that holds several stores were considered and set aside (see [Out of this plan](#out-of-this-plan)). |
| Port of a named instance | **`--port` is required** with `--name`. The unnamed default instance keeps 8765. |
| Writes | **One home server per route.** Approve, Reject, `land`, the git hooks and session-end auto-approve send to it. A memory is never sent to two servers. |
| Reads | **Each route has a read set:** its home server plus any extra servers. A `*` route is the global one. With no `*` route, a repo that matches no route is refused, so its notes can't land on another client's server by accident. |
| "Send to" on the review page | **Session and `note` bundles only.** They can go to any server in their route, home by default. Git bundles and every Reject stay on home, because commit dedupe asks home only. |
| Commands | **`agent-memory server add\|list\|remove`** and **`agent-memory route set\|list\|remove\|show`**. `connect --url` stays, as the shorthand for one server. |
| Editors | **One stdio entry per editor, `agent-memory mcp`.** It finds the project, fans read calls out to the route's read set, and keeps tokens out of editor files. In Cursor the agent passes `project`. |
| PR split | **Server PRs and client PRs are separate.** |
| Review | **Every PR gets an independent Opus review** of the PR and of every line of code it adds, this one included. See [Review of every PR](#review-of-every-pr). |

## What was checked

Three read-only checks ran on 30 November 2026: the server side, the client's config and commands, and how each editor starts a stdio MCP server. Line numbers are on `main` at `2f53f15`.

### Server side

- **Compose interpolation is enough for a second port.** Nested defaults work: `${AGENT_MEMORY_ALLOWED_HOSTS:-127.0.0.1:8765,127.0.0.1:${AGENT_MEMORY_PORT:-8765},localhost:${AGENT_MEMORY_PORT:-8765}}` renders as expected with Compose 2.2.3 (`docker compose -f - config`, nothing written).
- **`127.0.0.1:8765` has to stay in the allowed hosts.** The image's health check (Dockerfile), `scripts/image-health` and CI's `docker exec` checks all send that Host from inside the container, and any Host not listed gets a 421 (`agent_memory_server/app.py:93`). The container port stays 8765; only the published port moves.
- **`setup` assumes one instance.** `server_setup.py:45-53` holds `PROJECT`, `URL`, `PORT` and the record name, `check_port` (`:341`) knows one port, and the record `~/.config/agent-memory/setup` holds one `dir`.
- **`docker compose ls` doesn't show ports**, so `setup` can't tell which project holds a port from it. `docker ps --filter publish=<port>` can (CI already uses it, `.github/workflows/test.yml:440`).
- **A shell variable reaches every instance.** `run_docker` passes the parent environment through (`server_setup.py:81`), and a shell variable beats `.env`. An exported `AGENT_MEMORY_PORT` would apply to whichever instance setup starts.
- **The compose files are otherwise ready.** They have no `container_name`, no named volumes and no Qdrant port. A distinct project name already gives each instance its own containers, network and Qdrant.
- **`/v1/health` needs no token.** A list of repos there would show repo names to anyone who can reach the server, auth on or off. It belongs on a route that needs `read`.
- **Search is MCP-only.** No `/v1` route searches. `mcp_tools.search` (`agent_memory_server/mcp_tools.py:156`) can be called from a REST route; its `QueryError` mixes caller mistakes and server trouble, so a route needs the two told apart.
- **The server's `/mcp` has exactly three tools.** Tests and CI assert `get`, `list`, `search` (`scripts/test_server_mcp.py:280`, `test.yml:257`). Its instructions are static, built once at startup.
- **Listing repos is cheap.** No store method does it today, but `memory_repo_occurred (repo, occurred_at)` (`store_core.py:81`) covers `SELECT repo, count(*), max(occurred_at) … GROUP BY repo`.

### Client side

- **Every write picks its server in one place,** `server_for` (`agent_memory.py:1160`), through `server_client.target`.
- **The outbox finds a token by URL** (`outbox.py:275`), including for a URL no longer configured, so a queued item still sends after a config change.
- **Remote ids keep the case of the path.** `normalize_remote_url` lower-cases the host only, and a `repo =` override in `.agent-memory.toml` is used as written (`agent_memory.py:902-934`). A glob such as `github.com/acme/*` has to match without case.
- **The hooks already keep a bundle when no server fits.** A `ConfigError` from `server_for` keeps the inbox bundle (`agent_memory.py:775`, `:1757`), so strict routing needs no new failure path in the hooks.
- **Commit dedupe asks the home server only:** `land`, the git hook, session-end auto-approve and Approve's re-check of a git bundle all call `/v1/commits/status` on the repo's one server.
- **A renamed editor entry can be lost.** When an entry's name changes and the mint for the new name fails, the old one is still removed as stale (`agent_memory.py:3702-3712`).

### Editors

How a user-level stdio MCP server learns the project it serves:

| Editor | What the server gets | Confidence |
| --- | --- | --- |
| Claude Code | `CLAUDE_PROJECT_DIR` in its environment, user scope included; it also answers `roots/list`. One server process per session. ([docs](https://code.claude.com/docs/en/mcp)) | high |
| Codex | It starts in the thread's folder when the entry has no `cwd`. No roots. One process per chat. (openai/codex `core/src/session/mcp.rs`) | medium-high |
| Cursor | It starts in `$HOME`, one process for every window, and its roots are the union of all open projects. It can't tell which project asks. ([docs](https://cursor.com/docs/mcp), and the installed 3.32.10 bundle) | medium |

- **The MCP spec moved on, the editors haven't yet.** The current revision, 2026-07-28, drops `initialize` and deprecates roots. All three editors still open stdio servers with `initialize`; Codex sends `2025-06-18`. A server that answers `initialize` for the 2024–2025 versions and returns -32601 for `server/discover` works with all three.
- **Standard library is enough.** Stdio MCP is one JSON message per line. Stdout carries only protocol messages; logs go to stderr.
- **Limits to respect:** Codex gives a tool call 60 seconds by default. Claude Code cuts server instructions after 4,096 characters.
- **Not confirmed:** what Cursor's `${workspaceFolder}` means in the global `mcp.json`, and the working folder of a stdio server in the Claude desktop app, where one report says `$HOME` ([#75266](https://github.com/anthropics/claude-code/issues/75266)). C4a doesn't depend on either. C4b's probe was to settle them, and they are still open (next point).
- **C4b's probe, 1 December 2026: the Claude Code CLI only (2.1.332).**
  - Run from a subfolder, it starts a stdio server in the session's folder, with `CLAUDE_PROJECT_DIR` set to that same folder, not the repo root. `agent-memory mcp` resolves it to the repo root.
  - It sends `server/discover` first, then falls back to `initialize` 2025-11-25.
  - End to end, it answered a question from `agent-memory mcp`'s `search`, against a v0.3.0 server.
  - Still unconfirmed: Cursor (its agent CLI needed a login), Codex (not installed on the machine checked), and the Claude desktop app.

## Target shape

```mermaid
flowchart LR
  subgraph laptop["Laptop"]
    cli["agent-memory review · land · git hooks"]
    cfg[("~/.config/agent-memory/<br/>servers.toml · tokens · read-tokens.json")]
    mcp["agent-memory mcp<br/>(stdio, read-only)"]
    editor["Claude Code, Cursor, Codex"]
    editor -- "search · get · list · repos" --> mcp
    cli -. reads .-> cfg
    mcp -. reads servers.toml and read-tokens.json .-> cfg
  end
  subgraph a["stack: default, server personal (127.0.0.1:8765)"]
    sa["agent-memory-server"] --> qa[("Qdrant")]
  end
  subgraph b["stack: globex (127.0.0.1:8766)"]
    sb["agent-memory-server"] --> qb[("Qdrant")]
  end
  team["Acme's team server<br/>https://memory.acme.internal"]
  studio["Studio's server<br/>https://memory.studio.example"]
  cli -- "writes to the route's home" --> team
  cli -- "/v1" --> sa
  cli -- "/v1" --> sb
  mcp -- "/v1/search · /v1/repos · /v1/memories" --> team
  mcp -- "read only" --> studio
  mcp --> sa
  mcp --> sb
```

Each stack is what `compose.yaml` runs today, under its own project name and port. The laptop holds one routing config. Writes go to one server per memory. Reads fan out across the route's read set.

### The config, by example

You work on Acme's backend. Acme's team server holds its memories. The frontend is built by an agency, Studio, whose server holds the frontend's memories and gave you a read token. You also work for a second client, Globex, on a local stack of its own, and keep personal notes on the default local stack.

```
agent-memory server add acme     --url https://memory.acme.internal --token-stdin < acme-token.txt
agent-memory server add studio   --url https://memory.studio.example --token-stdin < studio-token.txt
agent-memory server add globex   --url http://127.0.0.1:8766
agent-memory server add personal --url http://127.0.0.1:8765

agent-memory route set 'github.com/acme/*'   acme --read studio
agent-memory route set 'github.com/globex/*' globex
agent-memory route set '*'                   personal

agent-memory route show            # in a clone of github.com/acme/backend
# github.com/acme/backend matches github.com/acme/*
#   home: acme (https://memory.acme.internal)
#   reads: acme, studio
```

From the backend clone, an agent can then search Studio's server for how the frontend does something, while every note you approve there still goes to Acme's.

The CLI stores that as `~/.config/agent-memory/servers.toml`:

```toml
# Written by agent-memory. Change it with `agent-memory server` and `agent-memory route`.

[servers.acme]
url = "https://memory.acme.internal"

[servers.studio]
url = "https://memory.studio.example"

[servers.globex]
url = "http://127.0.0.1:8766"

[servers.personal]
url = "http://127.0.0.1:8765"

[[routes]]
repo = "github.com/acme/*"
home = "acme"
read = ["studio"]

[[routes]]
repo = "github.com/globex/*"
home = "globex"

[[routes]]
repo = "*"
home = "personal"
```

A second server is for repos someone else owns or another client's work, not one server per repo. An exact route, such as `github.com/acme/legacy-api`, is for a single repo whose memories live with another owner. Server names, like instance names, match `[a-z0-9][a-z0-9-]{0,31}`.

Tokens stay out of it. Write tokens are in `tokens` (URL = token). The read tokens for `agent-memory mcp` are in `read-tokens.json`, with each token's id. Both files are mode 0600.

### Resolving a repo

`route_for(remote_id)` returns the home server and the read set:

1. An exact pattern wins.
2. Then the glob with the longest text before its first `*`. `*` matches anything, `/` included, so `github.com/acme/*` covers GitLab-style subgroups too. Patterns use `*` only.
3. Then `*`.
4. Otherwise a `ConfigError` that names `agent-memory route set`.

Matching ignores case. The read set is the home server first, then the route's `read` names in order, without repeats.

### What is not a boundary

The read set decides which servers the agent asks by default. It is not a security boundary between servers on one laptop: the laptop holds a read token for each server, and an agent may pass any `project`. Keeping two clients' memories apart from each other's agents needs separate OS users or machines. This is the same caveat [server-plan.md](server-plan.md#agent-memory-connect) gives for auth off.

## Review of every PR

For each PR in this plan (0, S1–S3, C1, C2a, C2b, C3, C4a, C4b):

- **After the PR is opened, an independent read-only Opus agent reviews it,** in the background. Its brief: the PR URL and branch, that PR's section below, AGENTS.md "Do not", the locked decisions in [context.md](context.md), and what the PR claims.
- **It reviews the PR as a whole** (scope, docs, tests, what it leaves out) **and every line of code it adds.**
- **It changes nothing:** no edits, commits, pushes or PR comments. It never touches a real Qdrant or anything under `data/`.
- **Its main findings are checked before they are relayed,** as a verdict plus findings ranked blocking, should-fix and nit.
- **Blocking and should-fix findings are fixed** in a new commit on the same PR. Nits go in that PR's review-findings file, `multi-server-<pr>-review-findings.md`. These files sit in the shared side-session notes folder, next to the earlier PRs' findings files, and are never committed.
- **The next PR is stacked only once those fixes are in.** It's a second opinion, not merge approval.

## PRs, in order

They are built in the order of the table, each stacked on the one before, so the server PRs land first. Only C2b and C4a need a server PR.

| PR | Side | Needs |
| --- | --- | --- |
| 0 This plan | – | nothing |
| S1 The host port in the compose files | server | 0 |
| S2 `agent-memory setup --name --port` | server | S1 |
| S3 Read routes: `/v1/search` and `/v1/repos` | server | 0 |
| C1 Named servers and routes, resolved from config | client | 0 |
| C2a `agent-memory server` and `agent-memory route`, and the config move | client | C1 |
| C2b The other readers move to routes | client | C2a, and S2 for setup's part |
| C3 "Send to" on the review page | client | C2a |
| C4a `agent-memory mcp`, run by hand | client | S3 and C2a |
| C4b Editor entries for `agent-memory mcp` | client | C4a and C2b |
| A release | – | all of them |

S2 is on the server side because it starts and records server stacks, even though its code ships in the CLI package.

### PR 0: This plan

- **Scope:** `docs/multi-server-plan.md`, linked from the README's "Where to read next" and from `AGENTS.md`.
- **Tests:** none.
- **Migration:** none.

### PR S1: The host port in the compose files

- **Scope:**
  - `compose.yaml` and its byte-identical copy `scripts/agent_memory_assets/compose.yaml` publish `"127.0.0.1:${AGENT_MEMORY_PORT:-8765}:8765"`.
  - `compose.team.yaml` publishes `"${AGENT_MEMORY_BIND:-127.0.0.1}:${AGENT_MEMORY_PORT:-8765}:8765"`.
  - The local default for `AGENT_MEMORY_ALLOWED_HOSTS` becomes `127.0.0.1:8765,127.0.0.1:${AGENT_MEMORY_PORT:-8765},localhost:${AGENT_MEMORY_PORT:-8765}`. The team file already puts `127.0.0.1:8765` in front of the names it requires.
  - A repeated `127.0.0.1:8765` on the default port is harmless: the server builds a set.
  - Unchanged: the container port, `serve --port`, the Dockerfile and its health check.
- **Tests:**
  - The literal port lines in `test_packaging.py` (`:618`, `:626`) and `test_cutover.py` (`:1021`).
  - Release-check and the packaging test keep the packaged copy byte-equal.
  - CI's `release-image` job starts a second no-clone stack beside the first, with `AGENT_MEMORY_PORT=8766` and another project name. It checks that the second container turns healthy, that `Host: 127.0.0.1:8766` gets a 200, and that the first stack still answers on 8765.
- **Docs:** [deploy.md](deploy.md) gets "Two stacks by hand" (another folder, `AGENT_MEMORY_PORT` in its `.env`, `connect`), and [server.md](server.md#settings) notes that `AGENT_MEMORY_PORT` is read by compose, not by the server.
- **Migration:** none. Without the variable, everything is as before.

### PR S2: `agent-memory setup --name <name> --port <port>`

- **Instances:**
  - **The default instance is today's:** name `default`, port 8765, folder `${XDG_DATA_HOME:-~/.local/share}/agent-memory/server`, project `agent-memory-server`. Every existing install is that instance, untouched.
  - **A named instance:** folder `…/agent-memory/server-<name>`, project `agent-memory-server-<name>`, the port given.
  - Names match `[a-z0-9][a-z0-9-]{0,31}`; `default` is the unnamed one's.
  - `--name` without `--port` is refused the first time. `--port` without `--name` is refused: the default instance keeps 8765.
  - `--dir` still picks the folder, per instance.
- **The record** (`~/.config/agent-memory/setup`):
  - A bare `dir =` keeps meaning the default instance, so old records read the same.
  - Named instances add `dir.<name> =` and `port.<name> =`.
  - A rerun with `--name` alone reuses the recorded port. A different `--port` rewrites the instance's `.env` and restarts it, and prints that the CLI's server URL changed.
- **The port reaches compose two ways:** `setup` writes `AGENT_MEMORY_PORT` into the instance's `.env`, and sets it in the environment of every `docker compose` call, so a variable exported in the shell can't move another instance.
- **Checks before anything is written:**
  - `check_port` takes the instance's port. When the port answers, it names the holder with `docker ps --filter publish=<port>`, since `docker compose ls` doesn't show ports. `port_holder` takes the URL.
  - The project check looks for that instance's project name, and its advice names `--name` and `--dir`.
- **New output:**
  - `setup --list` prints each recorded instance: name, port, folder, and whether its project runs.
  - `--print-dir` takes `--name`.
  - The closing lines print `docker compose -p agent-memory-server-<name> … logs` and `down` for that instance.
- **The version warning:** `_is_local_server` (`server_client.py:315`) counts a loopback URL on a recorded instance's port as local, and the advice names `agent-memory setup --name <name>`.
- **The CLI's config:** the default instance keeps today's behaviour. For a named instance, `setup` writes no config and prints the command that connects it. C2b replaces that with `server add`.
- **Unchanged:** the clone's `scripts/setup` stays one dev instance on 8765. A named instance can run beside it.
- **Tests:** `test_server_setup.py` (the options, `port_holder` with a URL, the record with several instances, the compose argv per project, refusals) and `test_version_warning.py`.
- **CI:** the job that runs the built wheel's `setup` also runs `setup --name second --port 8766`. It checks both `/v1/health` answers, that `setup --list` names both, and that `down` on one leaves the other answering.
- **Docs:** [deploy.md](deploy.md) gets "Several servers on one machine", and the upgrade table says to run `setup --name <name>` once per instance.
- **Migration:** none.

### PR S3: Read routes: `/v1/search` and `/v1/repos`

- **`POST /v1/search`**, read scope:
  - The body is `{query, repo?, domain?, kind?, org?, team?, person?, limit?}`. Any other key is a 400, checked the way `rules._object` checks bodies, so a body can't collide with the function's own arguments.
  - It calls `mcp_tools.search` through `run_in_threadpool` and answers in the same shape: `{query, filter, results, not_yet_searchable}`, with the superseded order applied.
  - `QueryError` gets two subclasses. A caller mistake (blank or too long query, bad `limit`, unknown filter) is a 400. Server trouble (Qdrant down, the collection missing, an embedder mismatch, a `StoreError`) is a 503. MCP's answers don't change.
- **`GET /v1/repos`**, read scope: `{repos: [{repo, memories, last_occurred_at}]}`, from one `GROUP BY repo` on the covering index. `/v1/health` doesn't change, because it needs no token.
- **One ranking rule:** `supersedes_first` moves from `mcp_tools.py` to `store_core.py`, so C4a merges results with the same rule without importing the server package.
- **Client:** `server_client.Client` gains `search()` and `repos()`.
- **Unchanged:** the server's `/mcp` keeps its three tools and its instructions.
- **Tests:**
  - `test_server_app.py`: both routes in the browser-rules list, the auth-on 401 list, read vs write scope, the 400 and 503 cases.
  - `stub_server.py`: a branch for each route (search by substring over its rows).
  - `test_server_client.py`: `Client.search` and `Client.repos` against the real app through the test opener.
  - The ranking tests follow `supersedes_first` to its new module.
- **Docs:** the routes table in [server.md](server.md#routes).
- **Migration:** none.

### PR C1: Named servers and routes, resolved from config

This PR changes nothing for an existing user. It adds the model and makes the write paths use it.

- **Storage:** `~/.config/agent-memory/servers.toml`, mode 0600, read with `tomllib`. It holds `[servers.<name>] url` and `[[routes]] repo, home, read`. Server names follow the rule in [The config, by example](#the-config-by-example); C1 defines it, and S2 uses the same rule for instance names. A file the CLI can't read, a route naming an unknown server, or a pattern with anything but `*` as a wildcard is a `ConfigError` that names the file and the route.
- **Tokens stay in `tokens`,** URL = token. `token_for(url)` keeps answering by URL, so the outbox is unchanged.
- **Resolution:** `server_client.route_for(remote_id)` as in [Resolving a repo](#resolving-a-repo). `target()` and `server_for()` return the home server, so Approve, Reject, `land`, the git hook and session-end auto-approve change in one place.
- **Without `servers.toml`, the old files are read and converted in memory.** Nothing is written:
  - The `server` file becomes a server named `default` and a `*` route to it.
  - In per-repo mode, each `servers` line becomes a server named after its host (as `editors.entry_names` names them today, with the port or a number on a clash) and an exact route.
  - A converted name longer than the name rule allows is cut and given a short hash of the URL, so a long corporate host name still loads.
  - Matching a remote id now ignores case, where `read_servers().get` matched exactly (`server_client.py:139`). Two remote ids that differ only in case would now share a route. The tests say so.
- **Strict routing needs nothing new in the hooks:** a repo no route matches makes `server_for` raise `ConfigError`, which already keeps the bundle. Review shows the error, which names `agent-memory route set`.
- **Tests:**
  - Resolution: exact before glob, the longest glob, case, `*`, strict, the read set's order and repeats.
  - Both old layouts give the same targets as before, a long host name included. Today's per-repo tests pass unchanged.
  - A broken `servers.toml` is refused with its path.
- **Docs:** none yet. The commands arrive in C2a, and the docs with them.
- **Migration:** none. Nothing writes `servers.toml` in this PR.

### PR C2a: `agent-memory server` and `agent-memory route`, and the config move

- **`server add <name> --url <url> [--token-stdin]`:**
  - It calls `/v1/whoami` first and writes nothing if that fails, as `connect` does.
  - With auth off, a token isn't saved.
  - The same name again replaces its URL and token.
  - It prints `connected to <url> as <who>`, and whether the token can write.
- **`server list [--json]`:** for each server, its name, URL, auth, who you are connected as, whether it answers (2-second timeout), its version, the routes that use it, and the folder when it's a `setup` instance.
- **`server remove <name>`:** refuses while a route uses it, naming the routes, and while outbox items wait for its URL, naming `agent-memory sync`. It leaves its token in `tokens`, because a failed item may still need it, and says so.
- **`route set <pattern> <home> [--read <name>,…]`, `route remove <pattern>`, `route list [--json]`, and `route show [<folder or remote id>]`.** The servers must exist. `route show` defaults to the current folder and prints the remote id, the pattern it matched, the home server and the read set.
- **`connect` stays the shorthand:**
  - `connect --url U [--token-stdin]` is `server add default --url U`, plus `route set '*' default` when there is no `*` route.
  - `connect --repo R --url U` adds a server named after U's host, and an exact route for R.
  - `--mode` is accepted and ignored, with one line saying routes replace it.
- **The first write moves the config:** the first `server`, `route` or `connect` that writes turns the in-memory conversion from C1 into `servers.toml`, moves the `server` file's token into `tokens`, and from then on prints one note, as `warn_legacy` does, that `server` and `servers` are no longer read. Nothing is deleted. The hooks never write config.
- **`NO_SERVER` and `explain()`** name `agent-memory server add` and `route set`.
- **Tests:** `test_server_client.py` covers the commands, whoami before writing, mode 0600, the move from both old layouts, and `server remove`'s refusals. `connect` keeps its current tests, plus one each for `--mode` and `--repo` under routes.
- **Docs:** [server.md](server.md#connecting-the-cli) (the config table, the commands, and how an old config moves), the README's connect section, and the `connect` sentence in `AGENTS.md`.
- **Migration:** automatic, on the first write, as above. A person who never runs a config command keeps working from the old files.

### PR C2b: The other readers move to routes

- **`list`** gains `--server <name>`, and defaults to the current repo's home server. `--database` becomes a hidden alias that takes a remote id.
- **`setup`:**
  - The default instance adds `default` and a `*` route when no config exists.
  - A named instance runs `server add <name> --url http://127.0.0.1:<port>`. It refuses when that name already belongs to a server with another URL, and prints a `route set` line to use the server.
- **The clone's `scripts/setup`** writes `~/.config/agent-memory/server` today (`scripts/setup:92-101`). It now adds the server through the same function as `setup`, and says what it wrote. Once `servers.toml` exists, it no longer reports writing a file that is ignored.
- **`migrate`** sends each row to its repo's home server. With strict routing, it lists the repos no route matches and exits 1 before sending anything; `--dry-run` lists them too.
- **The review page:** its banner shows one line for each server the page's bundles use. The version warning (`warn_server_version`, `agent_memory.py:2796-2810`) checks each of those servers, not only the `server` file's URL.
- **`connect --editor`** reads the named servers and names each entry `agent-memory-<name>`. The `*` route's home server stays `agent-memory`. An entry whose new name's mint failed keeps its old entry, which fixes the loss described in [What was checked](#client-side).
- **Strict routing and Reject:** a git bundle whose repo matches no route can't be rejected, because Reject needs a server for the rejected commits (`reject_bundle`, `agent_memory.py:1285-1289`). The page says to add a route first.
- **Tests:**
  - `test_cutover.py`, `test_editors.py`, `test_server_setup.py` and `test_version_warning.py` move to routes. Each old per-repo test keeps a twin that runs from the old files.
  - CI:
    - The image job's checks on the `server` file after `connect` (`test.yml:298` and `:301`, file absent, then mode 600) check `servers.toml` and `tokens` instead.
    - The `grep -qx "url = http://127.0.0.1:8765"` (`test.yml:460`) becomes a check on `agent-memory server list --json`.
- **Docs:** [deploy.md](deploy.md), with a team server and a local one side by side, and the `list` section of the README.
- **Migration:** none beyond C2a's.

### PR C3: "Send to" on the review page

- **Which bundles:** session and `note` bundles get a "send to" select with their route's read set, home first and chosen. Git bundles and Reject have none: they stay on home, which is where commit dedupe looks.
- **A memory that stores a commit stays on home.** A session bundle can store a commit, chosen on the form (`agent_memory.py:2584-2598`). When one is chosen, the select offers home only, and Approve refuses any other server for it.
- **`supersedes` is checked on the chosen server.** That server marks the old memory only when it holds it (`agent_memory_server/store.py:107-118`), so a link to a memory on another server would be dropped without a word. Before sending, Approve looks the id up there with `GET /v1/memories/{id}`, and refuses when it's missing, naming the server.
- **Identity:**
  - Each server in the select has its own identity block, from that server's `whoami`: its allowed orgs and teams, and the pinned person.
  - A server where your token can only read, such as Studio's in the example, isn't offered.
  - The blocks of the servers not chosen are disabled, and the page's small script switches them.
  - Without JavaScript, only home is offered.
- **Approve:**
  - `approved_request` takes the chosen server and checks it is in the route of the submitted remote id. A server outside it is a 400.
  - `pinned`, the token and `deliver` use that server.
  - This also closes a gap: editing the Remote repo id field today sends the memory to a server other than the one whose identity the page showed.
- **Messages:** the done message names the server, for example "Approved and sent to acme." The outbox keeps its order per server, as it does today.
- **Tests:**
  - An Approve with no server field goes home, so the existing posts in `test_cutover.py` pass unchanged.
  - Send-to another server works, with that server's identity.
  - A server outside the route is refused.
  - A git bundle has no select, and a Reject goes home.
  - A session bundle with a commit chosen goes home only.
  - A `supersedes` the chosen server doesn't hold is refused.
- **Docs:** the review page in the README and [server.md](server.md#the-outbox).
- **Migration:** none.

### PR C4a: `agent-memory mcp`, run by hand

A local, read-only MCP server that an editor will start in C4b. In this PR it's a command you can run and test by hand.

- **The protocol:** stdio, one JSON message per line, written with the standard library.
  - It handles `initialize`, `notifications/initialized`, `ping`, `tools/list`, `tools/call` and `notifications/cancelled`.
  - `initialize` echoes the client's version when it is 2024-11-05, 2025-03-26, 2025-06-18 or 2025-11-25, and answers with 2025-11-25 otherwise.
  - A JSON-RPC batch (an array, which 2025-03-26 allows) is answered message by message, in one array.
  - `server/discover` and any other method get -32601, so a client that speaks both versions falls back to `initialize`.
  - Stdout carries only JSON-RPC, flushed per line. Logs go to stderr. It exits when stdin closes.
  - It skips `move_old_state()`, which `main()` runs before every other command (`agent_memory.py:4077`). A process an editor starts doesn't move the CLI's files.
- **What it reads:** `servers.toml` and `read-tokens.json`, nothing else. It never reads `server`, `servers` or `tokens`, so the process an editor starts holds no write token. With no `servers.toml`, every tool answers an error that names `agent-memory connect --editor`, which writes it (C4b).
- **The tools:**
  - `search`, `get` and `list` take the server's arguments, plus an optional `project`: a folder or a remote id. Every hit carries `server`, the name it came from. `get` also takes an optional `server`; without one it asks home first, then the rest of the read set.
  - A fourth tool, `repos`, lists each server in the read set with its repos, from `/v1/repos`, so an agent can find the frontend's remote id.
- **Which project, in order:**
  1. The `project` argument.
  2. `CLAUDE_PROJECT_DIR`, which Claude Code sets.
  3. The working folder, when it is inside a git repo and isn't your home folder. Codex starts the server in the thread's folder.
  4. Otherwise the `*` route's read set, and the answer says no project was found. With no `*` route either, the tool answers an error that lists the routes and asks for `project`.
  
  A folder's remote id comes from `git_remote_repo_id`, as everywhere else.
- **The instructions** are written when the server starts, and stay under Claude Code's 4,096 characters:
  - When step 2 or 3 found a project, they name it and its read set.
  - Otherwise they list the routes, say to pass `project` with the workspace folder, and say what happens without it. Cursor runs one process for every window, so it always gets this version, and no client detection is needed.
- **The fan-out:**
  - Every server in the read set is asked in parallel, with about 8 seconds each, well inside Codex's 60-second tool timeout.
  - The token for a server is its entry in `read-tokens.json`. With none, the call goes without a token, so a server with auth off just works. A 401 lists that server under `unavailable` with `agent-memory connect --editor` as the fix. Other failures list it with the reason. The others still answer. Only when all of them fail is the result an `isError`.
  - Search: when every server reports the same embedder in `/v1/health`, hits merge by score; otherwise they interleave by rank. Then `supersedes_first` runs once over the merged list, keyed by server and document id, since a supersede links two memories on one server.
  - List: it fetches the first `offset + limit` rows from each server (in pages of 100), merges them newest `occurred_at` first, and slices, so `offset` and `next_offset` mean what they mean today. `offset` is capped, so one call asks no server for more than a few thousand rows.
- **Not the stdio branch that was dropped.** [server-plan.md](server-plan.md#the-stdio-branch) turned down a stdio server that read the laptop's SQLite through the MCP SDK. This one reads servers over `/v1`, with read tokens, using the standard library. Read routes on `/v1` with a read token were always allowed ([One endpoint?](server-plan.md#one-endpoint)).
- **Tests:** a subprocess round trip with a temporary HOME, against two StubServers:
  - `initialize` with each version, and a batch;
  - `tools/list`, search merging, list paging;
  - one server down, a 401, a server with auth off and no token;
  - each way of finding the project, with `CLAUDE_PROJECT_DIR` set or unset explicitly;
  - no project and no `*` route;
  - no `servers.toml`.
- **Docs:** [server.md](server.md#connecting-editors) describes the command and how to try it by hand.
- **Migration:** none.

### PR C4b: Editor entries for `agent-memory mcp`

`connect --editor` writes one stdio entry named `agent-memory` per editor, in place of today's HTTP entries.

- **Before anything is written:**
  - `connect --editor` makes the C2a config move first, so `servers.toml` exists.
  - It gets a read token for every server with auth on:
    - If the CLI's token can write, it mints a read-only child labelled `agent-memory-mcp`, one per server, shared by every editor.
    - If the CLI's token is already read-only, as a token another owner gives you usually is (Studio's in the example), that token is stored as it is, since it can't mint. A token that can't write but can do more than read (read and admin, for `migrate`) is never stored, because admin can write through `/v1/admin/import`.
    - A server with auth off gets no token.
  - If a server's token can't be had while an old HTTP entry for that server would be removed, it changes no editor file, names the server and exits 1. The old entries keep working. This is how it avoids losing an entry the way `agent_memory.py:3702-3712` can. Any other such server is skipped with a line, and `agent-memory mcp` lists it as unavailable, so one stopped stack doesn't block `setup --name` for another (changed after the C4b review; Miguel kept it on 1 December 2026).
- **`read-tokens.json`** (mode 0600) holds `{url: {"token": …, "token_id": …, "minted": …}}`. The id is there so `uninstall` can print `token revoke <id>`. On a rerun, a stored token that `whoami` answers with 401 is minted again; that happens when its parent was revoked or rotated.
- **The entries:** the command is what the hooks run, `hook_bin()`, which refuses a `uvx` or `pipx run` copy; the args are `["mcp"]`.

  | Editor | File | Entry |
  | --- | --- | --- |
  | Claude Code | `~/.claude.json` | `mcpServers.agent-memory = {"type": "stdio", "command": "<agent-memory>", "args": ["mcp"]}` |
  | Cursor | `~/.cursor/mcp.json` | `mcpServers.agent-memory = {"command": "<agent-memory>", "args": ["mcp"]}` |
  | Codex | `~/.codex/config.toml` | `[mcp_servers.agent-memory]` with `command` and `args`, and no `cwd` |

- **The editors record** (`~/.config/agent-memory/editors`) records a stdio entry by its command and args. `editors.ours()` matches it on them, since a stdio entry has no URL.
- **Replacing the HTTP entries:** the old entries (`agent-memory`, `agent-memory-<name>`) are removed, through the stale logic, only once every read token is stored. The revoke command for each old `editor-<tool>` token is printed, as `uninstall` prints them.
- **Other commands:**
  - `--print` prints the entries and mints nothing that would revoke a written token, as today.
  - `uninstall` removes the entry, prints a revoke command for each id in `read-tokens.json`, and deletes that file.
  - `agent-memory install` rewrites the stdio entries it recorded along with the hooks, so the entries keep working when the command moves: after an upgrade through mise, or a switch to another install method.
- **Unchanged:** this repo's `.mcp.json` keeps `agent-memory-dev`, the HTTP entry for the local server. The server's `/mcp` stays for direct HTTP clients.
- **Before it merges, Miguel runs a probe in each editor.**
  - The probe is a tiny stdio server that logs its working folder, the names of its environment variables (with values only for `CLAUDE_PROJECT_DIR` and `PWD`), and its `initialize` traffic.
  - Miguel registers it in each editor himself, because AGENTS.md keeps agents out of `~/.claude`, `~/.cursor` and `~/.codex`.
  - A summary of what it shows goes in this plan. It settles what [What was checked](#editors) couldn't. (It ran only in the Claude Code CLI; the summary is under [Editors](#editors).)
- **Tests:** `test_editors.py` in a temporary HOME:
  - writing the stdio entries and replacing the HTTP ones;
  - nothing written when one mint fails;
  - a read-only token stored as it is;
  - a 401 minted again;
  - `--print`, `uninstall`, and `install` rewriting the entries.
- **Docs:**
  - [server.md](server.md#connecting-editors), [integration.md](integration.md) and the README.
  - The mise row in [deploy.md](deploy.md#upgrades)'s upgrade table.
  - **For Miguel to approve:** the AGENTS.md "Do not" line "Query is on demand only, through the server's read-only MCP tools" becomes "through read-only MCP tools: the server's `/mcp`, or `agent-memory mcp`, which calls the server's read routes". It is only reworded here; it changes when Miguel says yes.
- **Migration:** `connect --editor` once. Until then the HTTP entries keep working.

## Out of this plan

- **A Qdrant shared by several servers.** Today it fails: the collection name comes from the model alone, so two servers would write one collection, and `reindex --prune` deletes the other's. It would need a collection prefix per instance and would loosen "only its server reaches Qdrant". Worth a plan only if many instances make memory a problem.
- **One server holding several stores.** It reverses "a server is one store" ([server-plan.md](server-plan.md#the-stdio-branch)), and keeps clients apart only as well as its routing code.
- **Sending one memory to several servers.** Supersede chains, 409s and commit dedupe would split.
- **A `server` key in `.agent-memory.toml`.**
- **Instances in the clone's `scripts/setup`.**
- **Fixing the one timeout per down server that each Approve costs.** `deliver` empties every queue first. That is already true today; more servers make it more visible.

## Risks to watch

- **Memory.** Each stack loads its own model and runs its own Qdrant. Check with `docker stats` before running more than two or three.
- **Upgrades are per instance.** `setup --name <name>` has to run for each one after a CLI upgrade. `setup --list` says which exist; the version warning names the instance.
- **Editors change how they start stdio servers.** C4a reads `CLAUDE_PROJECT_DIR` and the working folder, and takes `project` from the agent. If an editor starts passing roots in a useful way, it can read them later.
- **The read set is a default, not a wall.** See [What is not a boundary](#what-is-not-a-boundary).
- **Old configs.** C1 and C2a keep reading `server`, `servers` and `tokens` until the first config write. Both old layouts are tested.

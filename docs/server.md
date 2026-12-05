# The agent-memory server

Status: in use since the cutover (PR 5 of [server-plan.md](server-plan.md)). `./scripts/setup` starts it next to Qdrant. Approve, Reject, `land`, the git hooks and `list` go through it, and editors query it through MCP. When it doesn't answer, Approve and Reject wait in the laptop's outbox. `agent-memory connect --editor` registers it in Claude Code, Cursor and Codex (PR 6). The image is published as `ghcr.io/roune/agent-memory-server:<version>` on each `v*` tag (PR 7); [deploy.md](deploy.md) covers running it without a clone and as a team server.

## The shape

```mermaid
flowchart LR
  subgraph laptop["Laptop"]
    review["agent-memory review · land · git-hook"]
    outbox[("outbox/<br/>when offline")]
    localdb[("data/memories.sqlite<br/>old store, read by migrate")]
    review -. "server down" .-> outbox
  end
  subgraph compose["docker compose (compose.yaml)"]
    server["agent-memory-server<br/>127.0.0.1:8765 → :8765"]
    serverdb[("data/server/memories.sqlite")]
    qdrant[("Qdrant<br/>no published port")]
    server --> serverdb
    server -- "memories-fastembed-384-2d705fdd" --> qdrant
  end
  review -- "/v1/..." --> server
  outbox -. "agent-memory sync" .-> server
  cli["agent-memory connect · migrate · list"] -- "/v1/..." --> server
  localdb -. "read-only, by migrate" .-> cli
  editor["Claude Code, Cursor, Codex"] -. "/mcp: search · get · list" .-> server
```

The server and the laptop never open the same SQLite file. Data moves between them only through `/v1/admin/import`, which `agent-memory migrate` uses. See [Connecting the CLI](#connecting-the-cli).

## Try it

```
./scripts/setup
curl -s http://127.0.0.1:8765/v1/health
```

`scripts/setup` creates `data/server` and `data/qdrant`, writes your uid and gid to `.env`, runs `docker compose up -d --build`, and waits for `/v1/health`. When the CLI has no config, it writes `~/.config/agent-memory/servers.toml` (mode 0600): the server `default` at `http://127.0.0.1:8765`, and a `*` route to it. An existing `servers.toml`, or an old `server` file, is left alone.

The server keeps its own `data/server/memories.sqlite`, separate from the laptop's old file. Qdrant has no published port: only the server reaches it, as `http://qdrant:6333`. `docker compose stop server` stops the server.

The local `compose.yaml` turns auth off (`AGENT_MEMORY_AUTH=off`). That is safe only because it publishes the port on `127.0.0.1`, and because of the browser rules below. Anywhere else auth is on, which is the default: see [Auth and tokens](#auth-and-tokens).

## Connecting the CLI

```
agent-memory connect --url http://127.0.0.1:8765               # local, auth off
agent-memory connect --url https://memory.acme.internal --token-stdin < token.txt
agent-memory connect --url https://memory.acme.internal --sign-in  # with sign-in on
agent-memory migrate --dry-run
agent-memory migrate
```

`connect` calls `/v1/whoami` first, and writes nothing if that fails: a server that doesn't answer, a missing token (401), or an unknown one. It then writes `~/.config/agent-memory/servers.toml` and prints who you are connected as. The token is read from stdin, so it never shows up in your shell history or `ps`. When a server answers 401 and has [sign-in](#sign-in), `connect` says to add `--sign-in`.

### Signing in: `login`, `logout` and `setup-token`

With sign-in on, the CLI gets its token by signing in with the organization's account, instead of a token an admin made:

```
agent-memory connect --url https://memory.acme.internal --sign-in [--lifetime 30d] [--no-browser]
agent-memory server add acme --url https://memory.acme.internal --sign-in
agent-memory login [<server>] [--lifetime <n>h|<n>d|never] [--no-browser]
agent-memory logout [<server>]
agent-memory setup-token [<server or URL>] [--lifetime …] [--write]
```

- **`login`** signs in again to a server already added (the default server, or the one named by name or URL). It reads the server's metadata and refuses an issuer or an endpoint on another origin, or one without PKCE S256. It opens the browser at the server's confirmation page; the browser comes back to a listener on `127.0.0.1` at a random port, and the CLI checks the `state` and the `iss` before it trades the code for a token. The listener answers a callback with another `state`, such as one from a page that tries ports, with a 400, and keeps waiting, for five minutes at most. With `--no-browser`, or when no browser can open (over SSH, or on Linux without a display, unless `BROWSER` names one), it prints the address instead, and you paste the code the last page shows. The token never travels in a URL.
- **What it saves:** the token in `tokens`, as `connect --token-stdin` would. It revokes the sign-in token it replaces. A hand-made token it replaces isn't revoked; it says that one still works until it is. When `read-tokens.json` held a read-only child for `agent-memory mcp`, it revokes it and mints a new one from the new token.
- **`--lifetime`** is how long the token lasts: `12h`, `90d` or `never`. The CLI remembers the choice for that server, and the next `login` asks for it again. Without one, the server's default lifetime applies.
- **`connect --sign-in`** and **`server add … --sign-in`** add the server and sign in, in place of `--token-stdin`. Their other arguments are checked before the browser opens. If saving fails after the sign-in, the new token is revoked.
- **`setup-token`** signs in the same way and prints a token on stdout, for CI (`AGENT_MEMORY_TOKEN`). It saves nothing. Everything else goes to stderr, the code prompt and anything the browser prints included, so `TOKEN=$(agent-memory setup-token)` holds the token alone. The token is `read`, or `read` and `write` with `--write` when your role allows; it lasts a year unless you pass `--lifetime`. Its source is `setup`.
- **`logout`** revokes the server's sign-in token and its read-only child, and removes both. A hand-made or panel token is removed here but not revoked, since it may be in use elsewhere; it says so. The lifetime chosen stays remembered.
- **Before the end.** In the week before a sign-in token ends, `review`, `sync` and `server list` say so, with the `login` command that renews it; once it has ended, they say that. They warn only while `tokens` holds the token that sign-in gave: one saved since with `--token-stdin` has an end of its own. The warning never blocks anything. `server list` shows each token's end date. An expired token answers 401 with `"code": "expired"`, and the server's message names `agent-memory login`; the CLI adds the server's name when it isn't `default`.

`connect --url` is the shorthand for one server: it makes it the server named `default`, and adds a `*` route to it when there is none. `connect --url … --repo <remote id>` adds a server named after the URL's host, and a route for that remote id. `--mode` is accepted and ignored: routes replace modes.

### Several servers: `agent-memory server` and `agent-memory route`

One repo writes to one server, its home, and may read others. See [multi-server-plan.md](multi-server-plan.md) for the design.

```
agent-memory server add acme     --url https://memory.acme.internal --token-stdin < acme-token.txt
agent-memory server add studio   --url https://memory.studio.example --token-stdin < studio-token.txt
agent-memory server add personal --url http://127.0.0.1:8765

agent-memory route set 'github.com/acme/*' acme --read studio
agent-memory route set '*'                 personal

agent-memory server list           # who answers, as whom, and the routes that use each server
agent-memory route list
agent-memory route show            # the route this folder's repo takes: its home and the servers it reads
```

- **`server add <name> --url <url> [--token-stdin]`** checks the server with `/v1/whoami`, and writes nothing if that fails. A name is lower-case letters, digits and `-`, at most 32 characters. The same name again replaces its URL. With auth off, a token isn't saved. Without `--token-stdin`, a token already saved for that URL is used.
- **`server list [--json]`** asks each server for `/v1/whoami` and `/v1/health`, two seconds each. It shows who you are connected as, the version, the routes that use the server, and the folder when `agent-memory setup` runs it.
- **`server remove <name>`** refuses while a route uses the server, and while outbox items wait for its URL. Its token stays in `tokens`.
- **`route set <pattern> <home> [--read <names>]`**: a pattern is a remote id, a pattern with `*` (which matches `/` too), or `*`. The same pattern again, in any case, replaces the route. The servers must exist.
- **Which route a repo takes:** an exact remote id first, then the pattern with the longest text before its first `*`, then `*`. Case doesn't matter. Without a `*` route, a repo that no route matches can't be approved: its bundle stays in the inbox, and the review page says which command fixes it.
- **`route remove <pattern>`**, **`route list [--json]`**, and **`route show [<folder or remote id>]`**.
- **Writes go to the home server:** Approve, Reject, `land`, the git hooks and session-end auto-approve, except a session or `note` bundle the review page's **Send to** sends to another server of its route. The read set is for that choice and for `agent-memory mcp`.

| File in `~/.config/agent-memory/` | Contents |
| --- | --- |
| `servers.toml` | `[servers.<name>] url` and `[[routes]] repo, home, read`. Mode 0600. The CLI writes it; change it with `server` and `route`. |
| `tokens` | `<server url> = <token>`. Mode 0600. The outbox finds a token here by its item's URL. |
| `sign-in.json` | For each server signed in to: the lifetime chosen, and the token's id, person and end, so the warning before the end needs no server. Mode 0600. `logout` keeps only the lifetime. |
| `server`, `servers` | The old config: a default server, with `url`, `mode` and `token`, and per-repo `<remote id> = <server url>` lines. Read only while `servers.toml` is missing, as a `default` server with a `*` route, plus a server named after each host and an exact route. The first `server`, `route` or `connect` that writes moves them into `servers.toml`, and the default server's token into `tokens`: in shared mode the `server` file's own (a `tokens` line for that URL, which shared mode never read, is replaced or removed), in per-repo mode a `tokens` line for that URL wins. A command that fails writes nothing. With auth off, `connect` and `server add` remove a token saved for that URL. Nothing else is deleted; from then on they are no longer read, and `review`, `land`, `list` and `sync` say so once. |
| `database`, `databases` | Legacy. `connect` and `migrate` read the mode from `database`. |

**`migrate`** copies the laptop's `memories.sqlite` into the server. It needs a token with both the admin and read scopes (auth off implies every scope), and it checks that with `/v1/whoami` before sending anything.

- It opens the laptop file read-only and never changes it.
- Rows go to `/v1/admin/import` in batches of 50, each keeping its `id`, `person` and `updated_at`, and the rejected commits go with them.
- It then reads every id back and compares it with what it sent. It checks every rejection with `/v1/commits/status`, prints the server's own count, and exits 1 if anything is missing or different.
- A rerun is safe. The server keeps a row only when its `updated_at` is newer, so a second run writes nothing. A row the server holds at a later `updated_at`, such as one superseded there since the last run, is listed as "newer on the server" and kept. It doesn't count as a difference.
- `--dry-run` prints the counts for each server (memories, rejected commits, repos, people) and sends nothing.
- It reads both local layouts: `data/memories.sqlite` (shared mode) and every file under `~/.local/share/agent-memory/databases/` (per-repo mode). The legacy `database` file's mode names the one in use, and a file in the other layout, left from a mode change, is read too and named in the output, so nothing on the laptop is left behind. An id found in two files is refused. The routes decide only where each row goes: each to its repo's home server. When no route matches a repo and there is no `*` route, `migrate` lists those repos and exits 1 before sending anything; `--dry-run` lists them too.
- The client never follows a redirect. urllib would send the token to whatever host the redirect names, so a 3xx is reported as an error.

Since the cutover, Approve sends to the server. Run `migrate` once more after upgrading, so anything approved into the laptop file before the upgrade is copied too. Then `scripts/embed --prune` drops the legacy `memories` collection.

The CLI no longer reads the legacy `database` and `databases` files, apart from `migrate` and `connect`, which take the mode from `database`. `review`, `land`, `list` and `sync` print one note when they find them.

**Times** are stored in UTC. Approve and the import convert an `occurred_at` with another offset, such as `+01:00` or `Z`. A bare date means midnight UTC, and a time without a zone is refused. The store compares and sorts these times as text, so every stored time has to be in the same form.

## The outbox

Approve and Reject send right away. When the server doesn't answer, or answers with a 5xx, the request goes to the outbox and the bundle is deleted. A git hook with `auto_approve` writes to the outbox first, always, and a detached `agent-memory sync` sends it.

- Each item is one JSON file in `outbox/`, next to `inbox/` in the CLI's state folder ([deploy.md](deploy.md#where-the-cli-keeps-its-state)), named `<utc stamp>-<uuid>.json`, mode 0600.
- An item is `{server_url, op, body, created_at, attempts, last_error}`. `op` is `memory` or `rejection`. `body` is the request exactly as it would have been sent: approved text and tags, never a transcript path.
- The token isn't stored in the item. `sync` takes the one the config files hold for `server_url` when it sends.
- A session-end or git-hook auto-approve adds `unless_settled: {repo, shas}`. The editor hook gets about a second, so it makes no call. The git hook makes one status call, which may time out. Either way `sync` asks `/v1/commits/status` first, and drops the item when the server already kept or rejected that commit, so a commit someone else explained gets no second memory. A pull request the git hook filed as one memory carries `"all": true` and is dropped only when every one of its commits is settled: a duplicate costs one Reject, while a missed memory is lost.
- A 403 with `"code": "identity"` (a person, org or team the token may not write as) is about that one item, so it goes to `outbox/failed/`. Any other 403 is about the token and keeps the queue.
- An item keeps the `server_url` it was queued for. After `connect` to another URL, items for the old one wait until that server answers; send them there, or delete them from `outbox/`.

```mermaid
flowchart TD
  item["next item, oldest first"] --> send["POST to its server_url"]
  send -- "2xx" --> gone["deleted"]
  send -- "no answer, 5xx" --> stop["stop for that server:<br/>keep it and the rest,<br/>record attempts, last_error"]
  send -- "401, 403, 3xx" --> keep["stop for that server:<br/>keep its whole queue"]
  send -- "403, code identity" --> failed
  send -- "409" --> failed409["outbox/failed/,<br/>with the stored text"]
  failed409 -- "sync --resolve" --> choice["supersede: new memory,<br/>supersedes the stored one<br/>drop: keep the stored one"]
  send -- "other 4xx" --> failed["outbox/failed/,<br/>with the error"]
```

- `agent-memory sync` sends the queue in order. It runs at the start of `review`, `land` and `list`, and detached after the hooks. A lock file (`outbox/.lock`) makes sure one runs at a time: a second one waits, then finds the queue already sent.
- A server that is down costs one timeout, not one per item. Items for another server keep going.
- A revoked or rotated token is fixed with `agent-memory connect`. Nothing approved is set aside meanwhile.
- `agent-memory sync` also lists each item in `outbox/failed/`: its error and its queued text, and for a 409 the stored text next to it.
- `agent-memory sync --retry-failed` moves `outbox/failed/` back into the queue, in its old place, and sends it. That fixes a 400 or an identity 403 after a fix, but not a 409: a kept memory is never edited, so a resend gets 409 again.
- `agent-memory sync --resolve <item> supersede|drop` settles one failed item; `<item>` is its file name, with or without `.json`.
  - **supersede** (a 409 only) sends the queued text as a new memory under `<session id>-2`, or the next number that is free, with `supersedes` set to the stored memory. If that memory was replaced since, it follows `superseded_by` and supersedes the newest one, so the chain stays in one line. If a newer memory in that chain, or the id it would take, already has the queued text, an earlier resolve got through, and nothing more is sent. Items still queued for that server go first, so the order is kept; while some wait, supersede refuses. If the queued memory already names another one in `supersedes`, supersede refuses unless you add `--replace-link`, because a memory has one `supersedes`. The item is deleted only once the server has kept the new memory. When the server doesn't answer, the item stays.
  - **drop** deletes the item and prints what it held: the text, the rejected commits, or the raw file. For a 409 the server keeps the stored memory as it is. It works for any failed item, an unreadable one included.
- Nothing leaves `outbox/failed/` on its own, so a text approved offline isn't lost until you pick one.
- `sync` exits 1 while anything waits or failed.
- While something waits for a server, Approve queues behind it, so the order is kept.

The review page's bar has a chip for the home server, connected (as whom, in its tooltip), offline, or refused (it answered whoami with a 4xx, so Approve gets the same answer and nothing is queued), and one for the outbox: how many items wait, and the oldest one's age. No server, or a server that didn't answer, is also a line above the bundles, and each footer says where its note would go. Each failed item is listed there too, with its error, the stored text for a 409, and the `sync` commands that settle it. With auth on it fills org and team from `/v1/whoami`, offers only the values the token allows, and shows `person` read-only. Each bundle shows the identity of its repo's home server under Filed under, and the bar has a chip for each other server the page's bundles go to: connected as whom, or offline. **Send to:** when a repo's route reads other servers, a session or `note` bundle can go to one of them instead. The bundle's footer offers home first, then each server that answers and lets this CLI's token write, each with its own identity block. Without JavaScript the choice stays off and the note goes home. Approve refuses a server outside the route, and refuses another server for a memory that stores a commit, since commit dedupe asks home only. A `supersedes` is looked up on the chosen server first, because a server marks only a memory it holds. The done message names the server. A Reject for a repo that no route matches, with no `*` route, is refused with the `route set` command that fixes it. `connect` doesn't save a token for a server with auth off. The page answers only `Host: 127.0.0.1:<port>`, and takes a POST only when its `Origin` (or else `Referer`) is the page itself, so another web page can't approve or reject.

`land` and the hooks skip a commit that the server reports kept or rejected (`/v1/commits/status`, one call per batch), or that an outbox item already covers. If the server can't be reached they offer it anyway: a duplicate costs one Reject, while a missed memory is lost. The git hook's call has a 1-second timeout and it makes no other network call (no `gh` either), so it returns within about two seconds.

Approve asks again for a git bundle stored as a change: it reads the outbox, then `/v1/commits/status`, for the commits the memory would store. A `land` bundle can wait in review while the git hook auto-approves the same commit, or another laptop keeps it. When the server reports every commit of the bundle kept or rejected, Approve stores nothing, drops the bundle, and the page says which commits. When it reports only some, they are taken off the bundle, the edited text is kept, and the page asks for one more Approve. A commit that only an outbox item covers, queued or in `failed/`, is refused with the bundle kept, because that item may never reach the server. The check uses the page's 2-second timeout. If the server can't be reached, Approve queues the memory as usual. Session bundles are not rechecked.

## Routes

| Route | Scope | Purpose |
| --- | --- | --- |
| `GET /v1/health` | none | Liveness, the server's `version` (the installed package's, for example `0.2.0`). A server with no `version` field is older than 0.2.0, Qdrant readiness, auth on or off, whether sign-in is on (`signin`) and the `public_url`, the embedder and its collection, and the counts of memories and pending rows. |
| `GET /v1/whoami` | any token that works on `/v1` | The token's id, label, person, org, team, the orgs and teams it may write as, its scopes, when it expires (`expires_at`, its parent's when that comes first, or null), its `resource` and its `source`. With auth off, it says identity comes from the request body. |
| `GET /v1/memories?team&org&repo&person&kind&domain&tool&session_id&since&until&limit&offset` | read | Metadata query. `since` and `until` are ISO-8601 times with a zone, or a date; they are compared in UTC, and anything else is a 400. |
| `GET /v1/memories/{id}` | read | One memory with its commits. 404 when missing. |
| `GET /v1/repos` | read | `{repos: [{repo, memories, last_occurred_at}]}`, one entry for each repo that has a memory, by repo. It isn't on `/v1/health`, which needs no token, so repo names don't show to anyone who can reach the server. |
| `POST /v1/search` `{query, repo?, domain?, kind?, org?, team?, person?, limit?}` | read | The MCP `search` tool over `/v1`, for a client that isn't an MCP session, such as `agent-memory mcp`. Hybrid search fusing Qdrant dense chunks and SQLite FTS5 BM25 with Reciprocal Rank Fusion: `{query, filter, results, not_yet_searchable, search_mode, notice?}`, best match first, with the newer side of a supersede first. Any other key is a 400. A blank or too long query, a bad `limit` or an unknown filter is a 400. When Qdrant is down, the collection is missing, or the embedder mismatches, `AGENT_MEMORY_FTS_FALLBACK=on` (the default) falls back to FTS5 keyword results with `search_mode: "fts_fallback"` and a `notice`; `AGENT_MEMORY_FTS_FALLBACK=off` returns 503 instead. |
| `POST /v1/memories` | write | Approve. The body has the fields of the document `approve()` builds, and nothing else: an unknown key, `transcript_path` included, gets a 400. With auth on, `person` comes from the token (see below). Returns `{id, updated_at, embedded}`: 201 when new, 200 for an identical resend, 409 with the stored text for different content under an existing id. |
| `POST /v1/rejections` `{repo, shas}` | write | Remembers rejected commits. |
| `POST /v1/commits/status` `{repo, shas}` | read | `{commits: {sha: {kept, rejected}}}`. Abbreviated hashes match both ways. |
| `POST /v1/tokens` `{label}` | read and write | Mints a read-only child of the caller's token, for an editor. Returns the secret once. The same label again replaces the earlier child. A label is at most 64 characters, one line. 400 with auth off. |
| `POST /mcp` | read | MCP over streamable HTTP, with the read-only tools `search`, `get` and `list`. See [MCP](#mcp). |
| `POST /v1/admin/import` `{memories, rejections}` | admin | Bulk upsert of full rows, each with its own `id`, `person` and `updated_at`. A newer `updated_at` wins. Up to 500 of each per request. Returns `{written, skipped, rejections, newer}`, where `newer` lists the skipped ids the server holds at a later `updated_at`. The rows are embedded after the reply is sent; `/v1/health` counts those still `pending`. |

With auth off, every caller has every scope.

## MCP

`/mcp` is the MCP SDK's streamable HTTP transport. It has three tools, and none of them writes. There is no write tool: a memory is kept only through `POST /v1/memories`, which the review flow calls.

| Tool | Arguments | Returns |
| --- | --- | --- |
| `search` | `query`, and optional `repo`, `domain`, `kind`, `org`, `team`, `person`, `limit` (10, at most 50) | `results`, best match first (hybrid Qdrant dense chunks + SQLite FTS5 BM25 fused via RRF): each memory in `get`'s shape plus `score`, along with `search_mode` (`"hybrid"` or `"fts_fallback"`) and optional `notice` on fallback. A superseded hit never comes before the memory that supersedes it when both are hits (see below). `not_yet_searchable` counts the rows still waiting to be embedded. |
| `get` | `document_id` | One memory with its commits, as `GET /v1/memories/{id}` returns it. |
| `list` | optional `repo`, `domain`, `kind`, `org`, `team`, `person`, `since`, `until`, `limit` (20, at most 100), `offset` (0) | `memories`, newest `occurred_at` first. No ranking. `since` and `until` are ISO-8601 times with a zone, or a date (midnight UTC); anything else is a tool error. `filter` echoes every filter that applied, `since` and `until` as the UTC bounds compared. `limit` is the page size used, after clamping. `offset` skips that many rows, like the CLI's `list --offset`; `next_offset` is the offset of the next page, or `null` on the last one. Rows with the same `occurred_at` come in descending `document_id` order, so pages neither overlap nor skip; a memory approved while you page shifts later rows down by one, so the next page can repeat a row. A negative `offset` is a tool error. |

```mermaid
flowchart LR
  ask["search(query, repo?)"] --> embed["embed the query<br/>(the server's embedder)"]
  embed --> qdrant[("active collection<br/>filtered on the payload indexes")]
  ask --> fts[("SQLite FTS5<br/>lexical BM25")]
  qdrant -- "deduped document_ids" --> rrf["RRF fusion (k=60)"]
  fts -- "document_ids" --> rrf
  rrf --> sqlite[("memories.sqlite")]
  sqlite -- "the rows, as get returns them" --> hits["results"]
```

- **Superseded memories are returned.** A memory with `superseded_by` has a newer one, and that one has `supersedes`. Nothing is hidden, because a supersede may come from another org: the reader sees both notes and decides. Ranking by the caller's org is a later option.
- **The newer side of a supersede is read first.** When `search` finds a memory and the one that supersedes it, and the old one scored higher, the old one moves down to just after the newer one, so an agent reading from the top meets the current note first. Only that hit moves, and only down; its score, its links and every other hit stay as they were, so `score` isn't always descending. When the newer one already scored higher, nothing moves. A chain v1 → v2 → v3, scored in that order, comes out v3, v2, v1 at v3's place. When the newer memory isn't a hit (another filter, or past `limit`), the old one keeps its place, and its `superseded_by` says to get the newer one. The order ignores org: a supersede from another org moves the old note down the same way.
- **The rows come from SQLite.** Qdrant only finds the ids. So `text` and `superseded_by` are current even when a point is still waiting for the retry loop.
- **Fallback and tool errors.** With `AGENT_MEMORY_FTS_FALLBACK=on` (default), Qdrant down, a missing collection, or an embedder mismatch falls back to SQLite FTS5 keyword results with `search_mode: "fts_fallback"` and a `notice`. With `AGENT_MEMORY_FTS_FALLBACK=off`, those conditions make `search` answer with `isError` and a message. Either way, the server keeps running, and `get` and `list` still work.
- **Auth.** With auth on, every request to `/mcp` needs a token with the `read` scope, checked before the SDK sees it. With [sign-in](#signing-in-from-an-mcp-client) on, an MCP client can get one itself: a 401 on `/mcp` says where to sign in. A session belongs to the token that opened it: another token gets a 404 for it, as if it didn't exist, and can't end it. A session doesn't outlive its token either: a revoked token gets a 401 on its next request.
- **Sessions** are the SDK's, kept in memory. After a restart a client's old session gets a 404, and the client starts a new one.

This repo's `.mcp.json` registers the local server for Claude Code as `agent-memory-dev`:

```json
{"mcpServers": {"agent-memory-dev": {"type": "http", "url": "http://127.0.0.1:8765/mcp"}}}
```

The local compose file has auth off, so it needs no token. The name keeps this project's entry from hiding a team server you register as `agent-memory`. For a server with auth on, add `"headers": {"Authorization": "Bearer am_…"}` with a read token. For your user config, `agent-memory connect --editor` writes one `agent-memory mcp` entry instead, which keeps its read tokens out of the editor's file: see [Connecting editors](#connecting-editors).

## Connecting editors

```
agent-memory connect --editor claude-code,cursor,codex           # shows what changes, writes after a yes
agent-memory connect --editor claude-code,cursor,codex --yes     # writes without asking
agent-memory connect --editor cursor --print                     # saves the read tokens, prints the lines, writes no editor file
```

Each editor gets one entry, `agent-memory`, that runs [`agent-memory mcp`](#agent-memory-mcp-one-local-entry-for-every-server-a-repo-reads) over stdio. That local server asks every server a repo reads, so one entry covers all of them. The entry holds no token.

| Editor | File | Entry |
| --- | --- | --- |
| Claude Code | `~/.claude.json` | `mcpServers.agent-memory = {"type": "stdio", "command": "<agent-memory>", "args": ["mcp"]}`, what `claude mcp add --transport stdio --scope user agent-memory -- <agent-memory> mcp` writes |
| Cursor | `~/.cursor/mcp.json` | `mcpServers.agent-memory = {"command": "<agent-memory>", "args": ["mcp"]}` |
| Codex | `~/.codex/config.toml` | `[mcp_servers.agent-memory]` with `command = "<agent-memory>"` and `args = ["mcp"]`, and no `cwd`, so Codex starts it in the thread's folder |
| Pi | none | Pi keeps capture through its extension, and gets no MCP entry. |

`<agent-memory>` is the command the hooks run: `~/.local/bin/agent-memory` for a uv tool install, `$(brew --prefix)/bin/agent-memory` for Homebrew. A copy that won't last, such as `uvx`, is refused.

- **Read tokens:**
  - Every server of the CLI (`agent-memory server list`) gets one, in `~/.config/agent-memory/read-tokens.json` (mode 0600). They're shared by every editor, and only `agent-memory mcp` reads them.
  - A server with auth off needs none.
  - Otherwise a read-only child of your laptop's token is minted, labelled `agent-memory-mcp`.
  - When your token for a server can only read, as one another owner gave you usually does, that token is stored as it is. After `connect` swaps that token for a new one, the next `connect --editor` stores the new one.
  - A token that can't write but can do more than read, such as one with read and admin for `migrate`, isn't stored: admin can write through `/v1/admin/import`. That server is skipped.
  - A token saved earlier is kept while `whoami` still answers it, and minted again after a 401, for example once its parent was revoked or rotated.
  - Your laptop's write token never reaches the process an editor starts.
- **Before anything is written:**
  - `connect --editor` asks each server with `whoami`. A server that doesn't answer, or whose token it can't use, is skipped with a line saying why, and `agent-memory mcp` shows it as unavailable until it answers; run `connect --editor` again then if it needs a read token.
  - The exception is a server with an old HTTP entry (below): that entry is removed only once `agent-memory mcp` has a token for its server. Until then no editor file is written, and it says which server; fix it, or remove it with `agent-memory server remove`.
  - With only the old `server` and `servers` files, it first writes them out as `servers.toml`, which `agent-memory mcp` reads.
- **Consent:**
  - It prints what each file gets, and each server's read token, and asks first, like `install`. No token is minted before the yes.
  - If a mint fails after the yes, that server is skipped the same way, and no editor file is written while it has an old HTTP entry. The tokens that worked are saved, and a rerun keeps them.
  - `--print` makes the same config move, saves the read tokens, prints the command for Claude Code and the lines for Cursor and Codex, and writes no editor file. No token is printed.
- **The old entries.**
  - An earlier `connect --editor` wrote one HTTP entry per server, each with a read token in it (`agent-memory`, `agent-memory-<name>`). They're replaced by the one stdio entry.
  - Each of their tokens stays valid until revoked, so it prints one `agent-memory-server token revoke <id>` for each, with its server.
- **Other entries stay.**
  - Every other MCP server and setting in those files is kept, and so are comments around the `agent-memory` tables in `config.toml`.
  - A file that isn't valid JSON or TOML, or a Codex entry for `agent-memory` that isn't its own `[mcp_servers.agent-memory]` table, is refused before anything is minted.
  - A symlinked file stays a symlink.
- **When the command moves**, as an upgrade through mise or a switch of install method can do, `agent-memory install` points the entry at the new command along with the hooks.
- **Uninstall:**
  - What it added is recorded in `~/.config/agent-memory/editors`. `agent-memory uninstall` removes those entries, and only while they're still as they were written; an entry you added or changed by hand stays.
  - It also removes `read-tokens.json`, and prints `agent-memory-server token revoke <id>` for each token it minted. A token another owner gave you isn't named.
- Restart the editor after a change. This repo's `.mcp.json` keeps its `agent-memory-dev` HTTP entry for the local server, so it never hides the user entry named `agent-memory`. The server's `/mcp` stays for any direct HTTP client; [Editors, checked by hand](#editors-checked-by-hand) says how each signs in.

### `agent-memory mcp`: one local entry for every server a repo reads

`agent-memory mcp` is a read-only MCP server that an editor starts and talks to over stdio. Instead of one HTTP entry per server, an editor gets one entry, and each call asks the servers the project's route reads: home first, then the others (`agent-memory route set … --read`). `connect --editor` writes that entry, as above.

- **Tools:** `search`, `get`, `list`, as on the server's `/mcp`, plus `repos`, which lists each server and the repos it holds, so an agent can find another repo's remote id. Every hit carries `server`, the name of the server it came from, and `get` takes that `server`. Each tool also takes an optional `project`.
- **Which project:**
  1. the `project` argument: a folder, whose repo root's remote id is used (its `.agent-memory.toml` `repo =` included), or a remote id such as `github.com/owner/name`. A path that isn't a folder here is an error, not a remote id;
  2. `CLAUDE_PROJECT_DIR`, which Claude Code sets;
  3. the working folder, when it's a git repo and not your home folder (Codex starts the server in the thread's folder).
  
  Without one, it asks the `*` route's servers, or answers an error that lists the routes. Cursor shares one process between windows, so the instructions tell the agent to pass its workspace folder.
- **Fan-out:**
  - Every server is asked at once. A request gets at most 8 seconds, and a whole tool call 20, so a call stays well inside Codex's 60-second tool timeout. `get` asks every server at once too, and the first in the read set's order that holds the memory answers, so home wins; when a server couldn't be asked, the answer says so rather than that the memory doesn't exist.
  - A server that fails, a 400 included, is listed under `unavailable`, with the fix for a 401, while the others answer. Only when all of them fail is the result an error.
  - A server older than 0.3.0 answers `search` and `repos` with a 404, since it has no `/v1/search` or `/v1/repos`. It is listed with the advice to upgrade it; `list` and `get` still work on it.
  - Search merges by score when every server reports the same embedder in `/v1/health`, and otherwise takes each server's best in turn. Then the newer side of a supersede goes first, within each server.
  - `list` merges newest first, and asks each server for at most `offset + limit` rows, up to 2000.
- **What it reads:** only `servers.toml` and `read-tokens.json` (`{url: {"token", "token_id", "minted"}}`, mode 0600), never `tokens` or the old `server` file. So the process an editor starts holds no write token. A server with auth off needs no read token.
- **It never writes,** and it doesn't run the state move every other command runs first.
- **The protocol:**
  - one JSON-RPC message per line;
  - the `initialize` handshake of the 2024-11-05 to 2025-11-25 revisions, with `structuredContent` from 2025-06-18;
  - `-32601` for anything else, `server/discover` included, so a client that speaks a later revision falls back.
  
  Stdout carries only JSON-RPC, logs go to stderr, and it exits when stdin closes.

To try it by hand:

```
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"repos","arguments":{"project":"."}}}' | agent-memory mcp
```

## Auth and tokens

With auth on, every route but `/v1/health` needs `Authorization: Bearer am_…`. A token is minted by a server command, shown once, and stored only as its sha256. It may have an end (`--expires`) and a resource, a path it is bound to.

```mermaid
flowchart TD
  req["Request, past the browser rules"] --> health{"/v1/health?"}
  health -- yes --> answer["the route"]
  health -- no --> bearer{"Authorization:<br/>Bearer am_…?"}
  bearer -- no --> r401a["401"]
  bearer -- yes --> known{"a known token?<br/>(not revoked, nor its parent)"}
  known -- no --> r401b["401<br/>code: invalid"]
  known -- yes --> live{"not expired,<br/>nor its parent?"}
  live -- no --> r401c["401<br/>code: expired"]
  live -- yes --> bound{"the path is under<br/>its resource, if any?"}
  bound -- no --> r401d["401<br/>code: resource"]
  bound -- yes --> member{"from sign-in, and its person<br/>not an active member?"}
  member -- yes --> r401e["401<br/>code: removed"]
  member -- no --> scope{"has the route's scope?<br/>read · write · admin<br/>(from sign-in: what the role allows now)"}
  scope -- no --> r403a["403"]
  scope -- yes --> write{"POST /v1/memories?"}
  write -- no --> answer
  write -- yes --> person{"person absent or<br/>the token's own?"}
  person -- no --> r403b["403<br/>code: identity"]
  person -- yes --> lists{"org and team the token's,<br/>or on its allowed lists?"}
  lists -- no --> r403c["403<br/>code: identity"]
  lists -- yes --> stored["stored as the token's person<br/>written_by = token id"]
```

- **Scopes don't imply each other.** A laptop's token is `read,write`. An editor gets a read-only child from `POST /v1/tokens`, which needs both `read` and `write`, so a write-only token can't mint read access.
- **Admin is for `migrate` only.** `agent-memory migrate` (PR 4) needs `admin`. Mint a separate token for it, and revoke it when the move is done: import keeps each row's own `person`, so an admin token can write as anyone.
- **Identity:** `person` always comes from the token. `org` and `team` default to the token's own, and a write may name another only if the token lists it (`--allow-org`, `--allow-team`).
- **Children:** a child token belongs to the same person, with `read` only, and the parent's resource. Revoking a token revokes every token minted from it, and a child stops working when its parent expires.
- **Expiry:** a token made with `--expires 90d` (or `12h`) stops working at that time; without it, it never expires. An expired token gets 401 with `"code": "expired"`, and an unknown or revoked one `"code": "invalid"`, both with `WWW-Authenticate: Bearer error="invalid_token"`, so a client can tell them apart and from a request that sent no token. An expired token no longer holds its person's name for `token create`. The CLI's outbox keeps its queue on any 401, as before.
- **Resource:** a token bound to a path, such as `/mcp`, works on that path and below it, on a path-segment boundary (`/mcp/x`, not `/mcpx`), and gets 401 with `"code": "resource"` anywhere else. Hand-made tokens have none and work everywhere. Sign-in sets it ([sso-plan.md](sso-plan.md)).
- **Source and last use:** each token records where it came from (`manual` for `token create`, `child` for `POST /v1/tokens`, `signin`, `setup` and `oauth` from [sign-in](#sign-in), and `panel` for one an admin made on the [admin panel](#admin-panel)) and when it was last used, written at most once an hour so a read rarely becomes a write.
- **Import keeps people:** `/v1/admin/import` keeps each row's own `person`, because it moves memories that are already kept. That is why it needs `admin`.
- **Supersede crosses orgs.** A write may supersede a memory in any org, not only the token's own. The stamp links the old row to the new one (`superseded_by`); the old text never changes, and every read token still sees both. This is intended: each person answers for what they write. Controls on it can come later.

Mint and manage tokens next to the running server:

```
docker compose exec server agent-memory-server token create --person miguel --org acme --team platform \
  --scopes read,write [--allow-team infra] [--label laptop] [--same-person]
docker compose exec server agent-memory-server token create --person miguel --org acme --team platform \
  --scopes admin --label migrate --same-person       # for agent-memory migrate; revoke it afterwards
docker compose exec server agent-memory-server token create --person ci --org acme --team platform \
  --scopes read --label ci --expires 90d             # ends in 90 days; 12h and never work too
docker compose exec server agent-memory-server token list
docker compose exec server agent-memory-server token revoke t_1a2b3c4d5e6f
docker compose exec server agent-memory-server token revoke --person miguel   # every active token of miguel
```

`token create` prints the secret once, with its end or "no expiry". It refuses a `--person` who already has an active token, or whose name is a member's, unless you pass `--same-person`, so two people can't share a name by accident. `token list` never shows secrets or hashes; each line shows the token's source, its resource, its end (its parent's when that comes first), its last use, and whether it is active, expired or revoked. `token revoke --person` revokes every active token of that person, their children, and their MCP clients' refresh tokens. With auth on and no tokens yet, `serve` logs the command to create the first one.

## Sign-in

The server can let people sign in with the organization's own OpenID Connect provider, such as Google or Okta, instead of an admin minting each token by hand. Hand-made tokens keep working beside it. [sso-plan.md](sso-plan.md) is the plan. It covers the settings, the members and their roles, the checks every sign-in passes, the CLI's sign-in (`agent-memory login`, `logout` and `setup-token`), the admin panel, the account page, MCP clients that sign in by themselves, with refresh tokens, and Okta zero-touch.

Nothing in the image or the code belongs to anyone else's provider. Each organization registers its own app with its provider (a web application in Google, an OIDC web app in Okta) and gives the server its settings:

| Variable | |
| --- | --- |
| `AGENT_MEMORY_OIDC_ISSUER` | `https://accounts.google.com`, or `https://acme.okta.com`, exactly as the provider's discovery document names it. Setting it turns sign-in on. |
| `AGENT_MEMORY_PUBLIC_URL` | The server's https origin with no path, such as `https://memory.acme.internal`. Its host and origin join the allowed hosts and origins. http only on a loopback address, for tests. |
| `AGENT_MEMORY_OIDC_CLIENT_ID` | The app's client ID. |
| `AGENT_MEMORY_OIDC_CLIENT_SECRET_FILE` | A file holding the app's secret, such as a compose secret, read when it is needed. The secret itself never goes in the environment. |

With the issuer set, `serve` refuses to start, and names each problem, when another of them is missing, a URL isn't https, the secret file is empty or unreadable, or `AGENT_MEMORY_AUTH=off`.

### Owners, members and roles

Add the first owner on the host, before anyone signs in:

```
docker compose exec server agent-memory-server owner add --email miguel@acme.com --person miguel --org acme --team platform
```

The first owner sets the server's org, which every member writes as, and its default team. Their first sign-in completes it. Each member has a person name, an email, a role, a team, and the other teams they may write as.

| Role | Memories | [Admin panel](#admin-panel) |
| --- | --- | --- |
| Reader | read | none |
| Member | read, write | none |
| Admin | read, write | members other than owners and admins, and the audit log; their tokens and MCP clients are coming |
| Owner | read, write | everything |
| First owner | as Owner | as Owner; only the host can demote them (`owner remove`) |

- **No role gives `admin`.** A token from sign-in never carries it, whatever scopes it was minted with.
- **Roles reach tokens already issued.** A token from sign-in (and its children) takes its member's role and team at every request. A Member made a Reader can't write with the token they hold, and a removed member's tokens get 401 with `"code": "removed"`.
- **More than one sign-in token is fine.** Sign-in tokens skip `token create`'s one-token-per-person check, since a member signs in from several machines. A hand-made token for a member's name still needs `--same-person`, whether or not they hold a token.

### Sign-in settings

They live in `memories.sqlite` and apply at the next sign-in. Owners change them on the admin panel's Sign-in page. The defaults let nobody in but the owners:

| Setting | Default |
| --- | --- |
| Provisioning | Invite only: the verified email must be a member's. Automatic: anyone who passes the checks joins. |
| Domains | none. Required for Automatic. |
| Default role and team | Member, and the first owner's team |
| Groups claim and group mappings | off |
| Person name | the email's local part; or the whole email, or a named claim |
| Default lifetime | 30 days |
| MCP clients | any client with a metadata document; or only clients an admin allowed (see [Clients](#clients)) |
| Dynamic registration | off; on lets a client register itself at `/oauth/register` |

### What every sign-in checks

- **Discovery:** the provider's discovery document names `AGENT_MEMORY_OIDC_ISSUER` exactly, and its endpoints are https.
- **What the server asks for:** the scopes `openid email profile`, and `groups` too when a groups claim is set and the provider's discovery document lists that scope. Okta needs it to send groups; Google lists no such scope, and would refuse it. Keycloak lists every scope in its realm, and refuses one not given to this app: when the provider answers `invalid_scope` to a sign-in that asked for `groups`, the refusal says so, and names `signin set groups_claim ''`, below.
- **The ID token:** signed with RS256 or ES256 (never `none` or HS256) by a key in the provider's JWKS, which is cached and fetched again for an unknown `kid` at most once a minute; `iss` exactly; the client ID in `aud`; `azp` equal to it whenever present, and required when `aud` names several clients; `exp`, and `iat` not in the future, within two minutes; and the `nonce`.
- **`email_verified` is true.** Emails are compared without regard to case.
- **The domain:** for Google, the `hd` claim must be one of the domains, since an email suffix alone doesn't prove a Workspace account. For other providers, the email's domain. Only when domains are set. The first owner is exempt, so a change of domains can't lock every owner out.
- **Membership:** under Invite only, the email must be a member's. Under Automatic, a newcomer joins with the default role and team. A removed member is refused under both, until they are invited again.
- **Groups:** with a groups claim and mappings set, each sign-in sets the person's role and team from their groups. The highest role wins; the first mapping that names a team, in the order the mappings are listed, gives the team, and the others are teams they may also write as. A mapping may leave out the role or the team: when none of a person's groups names one, they keep the one they have, and a newcomer gets the default. A person in no mapped group is refused, except the first owner.
- **The person name:** one path segment, at most 64 of `A-Z a-z 0-9 . _ @ + -`. A name another member has, or one with hand-made tokens, is refused until an admin invites this email under a name.
- **The binding:** the provider's `(iss, sub)` is bound to the member at their first sign-in, so a later sign-in with the same `sub` is the same person even after an email change.

Every sign-in, every refusal with its reason, every token created or revoked, and every setting changed goes to the `audit` table.

### Signing in from the CLI

With sign-in on, the server is an OAuth 2.1 authorization server for itself. It sends a person to the provider to sign in, applies the checks above, and issues its own `am_` token. Its built-in public client is `agent-memory-cli`, which `agent-memory login`, `setup-token`, and `connect` or `server add` with `--sign-in` use ([Signing in](#signing-in-login-logout-and-setup-token)).

| Route | |
| --- | --- |
| `GET /.well-known/oauth-authorization-server` | The authorization server metadata (RFC 8414). The issuer is the public URL. |
| `GET /.well-known/oauth-protected-resource` | The protected resource metadata for the whole server (RFC 9728). |
| `GET /.well-known/oauth-protected-resource/mcp` | The protected resource metadata for `/mcp`, for [MCP clients](#signing-in-from-an-mcp-client). |
| `GET /oauth/authorize` | Checks the request and shows the confirmation page, or an MCP client's consent page. |
| `POST /oauth/consent` | The confirmation page's Continue, or the consent page's Allow, which goes to the provider; or Cancel. |
| `GET /oauth/callback` | The provider's answer. |
| `GET /oauth/code` | The redirect URI for `login --no-browser`. The page that ends such a sign-in shows the code itself, so the code never sits in a URL, and this route shows only a note. |
| `GET /oauth/style.css` | The pages' stylesheet. |
| `POST /oauth/token` | Trades the code and its PKCE verifier for an `am_` token. |
| `POST /oauth/revoke` | Revokes a token (RFC 7009). A public client sends no secret. |

1. **The request.** The CLI asks `/oauth/authorize` for:
   - a loopback redirect, `http://127.0.0.1:<any port>/callback` (or `localhost`, or `[::1]`), or `<public URL>/oauth/code`;
   - PKCE S256;
   - the whole server as the `resource`;
   - `read` and `write`;
   - optionally a `lifetime` (`<n>h`, `<n>d` or `never`). Without one, it gets the default lifetime;
   - optionally `purpose=setup`, for `setup-token`: the confirmation page names that command and says it keeps no copy, the lifetime is a year without one, and the token's source is `setup`, labelled `agent-memory setup-token`.
   Anything else is refused. Before the redirect URI is known to be good, the refusal is a page; after, it goes back to the client with `error`, `state` and `iss`.
2. **The confirmation page** is shown at every sign-in. It says what asks, for which scopes, and until when. Its form carries a one-time value, and its POST must come from the public URL's `Origin`.
3. **Continue** sends the browser to the provider with the server's own `state`, `nonce` and PKCE, and sets `__Host-am_signin` (`Secure`, `HttpOnly`, `SameSite=Lax`, ten minutes). The server keeps only hashes of the state and the cookie. Two sign-ins started at once in one browser share that cookie, so only the later one can finish. When this browser signed in at the provider less than an hour ago, the page names that person and Continue skips the provider; Use another account ends that browser session and goes to the provider.
4. **The callback** must come back to the browser that holds that cookie, with a state used once and less than ten minutes after Continue. It checks the provider's `iss` (which must be there when the provider's discovery says it sends one), exchanges the code with the client secret, checks the ID token and the member rules, and sends the client a code with `state` and `iss`. For `login --no-browser`, the callback's page shows the code and state to paste instead, and names the command that asked.
5. **The token request.** The code works once, for five minutes, with the verifier, the same redirect URI, and the same resource. A wrong verifier spends nothing. A code presented again with its verifier, within its five minutes, revokes the token its first use gave, even when the two arrive together. The token is a `signin` token for the whole server, with the scopes the role allows now and the chosen lifetime. The answer also gives the person, org, team, role and `expires_at`.

Every page sends `Content-Security-Policy: default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'`, plus `Referrer-Policy: same-origin`, `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`. Not `no-referrer`: with it, a browser sends `Origin: null` on the form's POST. Continue and Cancel answer with a page that moves on by meta refresh, not a redirect, because Chrome checks `form-action` on every redirect after a form's POST, and providers that hand off to another sign-in service redirect through other origins. Redirects send `no-referrer`. A page has no script, and every value on it is escaped. A server without `AGENT_MEMORY_OIDC_ISSUER` has none of these routes.

### A recreated account

When an organization deletes someone's account at the provider and creates it again, the new account has a new `sub`, and its sign-in is refused even with the same email. Rebind it on the host:

```
docker compose exec server agent-memory-server member rebind --email miguel@acme.com
```

The next verified sign-in with that email binds the new account to the same person, role, team and tokens, and the old `sub` is refused from then on. A rebind by mistake is undone with `member rebind --undo --email`, as long as no new account has bound since.

Rebind is for the same person only. When an email has passed to someone else, don't rebind: on the admin panel, remove the old member, then invite the new person with that email under another name. The removed member keeps their name, tokens revoked, with the email `<name>@removed.invalid`.

Bindings are per issuer. Changing `AGENT_MEMORY_OIDC_ISSUER` to another provider means every member, the first owner too, needs a rebind before their first sign-in there.

The panel's [sign-in settings](#sign-in-settings) can be read and changed on the host too, by name: `provisioning`, `domains`, `default_role`, `default_team`, `groups_claim`, `group_mappings`, `person_name`, `default_lifetime`, `mcp_clients` and `registration`, with the values `signin show` prints. Each change goes to the audit log as the host's. This is the way back in when a setting keeps everyone out, owners too, such as a groups claim the provider won't send:

```
docker compose exec server agent-memory-server signin show
docker compose exec server agent-memory-server signin set groups_claim ''
docker compose exec server agent-memory-server signin set domains acme.com,acme.io
docker compose exec server agent-memory-server signin set group_mappings '[{"group": "agent-memory-admins", "role": "admin"}]'
```

`domains` takes names separated by commas, and `group_mappings` JSON; an empty value clears either. `org` isn't among them: the first owner sets it.

`owner add`, `owner list`, `owner remove`, `member list`, `member rebind` (with or without `--undo`), `signin show` and `signin set` work while the provider is down, so a server whose sign-in is broken can still be fixed.

### Signing in from an MCP client

An MCP client such as an editor can sign in to `/mcp` by itself, through the same provider, with no token made by hand. The server takes three kinds of [client](#clients): one that names itself by a client ID metadata document (an https address whose JSON gives the client's name and redirect URIs), one an owner registered on the host, and, when an owner turns it on, one that registered itself.

```mermaid
sequenceDiagram
  autonumber
  participant M as MCP client
  participant B as Browser
  participant S as agent-memory server
  participant P as Google or Okta
  M->>S: POST /mcp, no token
  S-->>M: 401, WWW-Authenticate with resource_metadata
  M->>S: the protected resource and authorization server metadata
  M->>B: open /oauth/authorize?client_id=<document URL>&resource=<public URL>/mcp
  S->>S: fetch the client's document, check the redirect URI
  alt no grant for this person, client and redirect URI
    S->>B: the consent page
    B->>S: Allow
  end
  opt no provider sign-in in this browser in the last hour
    S->>B: sign in with the provider
  end
  S->>B: back to the client with code, state and iss
  M->>S: POST /oauth/token (code, verifier, resource)
  S-->>M: a one-hour read token for /mcp and a refresh token
```

1. **Discovery.** A 401 on `/mcp` says `WWW-Authenticate: Bearer resource_metadata="<public URL>/.well-known/oauth-protected-resource/mcp", scope="read"`, with `error="invalid_token"` when a token was sent and can't be used. That document names `<public URL>/mcp` as the resource and the public URL as its authorization server, whose metadata says `client_id_metadata_document_supported`.
2. **The client's document.** The client ID is the document's address. The server fetches it with every limit a stranger's address needs:
   - https on port 443, with a path, no user name and no fragment;
   - the host is resolved once, every address it gives is checked, and the server connects to that checked address;
   - loopback, private, link-local, cloud metadata (169.254.0.0/16), 100.64.0.0/10, 0.0.0.0, `fc00::/7`, `fe80::/10`, `fec0::/10`, IPv4-mapped and IPv4-compatible IPv6, and the prefixes that reach IPv4 (6to4, NAT64, Teredo) are refused;
   - no redirect is followed, the whole fetch (lookup, connection, TLS and reading) has five seconds, and the document may be at most 64 KB;
   - its `client_id` must equal its address exactly, its `token_endpoint_auth_method` must be `none`, and its redirect URIs must be ASCII with no backslash or user name, and https, http to a loopback address, or the app's own scheme;
   - at most four fetches run at once, one a host, and sixty start a minute, twenty of them from one address. A lookup that outlives its fetch keeps its place until it ends. A document is kept for its `max-age`, between five minutes and a day (an hour without one). A failure is kept ten seconds, which is the per-client limit. When a limit stops a refresh, the document kept before is used, so a known app still signs in.

   A document that can't be used is a page, never a redirect. So is a redirect URI the document doesn't list or one on this server. The request's redirect URI passes the same checks as the document's, and a loopback one, which may differ in port, is matched by a strict pattern, so an address a browser reads differently from Python (such as one with a backslash) never matches.
3. **The request.** The `resource` must be `<public URL>/mcp`, or `invalid_target`. Whatever scope the client asks for, it gets `read`.
4. **Consent, once per client.** The consent page names the app (without control or format characters, such as right-to-left overrides) and the host of its address, in its ASCII form so a look-alike host shows as `xn--…` (or says an owner registered it, or that it registered itself and nobody vouches for its name), the client ID, the redirect URI, and the person, and says it can read every memory that person can. A loopback redirect URI gets a note that the app runs on this computer. The person chooses how long the app stays connected: the default lifetime, a day, a week, 30 or 90 days, a year, or no end. Allow records a grant: the person, the client, the redirect URI (a loopback port left out), the fingerprint of the app's name and redirect URIs, and the lifetime. The browser remembers the approval in `__Host-am_consent` (`Secure`, `HttpOnly`, `SameSite=Lax`, a year), whose value the server keeps hashed with the person's name.
   - **Before the provider sign-in,** the server looks for the grant: through this browser's session when its provider sign-in is less than an hour old, else through `__Host-am_consent`. With neither, the consent page comes first, and the provider sign-in starts only after Allow.
   - **With a grant,** the page is skipped. With a fresh session too, the code goes back at once; without one, the browser goes straight to the provider.
   - **After the provider sign-in,** the person who signed in must hold the grant or have just approved. Otherwise the consent page is shown to them then, before any code.
   - **The page comes back** for a new redirect URI, a withdrawn grant, an app whose name or redirect URIs changed, or another person. A remembered grant keeps the lifetime chosen when it was approved.
   - Withdrawing a grant revokes every token and refresh token it gave, a token being made at that moment too. Removing a member withdraws their grants.
5. **The token.** The code works as for the CLI: once, for five minutes, with its verifier, redirect URI and resource. The person must still hold the grant. The answer is an `am_` access token with the `oauth` source, `read` only, for one hour, bound to `/mcp`: it works on `/mcp` and nothing else, so `/v1` refuses it. With it comes a refresh token (`amr_…`), which starts a family that ends at the grant's lifetime.
6. **Refresh.** `grant_type=refresh_token` gives a new one-hour access token and a new refresh token in the same family; an access token never outlives its family. Each refresh checks again that the person is an active member, the client isn't blocked, and the grant hasn't been withdrawn. A refresh token works once: one used again revokes its whole family and the access tokens it gave, and the audit log records `refresh_reused`. A wrong `scope` or `resource` is refused before the token is spent. The token is spent last, in the same transaction that checks once more that nothing ended the sign-in meanwhile (a withdrawal, a sign-out, a block, another request with the same token) and makes its successor; so a refresh that fails on the way leaves the token for the client to try again, and a revocation that lands during a refresh ends it too. Revoking a refresh token at `/oauth/revoke` ends its family; a token issued to an MCP client is revoked only by that client, and a confidential client's only with its credentials. Signing out everywhere, and `agent-memory-server token revoke --person`, end a person's refresh tokens. Refreshes write no audit row each; the sign-in's first token does.
7. **Cleanup.** Access tokens and refresh tokens are deleted a day after they end; a used refresh token is kept a week. A reuse after that is still caught: a refresh token (`amr_<family>_<random>`) names its family, and a family still alive means the token was used before.

### Editors, checked by hand

The first two clients below were connected straight to a test server's `/mcp`, with sign-in through a stand-in provider, on 5 December 2026. Connected means it signed in, got a token, and listed `search`, `get` and `list`; the tools weren't called from a model session, but a call takes the same token check as the listing.

A direct `/mcp` entry reaches one server, and needs neither the CLI nor a token file. `agent-memory mcp`, the entry `connect --editor` writes under the name `agent-memory`, reaches every server a repo reads, and has the `repos` tool. Give a direct entry another name, such as `agent-memory-team`, so neither hides or overwrites the other.

| Client | Version | How it names itself | What to do | Result |
| --- | --- | --- | --- | --- |
| Claude Code | 2.1.332 | A client ID metadata document, `https://claude.ai/oauth/claude-code-client-metadata`, whose redirect URIs are `http://localhost/callback` and `http://127.0.0.1/callback`, on any port | `claude mcp add --scope user --transport http agent-memory-team https://memory.acme.internal/mcp`, then `/mcp` in a session, or `claude mcp login agent-memory-team`. On a machine without a browser, `claude mcp login --no-browser agent-memory-team` prints the address, and asks in the terminal for the address the browser ends at. Its `--client-id` and `--callback-port` aren't needed. | Connected with dynamic registration off. A one-hour read token and a refresh token. With the MCP clients setting on "only clients an admin allowed" ([Sign-in settings](#sign-in-settings)), allow it on the host before anyone signs in, `docker compose exec server agent-memory-server client allow --client-id https://claude.ai/oauth/claude-code-client-metadata`, or on the panel's Clients page after its first sign-in asks. |
| Cursor CLI (`cursor-agent`) | 2026.03.18 | A client registered on this server, whose ID is set in its `mcp.json`, or dynamic registration. It has no metadata document: with registration off and no client ID, it stops with "Incompatible auth server: does not support dynamic client registration". | Register it once, on the host or with the panel's Register a client ([Clients](#clients)), as a public client, since its ID sits in every `mcp.json`: `docker compose exec server agent-memory-server client add --name Cursor --redirect-uri http://localhost:8787/callback`. Each person puts the client ID it prints in `~/.cursor/mcp.json` or a project's `.cursor/mcp.json`: `{"mcpServers": {"agent-memory-team": {"url": "https://memory.acme.internal/mcp", "auth": {"CLIENT_ID": "amc_…"}}}}`, then runs `cursor-agent mcp login agent-memory-team`. | Connected, with registration off. A registered client is allowed from the start, so this works under either MCP clients setting. Dynamic registration works too, but each laptop registers its own client, which an admin must allow one by one under "only clients an admin allowed", and whose consent page says nobody vouches for its name. Its callback is always `http://localhost:8787/callback`: one sign-in at a time on a machine, nothing else on port 8787, and over SSH the port forwarded (`ssh -L 8787:localhost:8787`), since it has no pasted fallback. It sends no `state`; PKCE binds the code instead. |
| Cursor (the editor), VS Code, Codex, a claude.ai custom connector | | | | Not checked yet. `connect --editor cursor,codex` writes `agent-memory mcp` for the editor and Codex. VS Code can take the same command by hand. A claude.ai connector has only the direct route, and needs the server on a public https address, since claude.ai calls it from Anthropic's side. |

Neither needed a change to the server.

### Clients

| Kind | Client ID | How it gets here |
| --- | --- | --- |
| Metadata document | its document's https address | It asks, and its row is made then, so an admin can allow or block it. |
| Registered | `amc_…`, or the one the owner chose | `agent-memory-server client add`. Allowed from the start. Public, or confidential with a secret shown once and kept hashed, sent with `client_secret_basic` or `client_secret_post`. |
| Registered itself | `amd_…` | `POST /oauth/register` (RFC 7591), only while Dynamic registration is on. Public clients only (`token_endpoint_auth_method: none`), ten registrations a minute for the whole server. One that no token used within a week is dropped. |

A client is allowed, blocked, or neither. Blocking one withdraws every grant it has, which revokes its tokens and refresh tokens, and refuses its sign-in, its token requests and its refreshes from then on. With the setting "only clients an admin allowed", a client that isn't allowed gets a page that names its client ID instead of the consent page, so an admin can allow it. Its redirect URIs, like a document's, must be https, http to a loopback address, or the app's own scheme, and none may be on this server.

```
docker compose exec server agent-memory-server client add --name "Team editor" --redirect-uri http://127.0.0.1:33418/callback [--confidential] [--client-id cursor-acme]
docker compose exec server agent-memory-server client list
docker compose exec server agent-memory-server client allow --client-id https://app.example/oauth/client.json
docker compose exec server agent-memory-server client block --client-id amd_3f9c…
docker compose exec server agent-memory-server client remove --client-id cursor-acme
```

A metadata document client can be allowed or blocked before it first asks. Only a registered or self-registered client can be removed; a document client would ask again, so block it instead.

### Okta zero-touch

With Okta's Cross App Access, an app the organization already trusts, such as an agent platform its people sign in to, gets a token for `/mcp` without a browser or a consent page. Okta signs an ID-JAG (an identity assertion authorization grant) for the person and the app, and the app trades it at `/oauth/token` with the RFC 7523 grant `urn:ietf:params:oauth:grant-type:jwt-bearer`. It is off unless `AGENT_MEMORY_EMA_ISSUER` is set, and that must equal `AGENT_MEMORY_OIDC_ISSUER`, so the ID-JAG's `(iss, sub)` is the provider account a sign-in bound. Otherwise the server refuses to start.

- **The metadata** then lists the grant in `grant_types_supported`, and `urn:ietf:params:oauth:grant-profile:id-jag` in `authorization_grant_profiles_supported`.
- **Only a confidential client an owner registered** may present one (`client add --confidential`, with `--client-id` set to the client ID Okta puts in the ID-JAG). A public, self-registered or metadata-document client gets `unauthorized_client`; a blocked one, `invalid_client`.
- **The server checks the ID-JAG:**
  - its signature, against the provider's JWKS, as for an ID token;
  - `typ` `oauth-id-jag+jwt`, or `application/oauth-id-jag+jwt`;
  - `iss`, and a `sub`;
  - `aud`, this server's issuer alone;
  - `resource`, when there is one, naming its `/mcp` (one value or a list; a trailing slash doesn't matter). The token is for `/mcp` either way;
  - `client_id`, the client that presents it and authenticated;
  - `exp`, at most ten minutes ahead, and `iat` not in the future, within two minutes;
  - a `jti` it hasn't seen, kept until the assertion ends;
  - a `scope` claim, when there is one, that includes `read`.
- **The person must have signed in once** in the browser, which bound their provider account to a member. An ID-JAG for an unbound `sub` is refused, with a message to sign in once; so is one for a removed member, or for an account a rebind replaced.
- **The result** is a one-hour `read` token for `/mcp` with source `oauth`, and no refresh token: the app asks Okta for a new ID-JAG instead. Blocking the client revokes these tokens, as it does the others, and removing the member does too. A block or a removal that lands while an exchange is under way refuses it, and leaves no token.
- **What ends it:** removing the member, blocking or removing the client, or unassigning the person in Okta. Sign out everywhere revokes the tokens the app holds, but its next ID-JAG gets a new one, as a new sign-in would.
- **The audit log** records each refusal (`id_jag_refused`, with the reason). A token given this way adds no row, as a refresh adds none. Ended tokens are deleted a day later, with the other MCP tokens.

The server's token endpoint is its own (since S2b), so this doesn't go through the SDK's `exchange_identity_assertion`. It follows the same rules: confidential clients only, `unauthorized_client` for any other, and no refresh token. Every confidential client an owner registered may use it once `AGENT_MEMORY_EMA_ISSUER` is set; there is no per-client switch.

It was built against draft 06 of the ID-JAG specification and the MCP SDK's extension, and checked with ID-JAGs this repo's tests sign. It hasn't been tried with a real Okta organization yet.

## Admin panel

With sign-in on, `/admin` is the admin panel, for admins and owners, and `/account` is the [account page](#account-page), for every member. Their pages are plain HTML forms built on the server, with no script, on one small stylesheet the server serves.

**Signing in.** `/admin` or `/account` with no session shows a Sign in button, which goes through the provider like any sign-in and comes back to the page asked for. Every sign-in in a browser, for the CLI, an MCP client, the panel or the account page, leaves a browser session there:

- The cookie is `__Host-am_session` (`Secure`, `HttpOnly`, `SameSite=Lax`). It holds a random value that `memories.sqlite` keeps only hashed, with the time of the provider sign-in.
- A session ends after eight hours, at Sign out, or when its person is signed out everywhere or removed.
- The panel and the account page ask for a new sign-in after an hour without use.
- `/oauth/authorize` reuses the session's provider sign-in for an hour after it, then goes back to the provider.

A Member or Reader gets 403, with a button to sign in with another account.

**Every request reads the person's role again,** so a demotion or a removal applies at the next click. Every POST must come from the public URL's `Origin` and carry the session's form value, an HMAC of the session's own secret, so a page another site serves can't post as you. The two forms whose answer shows a secret, Make a token and Register a client, also carry a one-time value, so reloading that answer makes nothing twice. No GET changes anything.

| Page | |
| --- | --- |
| Members | Each person's role, teams, how they joined (invited or joined), status, last sign-in and active tokens. Filters by role and team, and a CSV export. Invite an email under a person name, role and team; no mail is sent, so tell them to sign in. Change the role or team of one person, or of everyone ticked. Sign out everywhere: revoke their tokens, end their sessions, spend any sign-in code they haven't exchanged yet, and keep them a member. Reconnect sign-in: the panel's `member rebind`. Remove: sign them out everywhere, and refuse their sign-in until they're invited again. |
| Tokens | Every active token: person, source, label, scopes, resource, created, ends, last used. Revoke one, with every token made from it; an MCP client's token ends its refresh tokens too, so the app signs in again rather than refreshing. Make a token for an active member, shown once: read, write or both, within what their role allows, with a lifetime such as `90d` or `never` (the default lifetime to start). Its source is `panel`, so it follows the member like a sign-in token: a demotion narrows it, and removal revokes it. |
| MCP clients | Every client that asked, was registered, or was allowed or blocked ahead: its name, client ID or metadata document address, kind, where it redirects, status, how many people approved it, and last use. Allow or block one; blocking withdraws its grants and revokes its tokens and refresh tokens. Register a client, public or with a secret shown once. Remove a registered one. With the setting "only clients an admin allowed", a client must be allowed here before anyone can approve it. |
| Sign-in | Owners only. The provider from the server's environment, read-only, and the [sign-in settings](#sign-in-settings). Group mappings are one per line: `group, role, team`, where the role and the team may be left out. A value that doesn't check saves nothing. |
| Audit log | The newest 500 entries, with filters on what, who and on what, and a CSV export of every match. The log keeps a year. |

**Who may do what:**

- Owners manage everyone but the first owner, and change the sign-in settings.
- Owners make and revoke tokens for anyone but the first owner, who makes and revokes their own, and revoke tokens of people who aren't members, such as the host's hand-made ones.
- Admins manage Members and Readers, and may make someone only a Member or a Reader. They make and revoke tokens only for Members and Readers, and revoke their own. They allow, block, register and remove MCP clients. They can't pass on a removed owner's or admin's email. They see the audit log.
- Nobody can demote, remove or rebind the first owner from the panel, nor change their team. Only the host can: `owner remove`, then the panel.

Every change goes to the audit log, under the person who made it. The CSV exports put `'` before a cell that starts with `=`, `+`, `-`, `@`, a tab or a carriage return, so a spreadsheet doesn't run it as a formula.

### Account page

`/account` is for every active member, whatever their role, as Claude's settings show a person their own sessions. It follows the panel's rules: a browser session through the provider, the role read again on every request, and every POST from the public URL's `Origin` with the session's form value.

- **Who you are here:** name, email, role, team, and the other teams you may write as.
- **Your tokens:** CLI sign-ins, setup tokens, read-only children, MCP clients' tokens, and tokens an admin made for you, each with its source, label, scopes, resource, when it ends and when it was last used. Revoke any of them; an MCP client's token ends that app's sign-in, with its refresh tokens, and the app signs in again. Nobody else's are shown or can be revoked here.
- **Connected apps:** the MCP clients you approved, with the redirect, when, for how long, and last use. Withdraw one: its tokens and refresh tokens are revoked, and it asks for your consent again next time.
- **Sign out everywhere:** revoke every token you hold, end every browser session, this one too, and spend any sign-in code not yet exchanged. You stay a member.
- **Sign out:** end this browser's session only.

An admin or owner gets a link to the admin panel, and the panel links back here.

## A write, step by step

```mermaid
sequenceDiagram
  autonumber
  participant C as CLI (Approve, sync) or curl
  participant R as Browser rules
  participant A as /v1/memories
  participant S as memories.sqlite
  participant Q as Qdrant
  C->>R: POST, Content-Type: application/json
  R->>A: Host, Origin and Content-Type pass
  A->>A: memory_rules.build_document()<br/>unknown keys or transcript_path → 400
  A->>S: BEGIN IMMEDIATE, look up the id
  break same id, different content
    S-->>A: conflict, the stored row is kept
    A-->>C: 409 with the stored text
  end
  alt new id
    S-->>A: inserted (supersedes stamps the old row)
  else same id, same content
    S-->>A: unchanged, nothing written
  end
  A->>Q: embed every pending row, upsert
  alt Qdrant answers
    A-->>C: 201 or 200, embedded: true
  else Qdrant down
    A-->>C: 201 or 200, embedded: false
    Note over A,Q: the retry loop embeds it at startup and every 30 s
  end
```

## Browser rules

These apply to every route, `/mcp` included, whether auth is on or off:

```mermaid
flowchart TD
  req["HTTP request"] --> host{"Host in<br/>AGENT_MEMORY_ALLOWED_HOSTS?"}
  host -- no --> r421["421<br/>(DNS rebinding)"]
  host -- yes --> origin{"Origin header?"}
  origin -- "yes, not listed" --> r403["403<br/>(a web page)"]
  origin -- "none, or listed" --> write{"POST, PUT<br/>or PATCH?"}
  write -- no --> route["the route"]
  write -- yes --> json{"Content-Type:<br/>application/json?"}
  json -- no --> r415["415<br/>(form or text/plain POST)"]
  json -- yes --> route
```

- A `Host` that isn't in `AGENT_MEMORY_ALLOWED_HOSTS` gets a 421. The default is `127.0.0.1:8765,localhost:8765`.
- A request with an `Origin` that isn't in `AGENT_MEMORY_ALLOWED_ORIGINS` gets a 403. The default allows none. The CLI sends no `Origin`.
- A `POST`, `PUT` or `PATCH` without `Content-Type: application/json` gets a 415. `DELETE` has no body: an MCP client ends its session with one, often without a `Content-Type`, and a browser can't send it cross-site without a preflight, which the server never answers.
- With [sign-in](#signing-in-from-the-cli) on, a few routes differ:
  - The metadata documents, `/oauth/token` and `/oauth/revoke` take any `Origin`. They use no cookie, so another web page gains nothing from calling them. They answer a CORS preflight and send `Access-Control-Allow-Origin: *`, so a browser-based MCP client can sign in. `/mcp` still needs an `Origin` in `AGENT_MEMORY_ALLOWED_ORIGINS`.
  - `/oauth/token`, `/oauth/revoke`, `/oauth/consent`, and the forms of the [admin panel](#admin-panel) and the [account page](#account-page) take `application/x-www-form-urlencoded` POSTs, and only that.
  - `/oauth/consent` also needs the public URL's own `Origin` and the page's one-time value. The panel's forms need that `Origin` and the session's form value.
  - `/oauth/authorize`, `/oauth/callback` and `/oauth/code` are GET only.
  - The `Host` rule applies to all of them.

## Embedding

```mermaid
flowchart TD
  start["serve starts"] --> cfg{"configured embedder<br/>= embedding_state?"}
  cfg -- "no" --> stop1["refuse: run reindex"]
  cfg -- "yes, or no state yet" --> reach{"Qdrant reachable?"}
  reach -- "no" --> wait["start anyway<br/>rows wait as pending"]
  reach -- "yes" --> coll{"active collection<br/>exists, right size?"}
  coll -- "missing or other size" --> stop2["refuse: run reindex --rebuild"]
  coll -- "yes, or first run (created)" --> ready["ready: embed pending rows"]
  wait -. "retry every 30 s" .-> reach
```

Each embedder gets its own Qdrant collection, `memories-<provider>-<dimension>-<hash8>`. The default is `memories-fastembed-384-2d705fdd`. The collection's metadata records the provider, model, revision, dimension and distance, and so does the `embedding_state` row in `memories.sqlite`.

- **On write:** every row the active collection lacks is embedded, including an old row whose `superseded_by` just changed. Long notes (over 1,500 characters) are split into overlapping chunks (`chunk_index`, `chunk_count`) so content past `bge-small-en-v1.5`'s 512-token window remains searchable; stale tail chunks are cleared after upsert, and `search` deduplicates hits by `document_id`.
- **Qdrant down:** the row is still stored and the response says `embedded: false`. The server tries again at startup and every 30 seconds (`AGENT_MEMORY_EMBED_RETRY`). While Qdrant is unavailable, `search` falls back to SQLite FTS5 keyword results with a `notice` unless `AGENT_MEMORY_FTS_FALLBACK=off`.
- **Mismatch:** at startup the server compares the configured embedder with `embedding_state`, and with the live collection's vector size. On any mismatch it refuses to start, and names the command that fixes it.

In compose, the variables in the settings table below come from `.env`, but for the sign-in ones, which the compose files don't pass through yet. To switch models, set `AGENT_MEMORY_EMBEDDER` and `AGENT_MEMORY_EMBED_MODEL` there, then run `reindex` as below.

## Commands

```
agent-memory-server serve [--host 0.0.0.0] [--port 8765]
agent-memory-server reindex [--rebuild] [--prune [--yes] [--include-legacy]]
agent-memory-server token create [--expires <n>h|<n>d|never] | list | revoke <id> | revoke --person <name>
agent-memory-server owner add --email <e> --person <name> --org <org> --team <team> | list | remove --email <e>
agent-memory-server member list | rebind [--undo] --email <e>
agent-memory-server signin show | set <name> <value>
agent-memory-server client add --name <n> --redirect-uri <u> [--confidential] [--client-id <id>] | list | allow | block | remove --client-id <id>
```

`serve` holds `/data/server.lock`. `reindex` takes the same lock, so stop the server first:

```
docker compose stop server
docker compose run --rm -T server agent-memory-server reindex
docker compose up -d server
```

Start the server again with `up -d`, not `docker compose start server`: with Docker Desktop 20.10.12 and Compose 2.2.3, `start` (and a plain `docker start`) sometimes hung for good, while `up -d server` worked. `up -d` also recreates the container when `compose.yaml` or `.env` changed, so a new `AGENT_MEMORY_EMBEDDER` takes effect, where `start` would reuse the old container's settings. If reindex failed after such a change, the server refuses to start, and keeps restarting until a reindex succeeds; `scripts/embed` says so, and `docker compose logs server` shows why. `-T` keeps reindex's output: on that Compose, `run` without `-T` printed nothing when the shell had no terminal, as in a script or an agent's shell.

`reindex` prints a line for each step: the collection it dropped (with `--rebuild`), created or reused, how many memories it embedded, the collection's point count, the active collection, and with `--prune` the collections it would delete or deleted.

`scripts/embed --rebuild` runs those three steps with `reindex --rebuild`, and `scripts/embed --prune` with `reindex --prune --yes --include-legacy`. It refuses every other flag, `--repo` among them, and goes away one release after the cutover.

- **`reindex`** embeds every row the configured embedder's collection lacks. It checks that the Qdrant point count matches the expected chunk count recorded in `memories.sqlite`, then makes that collection the active one. Deployments upgrading from v0.3.0 keep `chunk_count = 1` for already-embedded rows; run `agent-memory-server reindex --rebuild` once if you want pre-existing notes over 1,500 characters split into chunks.
- **`--rebuild`** drops that collection first.
- **`--prune`** lists the other collections whose name starts with `memories`. With `--yes` it deletes them.

`--prune` keeps the legacy `memories` collection unless you add `--include-legacy`. Nothing writes it since the cutover, so `scripts/embed --prune` deletes it too.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `AGENT_MEMORY_AUTH` | `on` | `off` turns auth off; the local `compose.yaml` sets it. Anything else means bearer tokens. |
| `AGENT_MEMORY_SERVER_DATA` | `/data` | `memories.sqlite` and `server.lock`. |
| `AGENT_MEMORY_QDRANT_URL` | `http://qdrant:6333` | Qdrant on the compose network. |
| `AGENT_MEMORY_QDRANT_API_KEY` | none | Sent as `api-key` when Qdrant has one. |
| `AGENT_MEMORY_PORT` | `8765` | Read by the compose files, not by the server: the port published on the host. The server listens on 8765 inside the container either way. See [deploy.md](deploy.md#a-second-stack-by-hand). |
| `AGENT_MEMORY_ALLOWED_HOSTS` | `127.0.0.1:8765,localhost:8765` | See the browser rules. `compose.yaml`'s default is `127.0.0.1:8765` plus `127.0.0.1` and `localhost` on `AGENT_MEMORY_PORT`. `compose.team.yaml` has no default: it puts `127.0.0.1:8765` in front of the names you set. If you set it yourself, keep `127.0.0.1:8765`, which the image's health check sends. |
| `AGENT_MEMORY_ALLOWED_ORIGINS` | none | See the browser rules. |
| `AGENT_MEMORY_MODELS_DIR` | `/opt/agent-memory/models` in the image | Where the baked checkpoint is. The image sets `HF_HUB_OFFLINE=1`, so the server never downloads a model. |
| `AGENT_MEMORY_OIDC_ISSUER`, `AGENT_MEMORY_PUBLIC_URL`, `AGENT_MEMORY_OIDC_CLIENT_ID`, `AGENT_MEMORY_OIDC_CLIENT_SECRET_FILE` | none | Sign-in; see [Sign-in](#sign-in). `compose.team.yaml` passes the first three from `.env`, and sets the last to its compose secret. |
| `AGENT_MEMORY_EMA_ISSUER` | none | Turns on [Okta zero-touch](#okta-zero-touch). Must equal `AGENT_MEMORY_OIDC_ISSUER`. |
| `AGENT_MEMORY_OIDC_CLIENT_SECRET_PATH` | `/dev/null` | Read by `compose.team.yaml`, not by the server: the file on the host that holds the provider app's secret, mounted as a compose secret at `/run/secrets/oidc_client_secret`. See [deploy.md](deploy.md#sign-in-with-the-organizations-provider). |
| `AGENT_MEMORY_EMBEDDER`, `AGENT_MEMORY_EMBED_MODEL` | `fastembed`, `BAAI/bge-small-en-v1.5` | See [embedding-model.md](embedding-model.md). |
| `AGENT_MEMORY_FTS_FALLBACK` | `on` | When `on` (default), `search` falls back to SQLite FTS5 keyword results with a `notice` if Qdrant or the embedder is unavailable. Set `off` to return `503` / `QueryUnavailable` instead. |

## Tests

`python3 -m unittest discover -s scripts -p 'test_*.py'` runs everything that needs only the standard library. That includes the store, request rules, tokens and identity, embedding, reindex, lock, and CLI, with a `HashEmbedder` and an in-memory Qdrant. `test_server_client.py` checks the CLI's config files, `connect`, `migrate` and `list` against a stub server on `127.0.0.1` (`stub_server.py`), using real urllib requests. `test_cutover.py` checks Approve, Reject, the outbox and `sync`, `land`, the git hook's timing, the review page, `scripts/embed` and `scripts/setup` the same way, and the older CLI tests in `test_agent_memory.py` run against that stub too. `scripts/test-server` runs the same suite under `uv run --extra server`, which adds the HTTP route tests and `/mcp` through the SDK's session manager (`test_server_mcp.py`), and one `migrate` run against the real app. CI runs both. It also builds the image, checks that `/v1/health` answers with auth on and off, that `/v1/whoami` and `/mcp` need a token, and that a read token made with `token create` works for both. Last, the CLI on the runner runs `connect`, `migrate` (twice) and `list` against the image. The `package` job installs the CLI with `uv tool install` from this commit on GitHub and with `./scripts/install`, and checks the hooks it writes. The `release-image` job builds the image for amd64 and arm64 as the release workflow does, pushes it to a registry on the runner, and checks `/v1/health` on each platform with `scripts/image-health`, then runs the no-clone `compose.yaml` and `compose.team.yaml` against it. With sign-in on, `compose.team.yaml` then runs beside `scripts/fake-oidc-provider`, a stand-in provider started from the same image, and the CLI on the runner signs in end to end through `scripts/fake-browser`: `connect --sign-in`, the admin panel, `setup-token` and `logout`.

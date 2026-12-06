# Deploying agent-memory

There are three ways to run it. Each one has two parts: the `agent-memory` CLI on each laptop, and one server in Docker, which is `agent-memory-server` next to Qdrant.

| Setup | CLI | Server | Auth |
| --- | --- | --- | --- |
| [One laptop, from a clone](#one-laptop-from-a-clone) | `./scripts/install` (editable) | `./scripts/setup`, built from the clone | off, loopback only |
| [One laptop, without a clone](#one-laptop-without-a-clone) | `uv tool install roune-agent-memory` (from v0.2.0; before that, from git) | `agent-memory setup`, with `compose.yaml` from the package and the published image | off, loopback only |
| [A team server](#a-team-server) | the same tool install on each laptop | `compose.team.yaml`, the published image | on |

The image is `ghcr.io/roune/agent-memory-server:<version>`, for `linux/amd64` and `linux/arm64`. `compose.yaml` and `compose.team.yaml` pin the version of their release. To run another image, set `AGENT_MEMORY_IMAGE` in `.env`.

## Where the CLI keeps its state

The CLI's own files live in `${XDG_DATA_HOME:-~/.local/share}/agent-memory/`:

| Path | What |
| --- | --- |
| `inbox/` | Bundles that wait for review, with copies of transcripts. They never leave the laptop. |
| `outbox/` | Approved requests that wait for the server. |
| `review.json` | The pid and port of a running review page. |
| `capture.log` | What the hooks did. |

The folder is created with mode 0700. `AGENT_MEMORY_DIR` puts these files somewhere else. Config stays in `~/.config/agent-memory/` (see [server.md](server.md#connecting-the-cli)).

Before the tool install, these files lived in the clone: `inbox/`, `outbox/`, `data/review.json` and `data/capture.log`. The first command after the upgrade moves them. `agent-memory install` also moves them from the clone whose `bin/agent-memory` the hooks ran. The move:

- never overwrites anything. A folder that exists in both places is merged entry by entry. A file whose name is already taken stays where it was, and the command says so.
- appends an old `capture.log` to the new one, and drops an old `review.json` when a new one exists.
- prints one line for each path it moved, and writes the same line to `capture.log`.
- does nothing on the next run, because nothing is left at the old paths.
- copies a file across file systems under a temporary name, then renames it, so a move cut short leaves no partial file.
- remembers each clone it moved from, in `.moved-from`, and checks it again on every command. An older CLI still running from that clone, such as a git hook, may file new bundles there.

The rest of the clone's `data/` stays where it is: the server's `data/server`, Qdrant's `data/qdrant`, and the old laptop store `data/memories.sqlite`, which `agent-memory migrate` reads.

## Upgrading the CLI to the tool install

1. Install the CLI:
   - From a clone, run `git pull` first, so the clone's own code is the new one too, then `./scripts/install`. It removes the old `~/.local/bin/agent-memory` link to the clone, then runs `uv tool install --editable .`.
   - Without a clone, run `uv tool install git+https://github.com/roune/agent-memory`. If `~/.local/bin/agent-memory` is the old link into a clone, remove it first. uv won't replace a file it didn't write.
2. Run `agent-memory install`. It updates the hooks it wrote, where they are, to run the installed command, and moves the old clone's state.
3. Git hooks: `install` also points the git hooks at the installed command in every repository it knows: the ones recorded in `~/.config/agent-memory/git-hooks` (each `install --git-repo` and `config --git-hooks true` adds one), and the old clone itself. After it has written everything, it names each repository whose git hooks still run another command. In each one, and in any repository set up before the record existed, run `agent-memory config <repo> --git-hooks true`. Until then those hooks run `<clone>/bin/agent-memory`. If that clone wasn't pulled, its old code files bundles in `<clone>/inbox` and auto-approved items in `<clone>/outbox`. The next `agent-memory` command moves them, because the clone is recorded.

`agent-memory install` updates only the entries it wrote:

- In `~/.claude/settings.json` and `~/.codex/hooks.json`, those are the entries whose command runs `agent-memory capture`.
- For Cursor and Pi, those are the files that carry the `agent-memory-hook` line: `~/.cursor/hooks/agent-memory.sh` and `~/.pi/agent/extensions/agent-memory/index.ts`.

Each entry keeps its place and its other keys, such as a `timeout`. Every other hook stays as it is. If a file at one of those paths has no marker, install stops before it writes anything and says which file it is.

The CLI's distribution name is `roune-agent-memory`, and uv names the tool after it. The command is still `agent-memory`. If you installed it under the old name, switch once:

```
uv tool uninstall agent-memory
uv tool install git+https://github.com/roune/agent-memory
agent-memory install
```

From a clone, run `./scripts/install --force` instead of the second line. From v0.2.0 the second line can be `uv tool install roune-agent-memory`. The hook path, `~/.local/bin/agent-memory`, doesn't change.

`agent-memory install` refuses to write hooks from a run that won't last, such as `uvx` or `pipx run`: the copy it runs sits in a cache that gets cleaned. Install the CLI first, then run `agent-memory install`. `agent-memory --version` prints the installed version.

## Git hooks in a folder Cursor manages

Cursor can set a repository's `core.hooksPath` to `~/.cursor/agent-hooks/<id>/`. It owns that folder: hook names there link to its `.dispatcher`, which runs the hooks path the repository had before (named in `.cursor-original-hooks-path`, usually `.git/hooks`) and then Cursor's own `<hook>.cursor*` files. A file written into that folder can vanish when Cursor rebuilds it.

So when `install --git-repo` or `config --git-hooks true` finds that folder, it:

- writes `post-commit` and `post-merge` into the hooks path Cursor recorded, which survives a rebuild and still runs if Cursor resets `core.hooksPath`;
- links `post-commit` and `post-merge` in Cursor's folder to `.dispatcher`, as Cursor links its own hooks, when they aren't linked already;
- moves hooks an older install wrote into Cursor's folder out of it;
- changes none of Cursor's files, and stops before writing anything if Cursor recorded no hooks path, its dispatcher is missing, or another file holds one of those names.

`agent-memory config <repo>` reports `installed: False` if Cursor drops a link; run `config <repo> --git-hooks true` again. `config --git-hooks false` and `uninstall` remove only the scripts and links recorded in `~/.config/agent-memory/git-hooks`. A `Co-authored-by` trailer on commits in such a repository comes from Cursor's `commit-msg.cursor.co-author`, not from agent-memory.

Any other `core.hooksPath` outside the repository's `.git/hooks` gets the hooks as before, and install names the folder, since another tool may manage it.

The hooks run the command as it was called. For a tool install that's `~/.local/bin/agent-memory`, or uv's tool bin folder, which survives `uv tool upgrade roune-agent-memory`. Run from a clone without the tool install, the hooks run `<clone>/bin/agent-memory`, as before.

## One laptop, from a clone

```
git clone https://github.com/roune/agent-memory && cd agent-memory
./scripts/install            # uv tool install --editable .
./scripts/setup              # builds the image, starts it and Qdrant, waits for /v1/health
agent-memory install         # editor hooks, after a yes
agent-memory connect --editor claude-code   # optional: MCP in the editor
```

`scripts/setup` runs `docker compose up -d --build`, so the server runs this clone's code, tagged with the release's image name. See [server.md](server.md#try-it).

## One laptop, without a clone

You need [uv](https://docs.astral.sh/uv/) and Docker with Compose.

```
uv tool install roune-agent-memory
agent-memory setup
agent-memory install         # editor hooks, after a yes
```

The PyPI package exists from v0.2.0. Until then, and for the unreleased main, install from git: `uv tool install git+https://github.com/roune/agent-memory`.

### Other ways to install the CLI

- **Homebrew** (from v0.2.0), from the tap `roune/homebrew-tap`:

  ```
  brew install roune/tap/agent-memory
  ```

  The full name works as it is. To install by the short name, tap it and trust the formula first. Homebrew doesn't ask: it refuses a short-name formula from a third-party tap until it is trusted. So: `brew tap roune/tap`, then `brew trust --formula roune/tap/agent-memory`, then `brew install agent-memory`.
  Other untrusted taps on the same machine can make `brew install` fail too, in Homebrew's check of installed formulae. `brew trust` those, or untap the ones you don't use.

  The formula installs only the CLI, so Docker is still yours to install. The hooks that `agent-memory install` writes run `$(brew --prefix)/bin/agent-memory`, the link that stays put across upgrades, not the versioned `Cellar/` folder it leads to.
- **pipx:** `pipx install roune-agent-memory`.
- **The install script** (from v0.2.0), for a machine with neither uv nor Homebrew:

  ```
  curl -LsSf https://github.com/roune/agent-memory/releases/latest/download/install.sh | sh
  ```

  Read it first: it is `scripts/install.sh`, attached to each release with the version filled in. If uv is missing it asks before installing it, through uv's own installer with `UV_NO_MODIFY_PATH=1`, so no shell file is edited. Without a terminal to ask on, it prints the uv command and stops; add `--yes` to say yes ahead: `curl -LsSf <url> | sh -s -- --yes`. Then it installs `roune-agent-memory` pinned to the release's version with `uv tool install`, and prints `agent-memory setup` and `agent-memory install` as the next steps, plus an `export PATH=…` line when uv's bin folder isn't on `PATH`. It never runs them. A copy from a clone needs `--version <version>`.
- **Try without installing:** `uvx --from roune-agent-memory agent-memory setup` starts the server from a throwaway copy. `agent-memory install` refuses such a run, so install the CLI before you connect hooks.
- **mise:** `mise use -g pipx:roune-agent-memory`. mise's pipx backend uses uv when uv is installed.
  - With `mise activate`, `PATH` holds a versioned folder, `…/mise/installs/pipx-roune-agent-memory/<version>/bin`. After a `mise upgrade`, run `agent-memory install` again, so the hooks point at the new version.
  - Use `mise activate`, not mise's shims. mise installs through uv, with links in `…/installs/pipx-roune-agent-memory/<version>/bin`, so with `mise activate` on `PATH`, `install` accepts the command. A shim is a link to the mise binary, so `install` refuses it. (Checked against mise's pipx backend and a real wheel. A later release could let `install` accept a shim.)
- **Keep one install.** Two installs can sit side by side, for example a clone's `./scripts/install` in `~/.local/bin` and Homebrew's in `$(brew --prefix)/bin`. A plain `agent-memory` then runs whichever comes first on `PATH`, and the hooks run whichever one `agent-memory install` last pointed them at. Remove the one you don't use, such as `brew uninstall agent-memory`, then run `agent-memory install` with the one you keep. To try the other in the meantime, call it by its full path, such as `$(brew --prefix)/bin/agent-memory --version`.

`setup` does what `./scripts/setup` does in a clone, with the published image. It checks everything first and writes nothing until every check has passed:

- **Docker** is installed, `docker compose` works, and the daemon answers. Each failure prints one line that says what to install or start.
- **No newer server's files are in the folder.** If the folder's `compose.yaml` pins a newer version than the CLI, `setup` stops and says to upgrade the CLI. `--force` goes back anyway.
- **Port 8765 is free**, or held by this folder's own server. If the `agent-memory-server` compose project runs from another folder, `setup` names that folder and says to pass `--dir` with it, or to stop that project. If a clone's server answers, it says to run `docker compose down` in that clone.

Then it writes, pulls and starts:

- **The folder** is `${XDG_DATA_HOME:-~/.local/share}/agent-memory/server/`. `agent-memory setup --print-dir` prints it. `--dir <path>` picks another, and `~/.config/agent-memory/setup` remembers it, so a rerun without `--dir` finds it. `AGENT_MEMORY_DIR` moves the CLI's state, not this folder.
- **`compose.yaml`** is the copy inside the package, pinned to this CLI's image. A `compose.yaml` that `setup` didn't write is saved as `compose.yaml.<timestamp>.bak` first. Put your own settings in `.env`, next to it, such as `AGENT_MEMORY_IMAGE` or `AGENT_MEMORY_EMBEDDER`.
- **`.env`** (mode 0600) gets `AGENT_MEMORY_UID` and `AGENT_MEMORY_GID`, which make the server write `data/server` as you. Other lines stay.
- **`data/server` and `data/qdrant`** are created before Docker starts, because on Linux Docker would create them owned by root.
- **It runs** `docker compose pull` and `up -d --no-build` as the project `agent-memory-server`, so its containers stay apart from a clone's. Then it waits up to 120 seconds for `/v1/health`.
- **`~/.config/agent-memory/servers.toml`** is written when the CLI has no config: the server `default` at `http://127.0.0.1:8765`, and a `*` route to it. A config that already has this server, under any name, is left alone. A `servers.toml` that routes nothing gets this server and a `*` route. Any other config is left alone, and `setup` prints the `server add` and `route set` commands that add this server beside the others, and the `connect --url` command that would send every repo here instead.
- **It offers solo identity defaults.** On the default local server (where auth is off), if `~/.config/agent-memory/identity` is missing or incomplete, `setup` offers to save defaults (`org=personal`, `team=solo`, `person=<user>`) or edit them. You can view or change them any time with `agent-memory identity`.
- **It offers the editors.** In a terminal, it prints the detected MCP-capable editors and delegates to `agent-memory connect --editor`, which shows its exact plan and asks once before writing. `--no-input` skips both prompts.

`data/server/memories.sqlite` in that folder is the store. Back it up. `setup` never runs `docker compose down -v` and never deletes `data/`. It is safe to run again, and running it again is the upgrade step.

Manage a local server or check your setup with:

```
agent-memory setup --status            # container state and /v1/health (--name <name> for named stacks)
agent-memory setup --logs --follow     # stream server and Qdrant logs (--tail N)
agent-memory setup --stop              # stop containers with `docker compose down` (keeps data/)
agent-memory doctor                    # read-only check of servers, identity, editor hooks, MCP, and queues
```

### Several servers on one machine

`setup` runs more than one server: the default one on 8765, and named ones beside it. A named server is for memories that must stay apart, such as another client's. Each one has its own folder, compose project, `data/`, Qdrant and port:

```
agent-memory setup --name globex --port 8766
agent-memory setup --list
```

- **Name and port.** A name is lower-case letters, digits and `-`, at most 32 characters; `default` is the server without `--name`. `--port` is required the first time, and can't be 8765 or another server's port. `--port` without `--name` is refused: the default server keeps 8765.
- **Where it lives.** The folder is `${XDG_DATA_HOME:-~/.local/share}/agent-memory/server-<name>/`, or the one `--dir` names. The compose project is `agent-memory-server-<name>`. `~/.config/agent-memory/setup` records its folder and port, so a rerun needs only `--name`: `agent-memory setup --name globex`.
- **A new port.** Pass `--port` again with another number. It rewrites the folder's `.env` and restarts the server there. Every server of the CLI that named the old URL is pointed at the new one.
- **One folder per server.** Setup refuses a folder another server uses, the default server's included, because two stacks on one `data/` would share Qdrant's storage.
- **A server you no longer want:** stop it with its `down` command, then delete its folder. Its name and port are free again, and `setup --list` marks it `folder missing`.
- **The port reaches compose two ways.** It is written as `AGENT_MEMORY_PORT` in the folder's `.env`, so a `docker compose` command you run by hand there publishes the same port. Setup also passes it to every `docker compose` call, so an `AGENT_MEMORY_PORT` exported in your shell can't move a server. The default server always gets 8765.
- **It joins the CLI's servers by its name.** Setup adds it to `~/.config/agent-memory/servers.toml`, and leaves the routes to you: `agent-memory route set 'github.com/globex/*' globex`. A name the CLI already gives another URL is left alone, and setup prints the `server add` command. When a port moves, every server of the CLI that named the old URL is pointed at the new one.
- **`setup --list`** prints each server: its name, URL, whether its project runs, and its folder.
- **`--print-dir --name <name>`** prints a named server's folder.
- **Upgrades:** after you upgrade the CLI, run `agent-memory setup` and `agent-memory setup --name <name>` once for each server.
- **Logs and stop:** the closing lines give that server's commands, such as `docker compose -p agent-memory-server-globex -f <folder>/compose.yaml logs`.

The commands for logs and for stopping are printed at the end. They look like this, with your folder:

```
docker compose -p agent-memory-server -f <folder>/compose.yaml logs
docker compose -p agent-memory-server -f <folder>/compose.yaml down
```

### Files Docker can't mount

Docker has to bind-mount `data/` from the folder. Two setups can't do that with the default folder, and `setup` says so when `up` fails with a mount error:

- **Snap Docker** (Ubuntu's `snap install docker`) can't mount hidden folders under your home, and `~/.local/share` is one.
- **Docker Desktop** mounts only the folders it shares. A custom `XDG_DATA_HOME` outside its file-sharing list isn't one of them.

The fix is a folder Docker can see. It is remembered, so you pass it once:

```
agent-memory setup --dir ~/agent-memory-server
```

### Without `setup`

For your own folder layout, or to see each step, do what `setup` does by hand:

```
mkdir my-agent-memory && cd my-agent-memory
curl -fsSLO https://raw.githubusercontent.com/roune/agent-memory/v0.4.0/compose.yaml
mkdir -p data/server data/qdrant
printf 'AGENT_MEMORY_UID=%s\nAGENT_MEMORY_GID=%s\n' "$(id -u)" "$(id -g)" > .env
docker compose pull
docker compose up -d
curl -s http://127.0.0.1:8765/v1/health
agent-memory connect --url http://127.0.0.1:8765
agent-memory install
```

- **`compose.yaml` comes from the release tag** (here `v0.4.0`), so it pins the image of that release.
- **Pull before `up`.** `compose.yaml` keeps `build: .` for clones, and with `build:` set, a plain `up` tries to build a missing image instead of pulling it. There is nothing to build here.
- **Create `data/server` first, and write `.env`.** On Linux, Docker creates a missing bind folder owned by root, and the server runs as the ids in `.env` (1000:1000 without them), so it couldn't write `memories.sqlite`. `scripts/setup` does both in a clone.
- **`data/` next to `compose.yaml` is the store.** Back up `data/server/memories.sqlite`.
- **`connect` writes `~/.config/agent-memory/servers.toml`.** `scripts/setup` writes it in a clone, when the CLI has no config.
- **Don't run it beside `setup`'s server on the same port.** Both publish port 8765 unless you set `AGENT_MEMORY_PORT` (see [A second stack by hand](#a-second-stack-by-hand)). The folder is called `my-agent-memory`, not `agent-memory-server`, because compose names its project after the folder, and `agent-memory-server` is the project name `setup` uses. `setup` refuses to start when it sees that project running from another folder, and says which one. Pass `--dir` with this folder to let `setup` manage it.

To upgrade by hand, download `compose.yaml` from the new tag, then run `docker compose pull` and `docker compose up -d`. Then upgrade the CLI as the table below says.

### A second stack by hand

`agent-memory setup --name` (see [Several servers on one machine](#several-servers-on-one-machine)) does this for you. By hand, each stack is its own folder, with its own compose project, `data/` and port:

```
mkdir ~/globex-memory && cd ~/globex-memory
curl -fsSLO https://raw.githubusercontent.com/roune/agent-memory/v0.4.0/compose.yaml
mkdir -p data/server data/qdrant
printf 'AGENT_MEMORY_UID=%s\nAGENT_MEMORY_GID=%s\nAGENT_MEMORY_PORT=8766\n' "$(id -u)" "$(id -g)" > .env
docker compose -p globex-memory pull
docker compose -p globex-memory up -d
curl -s http://127.0.0.1:8766/v1/health
```

- **`AGENT_MEMORY_PORT` is in `compose.yaml` from v0.3.0.** v0.2.0's file always publishes 8765.
- **`AGENT_MEMORY_PORT`, in `.env`, is the port on this machine.** The server still listens on 8765 inside its container. Put it in `.env`, not in your shell: compose prefers a variable from the shell, which would move every stack you start from that shell, the clone's `scripts/setup` included. `agent-memory setup` passes each server's port itself.
- **The allowed hosts follow the port.** Here they are `127.0.0.1:8766` and `localhost:8766`, plus `127.0.0.1:8765`, which the image's health check sends from inside the container. If you set `AGENT_MEMORY_ALLOWED_HOSTS` yourself, keep `127.0.0.1:8765` in it.
- **`-p` names the compose project.** Without it, compose names the project after the folder, and two stacks in folders with the same name would replace each other's containers. Don't use `agent-memory-server` or `agent-memory-server-<name>`, which are `setup`'s projects.
- **The clone's `scripts/setup` manages one stack, on 8765.** Don't set `AGENT_MEMORY_PORT` in the clone's `.env`. `agent-memory setup` passes the port itself, so a line in its folders is overridden.
- **Point the CLI at both with a route.** Repos that match go to the second server, and every other repo to the first:

  ```
  agent-memory server add globex --url http://127.0.0.1:8766
  agent-memory route set 'github.com/globex/*' globex
  agent-memory connect --editor claude-code,cursor,codex
  ```

  `connect --editor` writes one entry, `agent-memory`, that runs `agent-memory mcp`, which asks the servers each repo reads. See [Connecting editors](server.md#connecting-editors).
- **A team server and a local one, side by side:** `agent-memory connect --url https://memory.acme.internal --token-stdin < token.txt` makes the team server `default`, with the `*` route. Then `agent-memory server add personal --url http://127.0.0.1:8765` and `agent-memory route set 'github.com/<you>/*' personal` keep your own repos on your laptop.
- **Each stack is upgraded on its own:** a new `compose.yaml` in its folder, then `docker compose -p <project> pull` and `up -d`.

## Upgrades

| Install | Upgrade the CLI | Then |
| --- | --- | --- |
| Homebrew (from v0.2.0) | `brew upgrade agent-memory` | `agent-memory setup` |
| PyPI with uv (from v0.2.0) | `uv tool upgrade roune-agent-memory` | `agent-memory setup` |
| PyPI with pipx | `pipx upgrade roune-agent-memory` | `agent-memory setup` |
| mise | `mise upgrade pipx:roune-agent-memory` | `agent-memory install` (it points the hooks and the `agent-memory mcp` entry at the new version), then `agent-memory setup` |
| uv from git | `uv tool upgrade roune-agent-memory` | `agent-memory setup` |
| `install.sh` (from v0.2.0) | run the install command again, which installs the latest release. `uv tool upgrade` doesn't work here: the script pins the version with `==`, and upgrade stays inside the pin | `agent-memory setup` |
| a clone | `git pull` | `./scripts/setup` |

- **`setup` is the upgrade for the server.** It rewrites `compose.yaml` for the new version, keeps `.env` and `data/`, pulls the new image and restarts. The server moves to the new image only then. Run `agent-memory setup --name <name>` too, once for each named server; `agent-memory setup --list` names them.
- **The CLI tells you when they differ.** `/v1/health` reports the server's `version`. `agent-memory setup` and `agent-memory review` compare it with the CLI's own, and print one line when they differ: `the server runs 0.2.0 and this CLI is 0.3.0: run agent-memory setup to upgrade the server`. A server whose `/v1/health` has no version is older than 0.2.0, and the line says so. A named server's line names it and its command: `the server globex runs 0.2.0 and this CLI is 0.3.0: run agent-memory setup --name globex to upgrade the server`. `capture`, `git-hook` and `sync --quiet` never ask, so the hooks stay fast and silent. `review` asks with a short timeout and says nothing when the server doesn't answer.
- **From v0.2.0: the editors and the CLI's config.**
  - v0.2.0's `connect --editor` wrote one HTTP entry per server. They keep working, because every server keeps its `/mcp`.
  - To switch, run `agent-memory connect --editor <tools>` once. It replaces them with the one [`agent-memory mcp`](server.md#connecting-editors) entry, and prints a `token revoke` line for each old entry's token.
  - Through that entry, `search` and `repos` need a v0.3.0 server, so upgrade the server first. On a team, wait until the host runs v0.3.0: against an older server only `list` and `get` work, and `agent-memory mcp` says to upgrade it.
  - The old `server` and `servers` files need nothing. The CLI reads them as before, and the first `server`, `route`, `connect` or `connect --editor` moves them into `servers.toml`.
- **From v0.3.0: the store, tokens and sign-in.** The commands here are for `setup`'s server, in its folder (`agent-memory setup --print-dir`). For a named server, use `-p agent-memory-server-<name>`, in the folder `agent-memory setup --print-dir --name <name>` prints. On a team host, use `-f compose.team.yaml` in place of `-p agent-memory-server`. In a clone, leave out `-p agent-memory-server` and `--no-build`.
  - **Copy the store first.** Stop the server, which leaves the file whole, then copy it:

    ```
    docker compose -p agent-memory-server stop server
    cp -p data/server/memories.sqlite data/server/memories-0.3.0.sqlite
    ```

    Then upgrade as usual. `setup` starts the server again. On a team host, download `compose.team.yaml` from the `v0.4.0` tag, then run `pull` and `up -d`.
  - **Schema 5.** The first time v0.4.0 starts, it moves the file to schema 5. It builds the keyword index that hybrid search uses from every row, and it gives each token an end date, a resource, a source and a last-used time.
  - **Tokens.** Every token that exists already keeps working with no end date, so no one needs a new one. Hand-made ones become `manual`, and the read tokens that `connect --editor` minted from them become `child`.
  - **No way back on the same file.** A v0.3.0 server would open it without a word, but it would accept tokens past their end date, and its writes would leave the keyword index behind. Qdrant holds v0.4.0's chunks by then, too. To go back:
    1. Stop the server, and put the copy back as `data/server/memories.sqlite`. Memories written since the upgrade aren't in it.
    2. Go back to the v0.3.0 image. With `setup`, install the v0.3.0 CLI (with uv, `uv tool install roune-agent-memory==0.3.0`), then run `agent-memory setup --force`: without `--force`, v0.3.0 refuses a folder that runs a newer server. On a team host or a stack you set up by hand, download the compose file from the `v0.3.0` tag again.
    3. Rebuild Qdrant from the rows, as in [If Qdrant won't start after an upgrade](#if-qdrant-wont-start-after-an-upgrade).
  - **Chunks.** Memories embedded before the upgrade stay one chunk each. To split those over 1,500 characters, embed them all again once (see [`reindex`](server.md#commands)):

    ```
    docker compose -p agent-memory-server stop server
    docker compose -p agent-memory-server run --rm --no-build -T server agent-memory-server reindex --rebuild
    docker compose -p agent-memory-server up -d --no-build
    ```

  - **Sign-in** stays off until a team host turns it on: see [Sign-in with the organization's provider](#sign-in-with-the-organizations-provider). `connect --sign-in`, `login` and `setup-token` need a v0.4.0 server with sign-in on. Against an older server, they say it has no sign-in and to ask its owner for a token.
- **A server you started another way** (the manual steps, a team host) is upgraded the way you started it.
- **The hooks keep working.** They run the command as it was called, which Homebrew's `$(brew --prefix)/bin` and uv's and pipx's bin links keep across an upgrade; mise is the exception (see [mise](#other-ways-to-install-the-cli)). See [Git hooks in a folder Cursor manages](#git-hooks-in-a-folder-cursor-manages).

### If Qdrant won't start after an upgrade

Qdrant may not read storage written more than one minor version back, which a CLI that skipped releases can cause. `memories.sqlite` is the source of truth and Qdrant is derived from it, so rebuild Qdrant's storage from the rows. In the server folder (`agent-memory setup --print-dir`):

```
docker compose -p agent-memory-server stop
mv data/qdrant data/qdrant.old
mkdir data/qdrant
docker compose -p agent-memory-server run --rm --no-build -T server agent-memory-server reindex --rebuild
docker compose -p agent-memory-server up -d --no-build
```

`--rebuild` matters. `memories.sqlite` still records every row as embedded, so a plain `reindex` would embed nothing, find an empty collection, and stop with an error. `--rebuild` drops the collection, forgets what it held, and embeds every memory again. `reindex` takes the server's lock, which is why the server is stopped first (see [server.md](server.md#embedding)). Delete `data/qdrant.old` once the server answers. In a clone, leave out `-p agent-memory-server` and `--no-build`.

### Why auth is off here, and when it must not be

`compose.yaml` sets `AGENT_MEMORY_AUTH=off`. Two things make that safe on a laptop:

- It publishes the port on `127.0.0.1` only (`127.0.0.1:8765:8765`, or another host port with `AGENT_MEMORY_PORT`), so no other machine can connect.
- The server's [browser rules](server.md#browser-rules) keep web pages on this machine out. A `Host` it doesn't know gets a 421, an `Origin` gets a 403, and a POST must be JSON.

The server can't see how Docker publishes its port. If you change that mapping to `8765:8765` or `0.0.0.0`, anyone on the network can write memories as anyone. A server other machines reach is a team server, with `compose.team.yaml`.

Auth off doesn't stop a process that runs as you, such as an agent with a shell. Nothing here claims to. See the caveat in [server-plan.md](server-plan.md#agent-memory-connect).

## A team server

One host runs the server with auth on, behind a reverse proxy that adds HTTPS. Each person gets a token, and each laptop connects with it.

### On the server host

```
mkdir agent-memory-server && cd agent-memory-server
curl -fsSLO https://raw.githubusercontent.com/roune/agent-memory/v0.4.0/compose.team.yaml
mkdir -p data/server data/qdrant
cat > .env <<EOF
AGENT_MEMORY_ALLOWED_HOSTS=memory.acme.internal
AGENT_MEMORY_UID=$(id -u)
AGENT_MEMORY_GID=$(id -g)
EOF
docker compose -f compose.team.yaml pull
docker compose -f compose.team.yaml up -d
```

- **Auth is on**, because `compose.team.yaml` doesn't set `AGENT_MEMORY_AUTH`. Every route but `/v1/health` needs a bearer token.
- **`AGENT_MEMORY_ALLOWED_HOSTS`** is required. It holds the host names people use, comma-separated, as the proxy passes them on in `Host`: `memory.acme.internal`, with no port for HTTPS on 443. The file adds `127.0.0.1:8765` in front, which the image's health check sends. A `Host` that isn't listed gets a 421.
- **The port is published on `127.0.0.1:8765`**, for a proxy on the same host. To publish on another address, set `AGENT_MEMORY_BIND`. Do that only behind TLS, because every request carries a token. `AGENT_MEMORY_PORT` moves the port on the host, for example for a second team server on the same machine. The proxy then forwards to that port.
- **Qdrant has no published port.** `AGENT_MEMORY_QDRANT_API_KEY`, `AGENT_MEMORY_EMBEDDER` and `AGENT_MEMORY_EMBED_MODEL` work as in [server.md](server.md#settings).

The proxy keeps the original `Host` and forwards to `127.0.0.1:8765`. With Caddy, which gets a certificate on its own:

```
memory.acme.internal {
    reverse_proxy 127.0.0.1:8765
}
```

TLS inside the server is out of scope ([server-plan.md](server-plan.md#out-of-this-plan)).

### Tokens

Mint one token per person on the host. It is shown once:

```
docker compose -f compose.team.yaml exec server agent-memory-server token create \
  --person miguel --org acme --team platform --scopes read,write --label laptop
docker compose -f compose.team.yaml exec server agent-memory-server token list
docker compose -f compose.team.yaml exec server agent-memory-server token revoke t_1a2b3c4d5e6f
```

Send the token to its person by a private channel. `migrate` needs a separate admin token; see [server.md](server.md#auth-and-tokens).

### Sign-in with the organization's provider

Instead of an admin minting each token, people can sign in with the organization's own Google Workspace or Okta, through the browser. Hand-made tokens keep working beside it. Nothing in the image belongs to anyone else's provider: you register your own app, and its secret stays on this host. [server.md](server.md#sign-in) has the details.

Sign-in starts in v0.4.0, and needs that release's image and its `compose.team.yaml`. v0.3.0 has neither, and ignores the settings below without a word. On a host that runs an older release, download `compose.team.yaml` again from the `v0.4.0` tag, and set `AGENT_MEMORY_IMAGE` in `.env` if you pin the image. First read [From v0.3.0](#upgrades) in Upgrades.

1. **Register an app** with the provider, as in [Sign-in with Google](#sign-in-with-google) or [Sign-in with Okta](#sign-in-with-okta). Its redirect URI is the server's public URL followed by `/oauth/callback`, such as `https://memory.acme.internal/oauth/callback`.
2. **Save its client secret** in a file next to `compose.team.yaml`, owned by the user in `AGENT_MEMORY_UID`. Paste the secret, then press Ctrl-D, so it stays out of the shell's history:

   ```
   (umask 077 && cat > oidc_client_secret)
   ```

   Keep it out of git. To change the secret later, write the new one into the same file, then run `docker compose -f compose.team.yaml up -d --force-recreate server`. Compose mounts the file, so an editor that saves a new file in its place, or `mv`, leaves the running container reading the old one until it is created again.

3. **Add the settings to `.env`**, then start the server again:

   ```
   AGENT_MEMORY_PUBLIC_URL=https://memory.acme.internal
   AGENT_MEMORY_OIDC_ISSUER=https://accounts.google.com
   AGENT_MEMORY_OIDC_CLIENT_ID=1234567890-abc.apps.googleusercontent.com
   AGENT_MEMORY_OIDC_CLIENT_SECRET_PATH=./oidc_client_secret
   ```

   ```
   docker compose -f compose.team.yaml up -d
   ```

   - `AGENT_MEMORY_PUBLIC_URL` is the https address people use, with no path. Its host joins the allowed hosts.
   - `AGENT_MEMORY_OIDC_CLIENT_SECRET_PATH` is the file's path on this host, never the secret. Compose mounts it as a secret at `/run/secrets/oidc_client_secret`, and the server reads it from there. Without it, the secret is `/dev/null`, which a server without sign-in never reads.
   - Check that sign-in is on: `curl -s -H 'Host: memory.acme.internal' http://127.0.0.1:8765/v1/health` shows `"signin": true`.
   - If a setting is missing or malformed, the server doesn't start, and `docker compose -f compose.team.yaml logs server` names the problem. A wrong issuer host, client ID or secret shows only at the first sign-in, as the provider's refusal.
   - `/run/secrets/oidc_client_secret is empty` in the log means `AGENT_MEMORY_OIDC_CLIENT_SECRET_PATH` is missing from `.env`. `Permission denied` means the file isn't owned by `AGENT_MEMORY_UID`, for example because it was made with sudo: check with `ls -l oidc_client_secret`, and fix it with `sudo chown "$(id -u):$(id -g)" oidc_client_secret`.
4. **Add the first owner** on the host, before anyone signs in. Their first sign-in completes it, and their org becomes the server's:

   ```
   docker compose -f compose.team.yaml exec server agent-memory-server owner add \
     --email miguel@acme.com --person miguel --org acme --team platform
   ```

5. **Choose who gets in.** The first owner opens `https://memory.acme.internal/admin`, signs in, and goes to the panel's Sign-in page. By default only the owners get in. Invite people on the Members page, or choose Automatic and list the domains, and set the default role, team and lifetime. See [server.md](server.md#sign-in-settings). The same settings can be changed on the host, which is the way back in if one of them keeps everyone out:

   ```
   docker compose -f compose.team.yaml exec server agent-memory-server signin show
   docker compose -f compose.team.yaml exec server agent-memory-server signin set groups_claim ''
   ```
6. **Sign in from each laptop**, with `agent-memory connect --url https://memory.acme.internal --sign-in` (see [On each laptop](#on-each-laptop)). Later, `agent-memory login` renews the token.

**How long a token lasts.** The default lifetime is 30 days, and an owner changes it on the Sign-in page. Each person can choose another with `--lifetime`, up to `never`. There is no maximum, so a token may never end. Removing someone in the panel is how their access ends: it revokes every token and session they hold at once. Removing them in Google or Okta only stops their next sign-in. The panel's Tokens page shows each token's age and last use.

### Sign-in with Google

For a Google Workspace organization, in the [Google Cloud console](https://console.cloud.google.com/), in a project the organization owns:

1. Under **Google Auth Platform** (**OAuth consent screen** in older consoles), set the audience to **Internal**, so only the Workspace's own accounts can sign in.
2. Under **Clients**, create an OAuth client of type **Web application**. Add the redirect URI, `https://memory.acme.internal/oauth/callback`, under **Authorized redirect URIs**. It needs no JavaScript origins.
3. Copy the client ID into `AGENT_MEMORY_OIDC_CLIENT_ID`, and the client secret into `oidc_client_secret`.

The issuer is `https://accounts.google.com`. The server asks for `openid email profile`, which need no review by Google. Google sends no groups, so roles and teams are set on the Members page. On the Sign-in page, set the domains to the Workspace's: for Google the server checks the `hd` claim, which only a Workspace account carries.

### Sign-in with Okta

In the Okta Admin Console:

1. Go to **Applications**, then **Create App Integration**. Choose **OIDC - OpenID Connect**, then **Web Application**.
2. Keep the **Authorization Code** grant. Set the **Sign-in redirect URI** to `https://memory.acme.internal/oauth/callback`, and leave the sign-out redirect empty.
3. Under **Assignments**, give it the people or groups who may use agent-memory.
4. Copy the client ID into `AGENT_MEMORY_OIDC_CLIENT_ID`, and the client secret into `oidc_client_secret`.

The issuer is the organization's Okta URL, such as `https://acme.okta.com`, which is Okta's org authorization server. A custom authorization server's issuer, such as `https://acme.okta.com/oauth2/default`, works as well, but its groups are set up differently (below), and any custom server other than `default` needs an access policy with a rule that covers this app. Either way the issuer must match the `issuer` in its discovery document exactly. The server asks for `openid email profile`. Choose the issuer before people sign in: each member is bound to the issuer they first signed in with, so changing it later means a `member rebind` for everyone.

To set roles and teams from Okta groups:

- **With the org authorization server,** open the app's **Sign On** tab. Under **OpenID Connect ID Token**, set a **Groups claim filter** named `groups`, such as "Starts with" `agent-memory-`.
- **With a custom authorization server,** the Sign On tab's filter does nothing. Go to **Security**, then **API**, then **Authorization Servers**, open the server, and add a claim on the **Claims** tab: name `groups`, token type **ID Token**, value type **Groups**, a filter such as "Starts with" `agent-memory-`, included in **Any scope**.

Then, on the panel's Sign-in page, set the groups claim to `groups`, and map each group to a role, a team or both. With a groups claim set, the server also asks for the `groups` scope when the provider's discovery document lists it, as the org authorization server's does.

### Okta zero-touch (Cross App Access)

With Okta's Cross App Access, an app your people already sign in to through Okta, such as an agent platform, can read agent-memory for them without a browser sign-in or a consent page. Okta signs an identity assertion (an ID-JAG) for the person and the app, and the app trades it with agent-memory for a one-hour read token for `/mcp`. See [server.md](server.md#okta-zero-touch) for every check.

Okta describes Cross App Access as early access, so check that your Okta organization has it first. This was built against the draft specification and the MCP SDK, and hasn't been tried with a real Okta organization yet.

The ID-JAGs' issuer must be the sign-in issuer. If Okta signs them with its org authorization server (`https://acme.okta.com`), sign-in must use that issuer too, not a custom authorization server such as `https://acme.okta.com/oauth2/default`. Check the `iss` of a real ID-JAG before people sign in: changing the sign-in issuer later means a `member rebind` for every member. Then:

1. **Sign-in with Okta** works already, as above, and each person who will use the app has signed in to agent-memory once in the browser. That first sign-in binds their Okta account to their membership.
2. **Register the app** on the host as a confidential client. Use the client ID Okta will name in its ID-JAGs:

   ```
   docker compose -f compose.team.yaml exec server agent-memory-server client add \
     --name "Agent Platform" --redirect-uri https://agents.acme.internal/callback --confidential --client-id agent-platform
   ```

   Give the app the client ID and the secret it prints, which is shown once.
3. **In Okta**, connect the app to the agent-memory app for Cross App Access. Its ID-JAGs must name agent-memory's public URL as `aud` and `<public URL>/mcp` as `resource`.
4. **Turn it on**, with the same issuer as sign-in, in `.env`, then start the server again:

   ```
   AGENT_MEMORY_EMA_ISSUER=https://acme.okta.com
   ```

The app gets no refresh token; it asks Okta for a new ID-JAG each hour. Blocking it on the panel's Clients page ends its tokens, and removing a person in the panel ends theirs. Signing a person out everywhere doesn't stop the app: its next ID-JAG gets a new token. Remove them, block the app, or unassign them in Okta instead.

### On each laptop

```
uv tool install roune-agent-memory   # from v0.2.0; before that, from git
agent-memory connect --url https://memory.acme.internal --sign-in     # with sign-in on
agent-memory connect --url https://memory.acme.internal --token-stdin < token.txt   # or a token an admin made
agent-memory install
agent-memory connect --editor claude-code,cursor,codex
```

With sign-in on, `--sign-in` opens the browser at the organization's sign-in and saves the token it gives; `--lifetime 30d` chooses how long it lasts, and `--no-browser` prints an address and asks for a code, for a machine without a browser. `agent-memory login` renews it, and `review`, `sync` and `server list` say so a week before it ends. For CI, `agent-memory setup-token <url>` prints a one-year token and saves nothing. See [server.md](server.md#signing-in-login-logout-and-setup-token).

`connect --editor` writes one `agent-memory mcp` entry per editor and saves a read-only token for each server in `read-tokens.json`, so neither an editor file nor the process it starts holds the write token. With sign-in on, an editor can instead connect straight to the server's `/mcp` and sign in by itself; [server.md](server.md#editors-checked-by-hand) says how for Claude Code and the Cursor CLI.

## Windows (WSL 2)

agent-memory doesn't run on native Windows. The CLI exits with a pointer to this section. Use WSL 2, where everything below works as it does on Linux.

- **Install the CLI inside WSL**, in a WSL shell: `uv tool install roune-agent-memory` (from v0.2.0). The Windows `PATH` isn't enough, because the CLI is a Linux program.
- **Docker** comes from Docker Desktop with its WSL integration turned on for your distribution, or from Docker Engine installed inside WSL. Run `docker compose` from the WSL shell too, so `data/` sits on the WSL filesystem.
- **The editors have to run in WSL too.** That means Claude Code or Codex in a WSL shell, or Cursor or VS Code attached to WSL. A hook in the Windows-side `%USERPROFILE%\.cursor` can't run a CLI that lives in WSL, so don't point Windows-side editors at it.

## Releasing

Only the repository owner does these steps. Pushing a tag is the release.

**One-time setup for PyPI**, before the first tag that should reach it (v0.2.0). The workflow stores no token. It uses trusted publishing:

- On pypi.org, under Your account → Publishing, add a *pending publisher*: project `roune-agent-memory`, owner `roune`, repository `agent-memory`, workflow `release.yml`, environment `pypi`. It doesn't reserve the name until the first upload, so register it early, which also makes PyPI check the name now.
- In the repository's Settings → Environments, create an environment called `pypi`. Add a required reviewer if you want a pause before every upload.

**One-time setup for Homebrew**, before the first tag that should open a tap PR. Without it, the `homebrew` job does nothing:

- On GitHub, under Settings → Developer settings → Fine-grained tokens, make a token with access to `roune/homebrew-tap` only, and two repository permissions: Contents, read and write, and Pull requests, read and write.
- Store it in this repository (`roune/agent-memory`) as the Actions secret `HOMEBREW_TAP_TOKEN`: Settings → Secrets and variables → Actions. A PR opened with the workflow's own `GITHUB_TOKEN` couldn't reach the tap, and wouldn't run the tap's tests.
- When it expires, make a new one and replace the secret.

1. **Choose the version.** Set it in `pyproject.toml` (`version`), and in the `image:` line of both `compose.yaml` and `compose.team.yaml`. The copy of `compose.yaml` at `scripts/agent_memory_assets/compose.yaml`, which the wheel carries for `agent-memory setup`, must be byte-for-byte the same, so copy it after you edit the root file. Run `uv lock` and `scripts/release-check v<version>`. CI runs the same check on every PR, so a version bump that misses one of these files, or a packaged copy that differs, fails there.
2. **Merge** to `main`.
3. **Tag the merge commit and push the tag:**

   ```
   git tag v0.1.0 <merge sha>
   git push origin v0.1.0
   ```

4. **Watch the `release` workflow** (`.github/workflows/release.yml`):
   - `check` runs `scripts/release-check` on the tag.
   - `publish` builds `linux/amd64` and `linux/arm64` and pushes `ghcr.io/roune/agent-memory-server:<version>`.
   - `verify` pulls that tag on an amd64 runner and an arm64 runner, and runs `scripts/image-health`. That checks `/v1/health` with auth on, that `/v1/whoami` needs a token, the architecture, and the version label.
   - `build` runs `uv build` and keeps `dist/` as an artifact.
   - `pypi` runs after `verify`, so a release whose image failed never reaches PyPI. It uploads the wheel and the sdist from `build`. An upload can't be taken back: a version can be yanked, never uploaded twice.
   - `homebrew` runs after `pypi`. It waits up to 10 minutes for the sdist to show in PyPI's JSON API, then renders `packaging/homebrew/agent-memory.rb` with that sdist's URL and sha256 through `scripts/homebrew-formula --pypi-json`. If the tap's `main` has that url and sha256 already, it stops there. Otherwise it pushes `Formula/agent-memory.rb` to the branch `agent-memory-<version>` on `roune/homebrew-tap`, as `github-actions[bot]`, and opens a PR there. It skips a prerelease, and does nothing when `HOMEBREW_TAP_TOKEN` is unset.
   - `github-release` runs after `pypi`, and is the only job with `contents: write`. It fills the version into a copy of `scripts/install.sh`, then runs `gh release create` for the tag with `--verify-tag` and generated notes, and attaches that `install.sh`, `compose.yaml` and `compose.team.yaml`.
5. **Make the package public, once.** GHCR creates the package as private on its first push. The no-clone and team setups pull without logging in, so they fail until it is public.
   - Go to github.com/roune → Packages → `agent-memory-server` → Package settings → Danger Zone → Change visibility → Public.
   - The image's `org.opencontainers.image.source` label links the package to this repo, so the workflow's token can push later versions.
   - Later releases keep the visibility.
6. **Check it as a stranger would**, logged out of `ghcr.io`:

   ```
   docker logout ghcr.io
   docker pull ghcr.io/roune/agent-memory-server:0.1.0
   scripts/image-health ghcr.io/roune/agent-memory-server:0.1.0
   ```

7. **The GitHub release is automatic.** `github-release` creates it, so `releases/latest/download/install.sh` points at the new version. Edit the generated notes on GitHub if they need a word. If the job fails after PyPI took the upload, run its steps by hand: fill the version into a copy of `scripts/install.sh`, then `gh release create v<version> --verify-tag --generate-notes install.sh compose.yaml compose.team.yaml`. If the release exists already, from a partly failed run, attach the files again with `gh release upload --clobber v<version> install.sh compose.yaml compose.team.yaml`. A tag whose version has a letter (`0.3.0rc1`) is marked a prerelease, so `releases/latest` skips it.
8. **Publish the bottles.** When the tap PR's tests are green, run the command its body gives:

   ```
   gh workflow run publish.yml --repo roune/homebrew-tap -f pull_request=<N>
   ```

   That runs `brew pr-pull`, which adds the bottles and pushes the formula to the tap's `main`. The formula reaches `brew install roune/tap/agent-memory` only then: for v0.2.0 the tap has no formula before it, and for later releases people get the previous version until then. `pr-pull` closes the PR and leaves its branch, `agent-memory-<version>`, which you can delete afterwards.

   If the `homebrew` job failed, or the secret wasn't set, open the PR by hand. Render the formula from a checkout of the release tag, so the template is the release's own, with the sdist's hashed URL and sha256 from PyPI's JSON. Then, in a clone of `roune/homebrew-tap`:

   ```
   git -C <agent-memory clone> switch --detach v<version>
   curl -fsSL https://pypi.org/pypi/roune-agent-memory/<version>/json -o /tmp/pypi.json
   git switch -c agent-memory-<version>
   <agent-memory clone>/scripts/homebrew-formula --pypi-json /tmp/pypi.json --version <version> --out Formula/agent-memory.rb
   git add Formula/agent-memory.rb
   git commit -m "agent-memory <version>"
   git push -u origin agent-memory-<version>
   gh pr create --repo roune/homebrew-tap --fill
   ```

A tag-only workflow can't run in a PR. So on every PR, `test.yml`'s `release-image` job runs the same build for both platforms. It pushes to a registry on the runner instead of GHCR, then pulls each platform and runs `scripts/image-health` on it. It also runs the no-clone `compose.yaml` steps and `compose.team.yaml` against that image. Last, it installs the built wheel and runs `agent-memory setup` twice against that image, with a temporary `HOME`: it checks `/v1/health`, the CLI's `servers.toml`, and that a memory written before the second run is still there after it. The steps a PR can't cover are the push to GHCR, the native arm64 runner, and the package's visibility.

The same goes for Homebrew: `test.yml`'s `homebrew` job, on macOS, renders the formula with a `file://` URL to an sdist built from the PR, installs it from source in a local tap, runs `brew test` and `brew audit --strict --new`, and checks that `agent-memory install` points the hooks at `$(brew --prefix)/bin/agent-memory`. The URL is `file://`, so that audit runs without `--online`. The tap's own tests, `brew test-bot`, build the formula from PyPI's URL on the PR the release opens.

# CLI refactor plan: breaking up `agent_memory.py`

Status: drafted on 4 December 2026 in the `cli-refactor` worktree (branched from `main`). Merged in #57 the same day, and v0.4.0 ships it.

`scripts/agent_memory.py` has grown to 4,727 lines and mixes ~15 responsibilities: filesystem/git plumbing, `.agent-memory.toml` parsing, server delivery and outbox coordination, inbox discovery and filtering, git history and GitHub PR grouping, session capture, approval rules, the review page's view-model, HTML renderer and HTTP server, git and editor hook installers, CLI server/route/connect/list/sync commands, and `argparse` dispatch.

Meanwhile, the server side (`scripts/agent_memory_server/`) is already structured as a clean 12-module package, and 13 CLI/shared helpers (`editors.py`, `local_state.py`, `mcp_local.py`, `memory_migrate.py`, `memory_rules.py`, `memory_store.py`, `outbox.py`, `server_client.py`, `server_setup.py`, `store_core.py`, etc.) already live in separate modules. This plan brings the CLI up to the same standard by turning `agent_memory` into a layered, stdlib-only package under `scripts/agent_memory/`.

## What is wrong today

- **One 4,727-line monolith.** Navigating, reviewing, and testing any one subsystem (review UI, git hooks, capture, routing) requires scrolling through unrelated code in the same file.
- **Import-time and process-global state.** `HOME = Path.home()` is frozen once at import time (`test_cutover.py` documents this explicitly), `_warned_legacy` is mutable module-global state, and tests have to reload `agent_memory.py` via `importlib.util.spec_from_file_location` or patch globals (`HOME`, `PAGE_TIMEOUT`, `BIN`, `run`).
- **Bidirectional internal coupling.** Inside `agent_memory.py`, concerns cross-call in both directions:
  - `git_hook` / `git_bundle` ↔ `land` / `build_land_groups` / `commit_records`
  - `review` rendering → `describe_caller` (in the `connect` section)
  - `install` → `move_state` (in the `main` section)
  - `git_hooks` (`write_git_hooks`) ↔ `editor_hooks` (`hook_bin`, `_first_word`)
- **Scattered harness logic.** Adding a new coding-agent harness requires editing 6+ places (`present_tools`, `resolve_transcript`, `write_cursor`/`write_claude`/`write_codex`/`write_pi`, `hooked_commands`, `uninstall`, `TOOL_NAMES`, `TOOL_ICONS`).

## What stays locked

- **Zero new CLI dependencies.** `pyproject.toml` keeps `dependencies = []`. Everything under `scripts/agent_memory/` uses the Python 3.11+ standard library only (plus existing local modules and `agent_memory_assets`).
- **No behavior changes.** Every CLI command, flag, exit code, output format, HTTP route, HTML form field, and file format stays identical.
- **Same test commands.** `python3 -m unittest discover -s scripts -p 'test_*.py'` and `scripts/test-server` both stay green at every phase.
- **Same `scripts/` package-dir.** `pyproject.toml` keeps `package-dir = { "" = "scripts" }`, mirroring `agent_memory_server` and `agent_memory_assets`.
- **Entry points and old-clone compatibility.**
  - `agent-memory = "agent_memory:main"` stays unchanged in `pyproject.toml`.
  - `bin/agent-memory` invokes `python3 -m agent_memory "$@"` with `PYTHONPATH="$root/scripts${PYTHONPATH:+:$PYTHONPATH}"`.
  - `scripts/install` and `local_state.is_clone()` recognise both the legacy single-file clone (`scripts/agent_memory.py`) and the new package layout (`scripts/agent_memory/__init__.py`).
- **Sibling `scripts/*.py` modules stay in place for now.** Existing extracted modules (`editors.py`, `local_state.py`, `outbox.py`, `server_client.py`, `server_setup.py`, `mcp_local.py`, `memory_migrate.py`, `memory_rules.py`, `memory_store.py`, `store_core.py`) are not moved in this refactor, keeping the diff focused on breaking up `agent_memory.py`.

## Target package layout

```text
scripts/agent_memory/
├── __init__.py          # Public entrypoint main() and package docstring
├── __main__.py          # Enables `python3 -m agent_memory` and `python3 scripts/agent_memory`
├── runtime.py           # Paths (store_root, inbox_root, home), JSON/log I/O, git/run, version, hook_bin, move_state
├── repo.py              # git_root, .agent-memory.toml policy, RepoConfig, normalize_remote_url, Identity, parse_since
├── delivery.py          # Refused, server_for/client_for, deliver, spawn_sync, sync_first, settled_commits, reject_bundle
├── inbox.py             # session_dir, bundles, find_bundle, default_branch, candidate_commits, offered, keep, drop
├── git_history.py       # Commit cleaning, GhMergedPrs, commit_records, build_land_groups, draft text, git_bundle, git_summary
├── session_capture.py   # claude_slug, resolve_transcript, transcript/session times, maybe_auto_approve_session, capture
├── approval.py          # note, AlreadySettled, commits_for_change, recheck_git_bundle, approved_request, check_supersedes, approve
├── review_ui/
│   ├── __init__.py
│   ├── view.py          # page_status, server_view, server_who, bundle_home, send_to_choices, identity_summary
│   ├── render.py        # Pure HTML rendering: PAGE, bar, chips, notices, failed, render_page, assets
│   ├── bundle.py        # One bundle's card: header, source, note, Kind and Domain, Filed under, footer (review-ui-plan R2)
│   └── server.py        # ReviewHandler, ThreadingHTTPServer, review_state_path, review_alive, warn_server_version, review()
├── hooks/
│   ├── __init__.py
│   ├── git.py           # git_hooks_dir, Cursor-folder safety, write/remove/repoint git hooks, hook records
│   └── editors.py       # HarnessSpec registry (cursor/claude/codex/pi), write_*, hooked_commands, install, uninstall, config_cmd
├── commands/
│   ├── __init__.py
│   ├── land.py          # git_hook(), file_hook_group(), land()
│   ├── routing.py       # list_memories, flush_cmd, sync_cmd, resolve_failed, connect_*, server_*, route_*
│   └── misc.py          # mcp_cmd, setup_cmd, migrate_cmd, connect_found_editors
└── cli.py               # build_parser(), VersionAction, move_old_state(), main()
```

## Layer rules (enforced by test)

Every import between modules inside `agent_memory` must strictly flow downward (or stay within the same subpackage where explicitly allowed). No cycles, no upward imports:

| Layer | Modules | May import from |
|---|---|---|
| **0 — Primitives** | `memory_rules`, `local_state`, `agent_memory_assets` | stdlib only |
| **1 — Runtime & Repo** | `agent_memory.runtime`, `agent_memory.repo` | Layer 0, sibling infra (`server_client`, `outbox`, `editors`, etc.), `runtime` (for `repo`) |
| **2 — Delivery & Storage** | `agent_memory.delivery`, `agent_memory.inbox` | Layers 0–1 |
| **3 — Domain Logic** | `agent_memory.git_history`, `agent_memory.session_capture`, `agent_memory.approval`, `agent_memory.hooks.git`, `agent_memory.hooks.editors` | Layers 0–2 (and `session_capture` → `git_history`, `approval`; `approval` → `git_history`; `hooks.editors` → `hooks.git`) |
| **4 — Surfaces & CLI** | `agent_memory.review_ui.view`, `agent_memory.review_ui.bundle`, `agent_memory.review_ui.render`, `agent_memory.review_ui.server`, `agent_memory.commands.*`, `agent_memory.cli` | Layers 0–3 (`review_ui.bundle` → `review_ui.view`; `review_ui.render` → `review_ui.bundle`, `review_ui.view`; `review_ui.server` → `review_ui.view`, `review_ui.render`; `cli` → `commands.*`, `hooks.*`, `review_ui.server`, Layer 2–3) |

`scripts/test_architecture.py` parses the AST of every `.py` file under `scripts/agent_memory/` and asserts that:
1. No circular imports exist.
2. No module imports from a higher layer or a forbidden sibling.
3. No module under `scripts/agent_memory/` imports third-party packages (stdlib + repo modules only).

## State and boundary cleanups

- **Dynamic `home()` instead of import-time `HOME`.** `runtime.home()` returns `Path.home()` dynamically (while still supporting `runtime.HOME` if explicitly set to a non-`None` override in tests). Changing `os.environ["HOME"]` takes effect immediately without reloading modules.
- **Resettable warning state.** `delivery._warned_legacy` is managed via explicit helpers (`warn_legacy`, `reset_legacy_warnings`) rather than scattered globals.
- **Typed boundary dataclasses (stdlib `dataclasses`).** Introduce lightweight `@dataclass(frozen=True)` structures (`RepoConfig`, `Identity`, `HarnessSpec`) where they improve clarity without breaking existing dict-based callers.
- **Harness registry.** Consolidate Cursor, Claude Code, Codex, and Pi metadata (name, display label, icon key, detection paths, hook writer, uninstall cleaner, transcript resolver) into a `HARNESSES` registry in `hooks/editors.py` so adding a new editor happens in one place.

## Phased execution plan

Each phase is one focused commit (or PR) that leaves the full test suite green:

| Phase | Scope | Verification |
|---|---|---|
| **P0** | Add `docs/cli-refactor-plan.md`. | Plan reviewed and committed. |
| **P1** | Package flip: move `scripts/agent_memory.py` → `scripts/agent_memory/_monolith.py`, add `__init__.py` (re-exporting public symbols) and `__main__.py`, update `pyproject.toml`, `bin/agent-memory`, `scripts/install`, `scripts/local_state.py`, `.github/workflows/test.yml`, `scripts/test_packaging.py`, and test runners that pointed at `scripts/agent_memory.py`. | Full stdlib + `scripts/test-server` suite green; wheel/sdist packaging tests pass. |
| **P2** | Extract `runtime.py`, `repo.py`, `delivery.py` (with dynamic `home()`). | Full suite green. |
| **P3** | Extract `inbox.py`, `git_history.py`, `capture.py`, `approve.py`. | Full suite green. |
| **P4** | Extract `hooks/git.py` and `hooks/editors.py` (with `HarnessSpec` registry). | Full suite green. |
| **P5** | Extract `review_ui/view.py`, `review_ui/render.py`, `review_ui/server.py`. | Full suite green, including `test_cutover.py` and `test_version_warning.py`. |
| **P6** | Extract `commands/land.py`, `commands/routing.py`, `commands/misc.py`, and `cli.py`; delete `_monolith.py`; trim `__init__.py` to clean public facade; add `scripts/test_architecture.py` enforcing the layer DAG and stdlib-only invariant; update `test_packaging.py` to check all subpackages. | Full suite (`unittest` + `scripts/test-server`), `scripts/release-check`, and `uv build` wheel inspection all pass. |

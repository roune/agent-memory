"""Thin CLI command adapters for identity, mcp, setup, and migrate.

Layer 4 of the agent_memory package: delegates to mcp_local, server_setup, and
memory_migrate while keeping hooks fast by lazily importing heavy modules.
"""

import io
import json
import shlex
import sys

import editors
import memory_migrate
import memory_store
import server_client

from agent_memory import repo, runtime
from agent_memory.commands import routing
from agent_memory.hooks import editors as editor_hooks


def _is_lasting_install():
    try:
        runtime.hook_bin()
        return True
    except SystemExit:
        return False


def _editor_mcp_connected(tool):
    try:
        entries = editors.current_entries(tool, runtime.home())
    except (editors.EditorError, OSError):
        return False
    return editors.DEFAULT_NAME in entries


def identity_cmd(args):
    """Show or update ~/.config/agent-memory/identity for local (auth-off) servers."""
    current = repo.read_identity()
    path = repo.identity_path()
    updating = any(
        getattr(args, field, None) is not None for field in ("org", "team", "person")
    )
    if not updating:
        complete = all(current.values())
        if getattr(args, "json_out", False):
            print(json.dumps({"path": str(path), "complete": complete, **current}, indent=2))
            return 0
        print(f"Identity file: {path}")
        for field in ("org", "team", "person"):
            print(f"  {field}: {current[field] or '(not set)'}")
        if not complete:
            s = repo.suggest_identity()
            print(
                "Set it with: "
                f"agent-memory identity --org {shlex.quote(current['org'] or s['org'])} "
                f"--team {shlex.quote(current['team'] or s['team'])} "
                f"--person {shlex.quote(current['person'] or s['person'])}"
            )
        return 0

    org = args.org if args.org is not None else current["org"]
    team = args.team if args.team is not None else current["team"]
    person = args.person if args.person is not None else current["person"]
    try:
        written = repo.write_identity(org, team, person)
    except (ValueError, OSError) as error:
        raise SystemExit(str(error)) from None
    saved = repo.read_identity()
    if getattr(args, "json_out", False):
        print(json.dumps({"path": str(written), "complete": True, **saved}, indent=2))
    else:
        print(f"Wrote {written} (org={saved['org']}, team={saved['team']}, person={saved['person']}).")
    return 0


def mcp_cmd(args):
    """agent-memory mcp: the local read-only MCP server an editor starts, over stdio (mcp_local.py)."""
    import mcp_local

    stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
    stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n")
    # A subfolder's remote id is its repo root's, where .agent-memory.toml's repo = sits.
    return mcp_local.serve(
        stdin, stdout, git_remote=lambda folder: repo.git_remote_repo_id(repo.git_root(folder)), version_of_cli=runtime.cli_version()
    )


def setup_cmd(args):
    # Imported here, so the hooks, which must stay fast, never load it.
    import server_setup

    deps = server_setup.Deps(
        version=runtime.cli_version(),
        stream=server_setup.run_docker_stream,
        present_tools=editor_hooks.present_tools,
        connect_editors=routing.connect_found_editors,
        is_lasting=_is_lasting_install,
        editor_connected=_editor_mcp_connected,
        read_identity=repo.read_identity,
        write_identity=repo.write_identity,
        suggest_identity=repo.suggest_identity,
    )
    try:
        return server_setup.setup(args, deps)
    except server_setup.SetupFailed as error:
        raise SystemExit(str(error)) from None


def migrate_cmd(args):
    try:
        return memory_migrate.migrate(dry_run=args.dry_run)
    except (server_client.ConfigError, memory_store.StoreError, FileNotFoundError) as error:
        raise SystemExit(str(error)) from None
    except (server_client.ServerError, server_client.ServerUnreachable) as error:
        raise SystemExit(server_client.explain(error)) from None

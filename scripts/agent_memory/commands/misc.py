"""Thin CLI command adapters for mcp, setup, and migrate.

Layer 4 of the agent_memory package: delegates to mcp_local, server_setup, and
memory_migrate while keeping hooks fast by lazily importing heavy modules.
"""

import io
import sys

import memory_migrate
import memory_store
import server_client

from agent_memory import repo, runtime
from agent_memory.commands import routing
from agent_memory.hooks import editors as editor_hooks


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
        present_tools=editor_hooks.present_tools,
        connect_editors=routing.connect_found_editors,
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

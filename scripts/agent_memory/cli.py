"""Argument parser and top-level entrypoint for the `agent-memory` CLI.

Layer 4 of the agent_memory package: wires subcommands to their handlers.
"""

import argparse
import os
import sys

import server_client

from agent_memory import approval, inbox, runtime, session_capture
from agent_memory.commands import (
    doctor as doctor_cmd,
    land as land_cmd,
    login as login_cmd,
    misc as misc_cmd,
    routing as routing_cmd,
    triage as triage_cmd,
)
from agent_memory.hooks import editors as editor_hooks
from agent_memory.review_ui import server as review_server


class VersionAction(argparse.Action):
    """--version. The lookup runs only when the flag is used, so a clone copied
    without pyproject.toml can still run every other command."""

    def __call__(self, parser, namespace, values, option_string=None):
        print(f"agent-memory {runtime.cli_version()}")
        parser.exit()


def add_lifetime_arguments(parser, default_help="the last one chosen for this server, else the server's default"):
    parser.add_argument("--lifetime", help=f"how long the token lasts: <n>h, <n>d or never (default: {default_help})")
    parser.add_argument(
        "--no-browser", action="store_true", help="sign in in a browser elsewhere and paste the code it shows here"
    )


def add_sign_in_arguments(parser):
    parser.add_argument("--sign-in", action="store_true", help="sign in with your organization's account instead of --token-stdin")
    add_lifetime_arguments(parser)


def connect_or_sign_in(args):
    if args.sign_in:
        return login_cmd.connect_sign_in(args)
    if args.lifetime or args.no_browser:
        raise SystemExit("--lifetime and --no-browser go with --sign-in")
    return routing_cmd.connect_cmd(args)


def server_add_or_sign_in(args):
    if args.sign_in:
        return login_cmd.server_add_sign_in(args)
    if args.lifetime or args.no_browser:
        raise SystemExit("--lifetime and --no-browser go with --sign-in")
    return routing_cmd.server_add(args)


def build_parser():
    parser = argparse.ArgumentParser(prog="agent-memory")
    parser.add_argument("--version", action=VersionAction, nargs=0, help="print the version and exit")
    sub = parser.add_subparsers(dest="command", required=True)

    capture_parser = sub.add_parser("capture", help="write an inbox bundle from hook JSON on stdin")
    capture_parser.add_argument("--tool", required=True, choices=["cursor", "claude-code", "codex", "pi"])
    capture_parser.add_argument("--event", default="")
    capture_parser.set_defaults(func=session_capture.capture)

    review_parser = sub.add_parser("review", help="open the approve/reject page on 127.0.0.1")
    review_parser.add_argument("--port", type=int)
    review_parser.set_defaults(func=review_server.review)

    install_parser = sub.add_parser("install", help="write editor hooks after a yes")
    install_parser.add_argument("--yes", action="store_true", help="write without prompting")
    install_parser.add_argument(
        "--git-repo",
        metavar="PATH",
        default="",
        help="optional git repo: prompt to install post-commit/post-merge hooks and policy",
    )
    install_parser.add_argument(
        "--install-git-hooks",
        choices=["true", "false"],
        default=None,
        help="with --yes --git-repo: install or skip git hooks (required with --yes)",
    )
    install_parser.add_argument(
        "--install-auto-approve",
        choices=["true", "false"],
        default=None,
        help="with --yes --git-repo: auto-approve on (default false if omitted)",
    )
    install_parser.set_defaults(func=editor_hooks.install)

    uninstall_parser = sub.add_parser("uninstall", help="remove only the hooks and MCP entries this tool added")
    uninstall_parser.set_defaults(func=editor_hooks.uninstall)

    note_parser = sub.add_parser("note", help="pin a draft memory so review can approve it")
    note_parser.add_argument("--session-id", required=True)
    note_parser.add_argument("--kind", required=True, choices=runtime.KINDS)
    note_parser.add_argument("--domain", required=True, choices=runtime.DOMAINS)
    note_parser.add_argument("--text", help="memory text; omit to read stdin")
    note_parser.set_defaults(func=approval.note)

    keep_parser = sub.add_parser("keep", help="pin a session so review shows it")
    keep_parser.add_argument("session_id")
    keep_parser.add_argument("--tool", choices=["cursor", "claude-code", "codex", "pi", "git", runtime.NOTE_TOOL])
    keep_parser.set_defaults(func=inbox.keep)

    drop_parser = sub.add_parser("drop", help="delete an inbox bundle")
    drop_parser.add_argument("session_id")
    drop_parser.add_argument("--tool", choices=["cursor", "claude-code", "codex", "pi", "git", runtime.NOTE_TOOL])
    drop_parser.set_defaults(func=inbox.drop)

    inbox_parser = sub.add_parser("inbox", help="list local inbox bundles with queue/hidden counts")
    inbox_parser.add_argument("--repo", default="", help="filter by repo id, glob pattern, or folder name")
    inbox_parser.add_argument(
        "--tool", default=None, choices=["cursor", "claude-code", "codex", "pi", "git", runtime.NOTE_TOOL]
    )
    inbox_parser.add_argument("--older-than", default="", metavar="DUR", help="only bundles older than <n>h or <n>d")
    inbox_parser.add_argument("--unlanded", action="store_true", help="only bundles hidden from Queue")
    inbox_parser.add_argument("--json", dest="json_out", action="store_true", help="machine-readable JSON output")
    inbox_parser.set_defaults(func=triage_cmd.inbox_cmd)

    prune_parser = sub.add_parser("prune", help="bulk-reject matching inbox bundles")
    prune_parser.add_argument("--older-than", default="", metavar="DUR", help="bundles older than <n>h or <n>d")
    prune_parser.add_argument("--repo", default="", help="filter by repo id, glob pattern, or folder name")
    prune_parser.add_argument(
        "--tool", default=None, choices=["cursor", "claude-code", "codex", "pi", "git", runtime.NOTE_TOOL]
    )
    prune_parser.add_argument("--unlanded", action="store_true", help="only bundles hidden from Queue")
    prune_parser.add_argument("--all", dest="all_bundles", action="store_true", help="match every bundle in the inbox")
    prune_parser.add_argument("--dry-run", action="store_true", help="show what would be rejected without deleting")
    prune_parser.add_argument("--yes", action="store_true", help="reject without prompting")
    prune_parser.set_defaults(func=triage_cmd.prune_cmd)

    land_parser = sub.add_parser(
        "land",
        help="file inbox bundles for recent default-branch commits (grouped by PR when possible)",
    )
    land_parser.add_argument(
        "repo",
        help="path to the git repository to scan",
    )
    land_parser.add_argument(
        "--since",
        default="",
        help="start time (ISO-8601) or integer hours ago; default: 24 hours before now",
    )
    land_parser.add_argument(
        "--since-hours",
        type=int,
        default=24,
        help="used as the default window when --since is omitted (default: 24)",
    )
    land_parser.set_defaults(func=land_cmd.land)

    git_hook_parser = sub.add_parser("git-hook", help="run from repo post-commit/post-merge (internal)")
    git_hook_parser.add_argument("--repo", default="", help="repository root (default: cwd)")
    git_hook_parser.add_argument("--event", default="post-commit", help="post-commit or post-merge")
    git_hook_parser.set_defaults(func=land_cmd.git_hook)

    config_parser = sub.add_parser("config", help="show or set repo policy (.agent-memory.toml)")
    config_parser.add_argument("repo", help="path to the git repository")
    config_parser.add_argument(
        "--auto-approve",
        choices=["true", "false"],
        default=None,
        help="turn auto-approve on or off",
    )
    config_parser.add_argument(
        "--git-hooks",
        choices=["true", "false"],
        default=None,
        dest="git_hooks",
        help="install or remove post-commit/post-merge hooks",
    )
    config_parser.add_argument("--json", dest="json_out", action="store_true", help="machine-readable output")
    config_parser.set_defaults(func=editor_hooks.config_cmd)

    list_parser = sub.add_parser("list", help="query approved memories by team, org, repo, and date")
    list_parser.add_argument("--team", default=None)
    list_parser.add_argument("--org", default=None)
    list_parser.add_argument("--repo", default=None, help="remote id, for example github.com/owner/name")
    list_parser.add_argument("--person", default=None)
    list_parser.add_argument("--since", default=None, help="occurred_at lower bound, ISO-8601")
    list_parser.add_argument("--until", default=None, help="occurred_at upper bound, ISO-8601")
    list_parser.add_argument("--kind", default=None, choices=runtime.KINDS)
    list_parser.add_argument("--domain", default=None, choices=runtime.DOMAINS)
    list_parser.add_argument("--tool", default=None)
    list_parser.add_argument("--session-id", default=None)
    list_parser.add_argument(
        "--server", default=None, help="the server to ask, by name (default: the home server of --repo, or of this folder's repo)"
    )
    # The old per-repo flag: a remote id, whose home server is asked.
    list_parser.add_argument("--database", default=None, help=argparse.SUPPRESS)
    list_parser.add_argument("--limit", type=int, default=20)
    list_parser.add_argument("--offset", type=int, default=0)
    list_parser.set_defaults(func=routing_cmd.list_memories)

    connect_parser = sub.add_parser("connect", help="point the CLI at an agent-memory server")
    connect_parser.add_argument("--url", default="", help="server URL, for example http://127.0.0.1:8765")
    connect_parser.add_argument(
        "--token-stdin", action="store_true", help="read the bearer token from the first line of stdin"
    )
    connect_parser.add_argument("--mode", choices=server_client.MODES, default=None, help="ignored: routes replace modes")
    connect_parser.add_argument("--repo", default="", help="send this remote id to --url, through a route of its own")
    connect_parser.add_argument(
        "--editor",
        default="",
        metavar="TOOLS",
        help="register agent-memory mcp, the local read-only MCP server, in these editors: claude-code,cursor,codex (Pi has none)",
    )
    shown = connect_parser.add_mutually_exclusive_group()
    shown.add_argument(
        "--print", action="store_true", help="with --editor: save the read tokens and print the entries; no editor file is written"
    )
    shown.add_argument("--yes", action="store_true", help="with --editor: write without prompting")
    add_sign_in_arguments(connect_parser)
    connect_parser.set_defaults(func=connect_or_sign_in)

    login_parser = sub.add_parser("login", help="sign in to a server with your organization's account, and save its token")
    login_parser.add_argument("server", nargs="?", help="a server name or URL (default: the default server)")
    add_lifetime_arguments(login_parser)
    login_parser.set_defaults(func=login_cmd.login_cmd)
    logout_parser = sub.add_parser("logout", help="revoke a server's token and its read-only child, and remove both")
    logout_parser.add_argument("server", nargs="?", help="a server name or URL (default: the default server)")
    logout_parser.set_defaults(func=login_cmd.logout_cmd)
    setup_token_parser = sub.add_parser(
        "setup-token", help="sign in and print a token for CI, one year by default; nothing is saved"
    )
    setup_token_parser.add_argument("server", nargs="?", help="a server name or URL (default: the default server)")
    add_lifetime_arguments(setup_token_parser, default_help="one year")
    setup_token_parser.add_argument("--write", action="store_true", help="read and write, when your role may; read only without it")
    setup_token_parser.set_defaults(func=login_cmd.setup_token_cmd)

    mcp_parser = sub.add_parser(
        "mcp",
        help="a local read-only MCP server over stdio, for an editor: search, get, list and repos on the servers a repo reads",
        description=(
            "Run by an editor, not by hand: one JSON-RPC message per line on stdin and stdout. It reads "
            "servers.toml and read-tokens.json in ~/.config/agent-memory/, finds the project (the project "
            "argument, CLAUDE_PROJECT_DIR, or a git repo in the working folder), and asks each server that "
            "project's route reads. It never writes."
        ),
    )
    mcp_parser.set_defaults(func=misc_cmd.mcp_cmd)

    server_parser = sub.add_parser("server", help="add, list and remove the agent-memory servers the CLI knows")
    server_actions = server_parser.add_subparsers(dest="server_action", required=True)
    add_parser = server_actions.add_parser("add", help="check a server with /v1/whoami, then add it, or replace its url")
    add_parser.add_argument("name", help="a short name: lower-case letters, digits and -")
    add_parser.add_argument("--url", required=True, help="the server's URL, for example https://memory.acme.internal")
    add_parser.add_argument("--token-stdin", action="store_true", help="read its bearer token from the first line of stdin")
    add_sign_in_arguments(add_parser)
    add_parser.set_defaults(func=server_add_or_sign_in)
    listed = server_actions.add_parser("list", help="each server, whether it answers, and the routes that use it")
    listed.add_argument("--json", action="store_true")
    listed.set_defaults(func=routing_cmd.server_list)
    removed = server_actions.add_parser("remove", help="forget a server no route uses")
    removed.add_argument("name")
    removed.set_defaults(func=routing_cmd.server_remove)

    route_parser = sub.add_parser("route", help="which server each repo writes to and reads from")
    route_actions = route_parser.add_subparsers(dest="route_action", required=True)
    route_set_parser = route_actions.add_parser(
        "set", help="send repos that match a pattern to a home server; --read adds servers they also read"
    )
    route_set_parser.add_argument("pattern", help="a remote id such as github.com/owner/name, a pattern with *, or *")
    route_set_parser.add_argument("home", help="the server the repos' memories go to")
    route_set_parser.add_argument("--read", default="", metavar="NAMES", help="other servers these repos read, comma-separated")
    route_set_parser.set_defaults(func=routing_cmd.route_set)
    route_remove_parser = route_actions.add_parser("remove", help="remove the route for a pattern")
    route_remove_parser.add_argument("pattern")
    route_remove_parser.set_defaults(func=routing_cmd.route_remove)
    route_list_parser = route_actions.add_parser("list", help="every route, in the order they were added")
    route_list_parser.add_argument("--json", action="store_true")
    route_list_parser.set_defaults(func=routing_cmd.route_list)
    route_show_parser = route_actions.add_parser("show", help="the route a repo takes: its home and the servers it reads")
    route_show_parser.add_argument("target", nargs="?", default="", help="a folder or a remote id (default: this folder)")
    route_show_parser.set_defaults(func=routing_cmd.route_show)

    setup_parser = sub.add_parser(
        "setup",
        help="start the agent-memory server in Docker, without a clone",
        description=(
            "Start the agent-memory server and Qdrant in Docker, from the published image, wait for /v1/health, "
            "and point the CLI at http://127.0.0.1:8765 if no server is configured. The folder holds compose.yaml, "
            ".env and data/. Every check runs before anything is written, and a refusal changes nothing. Run it again "
            "after you upgrade the CLI: it rewrites compose.yaml for the new version, keeps .env and data/, pulls and "
            "restarts. --name and --port run another server beside it, with its own folder, data and port. In a clone, "
            "use ./scripts/setup instead."
        ),
    )
    setup_parser.add_argument(
        "--dir",
        metavar="PATH",
        default="",
        help="the server's folder (default: ${XDG_DATA_HOME:-~/.local/share}/agent-memory/server); remembered for the next run",
    )
    setup_parser.add_argument(
        "--force", action="store_true", help="go ahead when the folder's compose.yaml runs a newer server than this CLI"
    )
    setup_parser.add_argument(
        "--no-input", action="store_true", help="never ask; only print the editor commands"
    )
    setup_action = setup_parser.add_mutually_exclusive_group()
    setup_action.add_argument("--print-dir", action="store_true", help="print the server's folder and exit")
    setup_action.add_argument(
        "--list", dest="list_instances", action="store_true", help="list the servers setup runs, and exit"
    )
    setup_action.add_argument("--status", action="store_true", help="show container state and /v1/health for this server")
    setup_action.add_argument("--stop", action="store_true", help="stop this server's containers (keeps data/)")
    setup_action.add_argument("--logs", action="store_true", help="show logs for this server's containers")
    setup_parser.add_argument("--follow", action="store_true", help="with --logs: follow log output")
    setup_parser.add_argument("--tail", type=int, default=None, help="with --logs: lines to show (default: 50)")
    setup_parser.add_argument(
        "--name",
        default="",
        help="run another server beside the default one, in server-<name>/ as the compose project "
        "agent-memory-server-<name>; a rerun needs only --name",
    )
    setup_parser.add_argument(
        "--port", type=int, default=None, help="with --name: the port it publishes on 127.0.0.1 (required the first time)"
    )
    setup_parser.set_defaults(func=misc_cmd.setup_cmd)

    doctor_parser = sub.add_parser(
        "doctor", help="check servers, identity, editor hooks, MCP entries, and inbox/outbox health"
    )
    doctor_parser.add_argument("--json", dest="json_out", action="store_true", help="machine-readable JSON output")
    doctor_parser.set_defaults(func=doctor_cmd.doctor_cmd)

    identity_parser = sub.add_parser(
        "identity", help="show or set ~/.config/agent-memory/identity for local (auth-off) servers"
    )
    identity_parser.add_argument("--org", default=None, help="organization tag (e.g. personal)")
    identity_parser.add_argument("--team", default=None, help="team tag (e.g. solo)")
    identity_parser.add_argument("--person", default=None, help="person tag and document id prefix")
    identity_parser.add_argument("--json", dest="json_out", action="store_true", help="machine-readable JSON output")
    identity_parser.set_defaults(func=misc_cmd.identity_cmd)

    migrate_parser = sub.add_parser("migrate", help="copy the local memories.sqlite to the connected server")
    migrate_parser.add_argument("--dry-run", action="store_true", help="print the counts and send nothing")
    migrate_parser.set_defaults(func=misc_cmd.migrate_cmd)

    sync_parser = sub.add_parser("sync", help="send the outbox to the server, in order")
    sync_how = sync_parser.add_mutually_exclusive_group()
    sync_how.add_argument(
        "--retry-failed", action="store_true", help="move outbox/failed/ back into the queue first"
    )
    sync_how.add_argument(
        "--resolve",
        nargs=2,
        metavar=("ITEM", "CHOICE"),
        help=(
            "settle one item in outbox/failed/ (sync lists them): supersede sends a 409's queued text "
            "as a new memory that supersedes the stored one; drop deletes the item"
        ),
    )
    sync_parser.add_argument(
        "--replace-link",
        action="store_true",
        help="with --resolve <item> supersede: replace the supersedes link the queued memory already has",
    )
    sync_parser.add_argument("--quiet", action="store_true", help="write to capture.log only (hooks)")
    sync_parser.set_defaults(func=routing_cmd.sync_cmd)

    flush_parser = sub.add_parser("flush", help="retired: use agent-memory sync")
    flush_parser.add_argument("--repo", default="", help=argparse.SUPPRESS)
    flush_parser.set_defaults(func=routing_cmd.flush_cmd)
    return parser


def main():
    # Before anything else: the rest of the CLI assumes POSIX (flock, signals,
    # sh hooks), and WSL 2 reports itself as Linux.
    if os.name == "nt":
        print(runtime.WINDOWS_MESSAGE, file=sys.stderr)
        raise SystemExit(2)
    parser = build_parser()
    args = parser.parse_args()
    # Processes that must stay read-only (agent-memory mcp and agent-memory doctor) don't move CLI state.
    if args.func not in (misc_cmd.mcp_cmd, doctor_cmd.doctor_cmd):
        runtime.move_old_state()
    result = args.func(args)
    raise SystemExit(0 if result is None else result)

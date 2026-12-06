"""Read-only diagnostic command: `agent-memory doctor`.

Layer 4 of the agent_memory package: checks servers, routes, version match,
local identity, editor capture hooks, editor MCP entries, and inbox/outbox state.
Never writes any file or modifies hooks/editor configs.
"""

import json
import shlex
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor

import editors
import outbox
import server_client
import signin_client

from agent_memory import delivery, inbox, repo, runtime
from agent_memory.hooks import editors as editor_hooks


def _probe_server(name, url):
    info = {
        "name": name,
        "url": url,
        "reachable": False,
        "version": "",
        "version_warning": "",
        "auth": "",
        "error": "",
    }
    try:
        token = server_client.token_for(url)
    except server_client.ConfigError as error:
        info["error"] = str(error)
        return info
    client = server_client.Client(url, token, delivery.PAGE_TIMEOUT)
    try:
        health = client.health()
    except (server_client.ServerError, server_client.ServerUnreachable) as error:
        info["error"] = server_client.explain(error)
        return info
    info["reachable"] = True
    if isinstance(health, dict):
        info["version"] = str(health.get("version") or "")
        info["version_warning"] = server_client.version_line(health, runtime.cli_version(), url)
    try:
        who = client.whoami()
        if isinstance(who, dict):
            info["auth"] = str(who.get("auth") or "")
    except (server_client.ServerError, server_client.ServerUnreachable) as error:
        info["error"] = server_client.explain(error)
    return info


def _check_servers():
    issues = []
    try:
        routing = server_client.read_routing()
    except server_client.ConfigError as error:
        return {
            "configured": False,
            "servers": [],
            "signin_warnings": [],
            "error": str(error),
        }, [f"Server config error: {error}"]
    if routing is None or not routing.servers:
        return {
            "configured": False,
            "servers": [],
            "signin_warnings": [],
            "error": delivery.NO_SERVER,
        }, ["No server configured. Run `agent-memory setup` (local) or `agent-memory connect --url <url>`."]

    items = sorted(routing.servers.items())
    with ThreadPoolExecutor(max_workers=max(1, len(items))) as pool:
        results = list(pool.map(lambda pair: _probe_server(pair[0], pair[1]), items))

    for entry in results:
        if not entry["reachable"]:
            issues.append(f"Server {entry['name']} ({entry['url']}) unreachable: {entry['error']}")
        elif entry["error"]:
            issues.append(f"Server {entry['name']} ({entry['url']}) auth check failed: {entry['error']}")
        if entry["version_warning"]:
            issues.append(entry["version_warning"])

    names = {url: name for name, url in sorted(routing.servers.items(), reverse=True)}
    signin_warnings = list(signin_client.ending(names))
    issues.extend(signin_warnings)
    return {
        "configured": True,
        "servers": results,
        "signin_warnings": signin_warnings,
        "error": "",
    }, issues


def _check_identity(servers_info):
    current = repo.read_identity()
    complete = all(current.values())
    needs_local_identity = any(s.get("auth") == "off" for s in servers_info.get("servers") or [])
    issues = []
    if needs_local_identity and not complete:
        s = repo.suggest_identity()
        cmd = (
            f"agent-memory identity --org {shlex.quote(current['org'] or s['org'])} "
            f"--team {shlex.quote(current['team'] or s['team'])} "
            f"--person {shlex.quote(current['person'] or s['person'])}"
        )
        issues.append(f"Local identity ({repo.identity_path()}) is incomplete. Run: {cmd}")
    return {
        "path": str(repo.identity_path()),
        "complete": complete,
        "needed": needs_local_identity,
        **current,
    }, issues


def _check_editors():
    home_dir = runtime.home()
    present = editor_hooks.present_tools()
    issues = []

    hooks_installed = []
    hooks_missing = []
    for tool in present:
        spec = editor_hooks.HARNESS_BY_NAME.get(tool)
        if spec is None:
            continue
        if spec.read_commands(home_dir):
            hooks_installed.append(tool)
        else:
            hooks_missing.append(tool)
    if hooks_missing:
        issues.append(
            f"Capture hooks not installed for {', '.join(hooks_missing)}. Run: agent-memory install"
        )

    mcp_present = [tool for tool in present if tool not in editors.NO_MCP]
    mcp_connected = []
    mcp_missing = []
    for tool in mcp_present:
        try:
            entries = editors.current_entries(tool, home_dir)
        except editors.EditorError:
            entries = {}
        if editors.DEFAULT_NAME in entries:
            mcp_connected.append(tool)
        else:
            mcp_missing.append(tool)
    if mcp_missing:
        issues.append(
            f"MCP not connected for {', '.join(mcp_missing)}. Run: agent-memory connect --editor {','.join(mcp_missing)}"
        )

    return {
        "detected": present,
        "hooks_installed": hooks_installed,
        "hooks_missing": hooks_missing,
        "mcp_connected": mcp_connected,
        "mcp_missing": mcp_missing,
    }, issues


def _check_queues():
    counts = {}
    inbox.offered(True, counts)
    root = runtime.store_root()
    ob = outbox.summary(root)
    issues = []
    if ob.get("failed"):
        issues.append(f"{ob['failed']} failed item(s) in outbox/failed/. Run: agent-memory sync")
    return {
        "inbox_queue": counts.get("queue", 0),
        "inbox_hidden": counts.get("all", 0) - counts.get("queue", 0),
        "outbox_queued": ob.get("queued", 0),
        "outbox_failed": ob.get("failed", 0),
    }, issues


def doctor_cmd(args):
    """Run read-only health checks across CLI, servers, identity, editors, and queues."""
    servers_info, server_issues = _check_servers()
    identity_info, identity_issues = _check_identity(servers_info)
    editors_info, editor_issues = _check_editors()
    queues_info, queue_issues = _check_queues()

    issues = [*server_issues, *identity_issues, *editor_issues, *queue_issues]
    report = {
        "ok": not issues,
        "cli": {
            "version": runtime.cli_version(),
            "executable": shutil.which("agent-memory") or sys.argv[0],
        },
        "servers": servers_info,
        "identity": identity_info,
        "editors": editors_info,
        "queues": queues_info,
        "issues": issues,
    }

    if getattr(args, "json_out", False):
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    print(f"agent-memory {report['cli']['version']} ({report['cli']['executable']})")
    if not servers_info["configured"]:
        print("Servers:  not configured")
    else:
        for entry in servers_info["servers"]:
            if entry["reachable"]:
                ver = entry["version"] or "pre-0.2.0"
                auth = f", auth={entry['auth']}" if entry["auth"] else ""
                print(f"Server:   {entry['name']} ({entry['url']}) ok (v{ver}{auth})")
            else:
                print(f"Server:   {entry['name']} ({entry['url']}) unreachable ({entry['error']})")

    if identity_info["complete"]:
        print(
            f"Identity: {identity_info['org']}/{identity_info['team']}/{identity_info['person']} "
            f"({identity_info['path']})"
        )
    else:
        state = "incomplete (needed for local auth-off server)" if identity_info["needed"] else "not set"
        print(f"Identity: {state}")

    detected = editors_info["detected"]
    if detected:
        hooks_str = ", ".join(editors_info["hooks_installed"]) or "none"
        mcp_str = ", ".join(editors_info["mcp_connected"]) or "none"
        print(f"Editors:  detected {', '.join(detected)} (hooks: {hooks_str}; MCP: {mcp_str})")
    else:
        print("Editors:  none detected")

    print(
        f"Queues:   inbox {queues_info['inbox_queue']} in Queue, {queues_info['inbox_hidden']} hidden; "
        f"outbox {queues_info['outbox_queued']} queued, {queues_info['outbox_failed']} failed"
    )

    if issues:
        print("")
        print(f"Issues ({len(issues)}):")
        for item in issues:
            print(f"  - {item}")
        return 1
    print("")
    print("All checks passed.")
    return 0

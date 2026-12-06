"""Read-only diagnostic command: `agent-memory doctor`.

Layer 4 of the agent_memory package: checks servers, routes, version match,
local identity, editor capture hooks, editor MCP entries, and inbox/outbox state.
Never writes any file or modifies hooks/editor configs.
"""

import json
import os
import shlex
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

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
    if not routing.routes:
        first_server = sorted(routing.servers)[0]
        issues.append(
            f"No routes configured in servers.toml. Run: agent-memory route set '*' {first_server}"
        )
    return {
        "configured": True,
        "servers": results,
        "routes": len(routing.routes),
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


def _command_exists(cmd):
    if not cmd:
        return False
    if os.path.sep in cmd:
        return Path(cmd).is_file()
    return shutil.which(cmd) is not None


def _cursor_hooks_registered(home_dir):
    path = home_dir / ".cursor" / "hooks.json"
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return False
    for entries in hooks.values():
        if isinstance(entries, list) and any(
            isinstance(item, dict) and "agent-memory.sh" in str(item.get("command") or "")
            for item in entries
        ):
            return True
    return False


def _check_editors():
    home_dir = runtime.home()
    present = editor_hooks.present_tools()
    issues = []

    hooks_installed = []
    hooks_missing = []
    hooks_broken = []
    for tool in present:
        spec = editor_hooks.HARNESS_BY_NAME.get(tool)
        if spec is None:
            continue
        cmds = spec.read_commands(home_dir)
        cursor_ok = tool != "cursor" or _cursor_hooks_registered(home_dir)
        if not cmds or not cursor_ok:
            hooks_missing.append(tool)
        elif not all(_command_exists(cmd) for cmd in cmds):
            hooks_broken.append(tool)
        else:
            hooks_installed.append(tool)
    if hooks_missing:
        issues.append(
            f"Capture hooks not installed for {', '.join(hooks_missing)}. Run: agent-memory install"
        )
    if hooks_broken:
        issues.append(
            f"Capture hooks point at a missing binary for {', '.join(hooks_broken)}. Run: agent-memory install"
        )

    mcp_present = [tool for tool in present if tool not in editors.NO_MCP]
    mcp_connected = []
    mcp_missing = []
    mcp_errors = {}
    for tool in mcp_present:
        try:
            entries = editors.current_entries(tool, home_dir)
        except (editors.EditorError, OSError) as error:
            mcp_errors[tool] = str(error)
            issues.append(f"MCP config for {tool} could not be read: {error}")
            continue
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
        "hooks_broken": hooks_broken,
        "mcp_detected": mcp_present,
        "mcp_connected": mcp_connected,
        "mcp_missing": mcp_missing,
        "mcp_errors": mcp_errors,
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
            if entry["reachable"] and not entry["error"]:
                ver = entry["version"] or "pre-0.2.0"
                auth = f", auth={entry['auth']}" if entry["auth"] else ""
                print(f"Server:   {entry['name']} ({entry['url']}) ok (v{ver}{auth})")
            elif entry["reachable"]:
                ver = entry["version"] or "pre-0.2.0"
                print(f"Server:   {entry['name']} ({entry['url']}) auth failed (v{ver}: {entry['error']})")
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
        if not editors_info["mcp_detected"]:
            mcp_str = "n/a"
        else:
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

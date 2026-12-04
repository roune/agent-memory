"""Coding-agent harness hook registry, install, uninstall, and repo config commands.

Layer 3 of the agent_memory package: depends on Layers 0-1 (editors,
local_state, mcp_local, server_client, runtime, repo) and hooks.git.
"""

import json
import os
import re
import shlex
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import editors as editor_mcp
import local_state
import mcp_local
import server_client

from agent_memory import repo, runtime
from agent_memory.hooks import git as git_hooks

# A Claude Code or Codex hook entry is ours when its command runs
# `agent-memory capture`, quoted or not. Files we write carry MARKER.
_OURS_RE = re.compile(r"agent-memory['\"]? capture\b")


@dataclass(frozen=True)
class HarnessSpec:
    """Declarative specification for one coding-agent harness's capture hooks."""

    name: str
    config_rel: tuple[str, ...]
    binary: str
    check_writable: Callable[[Path], None]
    write: Callable[[Path, Path], None]
    uninstall: Callable[[Path], None]
    read_commands: Callable[[Path], list[str]]

    def config_path(self, home_dir):
        return home_dir.joinpath(*self.config_rel)


def ours(command):
    return isinstance(command, str) and (runtime.MARKER in command or bool(_OURS_RE.search(command)))


def hook_command(tool, event, command):
    return f"{shlex.quote(str(command))} capture --tool {tool} --event {event}"


def cursor_script(command):
    return f"""#!/bin/sh
# {runtime.MARKER}
exec {shlex.quote(str(command))} capture --tool cursor
"""


def cursor_script_path(home_dir):
    return home_dir / ".cursor" / "hooks" / "agent-memory.sh"


def pi_extension_path(home_dir):
    return home_dir / ".pi" / "agent" / "extensions" / "agent-memory" / "index.ts"


def refuse_unmarked(path):
    """A file at our path that we didn't write is someone else's: leave it."""
    if not path.is_file():
        return
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise SystemExit(f"could not read {path}: {error}. Nothing was written.") from None
    if runtime.MARKER not in text:
        raise SystemExit(
            f"{path} was not written by agent-memory (it has no {runtime.MARKER} line). "
            "Move it aside, then run install again. Nothing was written."
        )


def command_entries(existing, command):
    """Point our entry at command where it is, keeping its other keys. Other entries stay as they are.

    A second entry of ours is dropped. With none, a new group goes at the end.
    """
    placed = False
    kept = []
    for group in existing:
        inner = []
        for item in group.get("hooks", []):
            if ours(item.get("command", "")):
                if placed:
                    continue
                item = dict(item)
                item["command"] = command
                placed = True
            inner.append(item)
        if inner:
            group = dict(group)
            group["hooks"] = inner
            kept.append(group)
    if not placed:
        kept.append({"hooks": [{"type": "command", "command": command}]})
    return kept


def strip_commands(groups):
    kept = []
    for group in groups:
        inner = [
            item
            for item in group.get("hooks", [])
            if not ours(item.get("command", ""))
        ]
        if inner:
            group = dict(group)
            group["hooks"] = inner
            kept.append(group)
    return kept


def _read_json_hook_commands(path):
    found = []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return found
    events = data.get("hooks") if isinstance(data, dict) else None
    for groups in (events.values() if isinstance(events, dict) else []):
        for group in groups if isinstance(groups, list) else []:
            for item in (group.get("hooks") or []) if isinstance(group, dict) else []:
                command = item.get("command") if isinstance(item, dict) else None
                if ours(command):
                    found.append(runtime.first_word(command))
    return found


def _check_cursor(home_dir):
    refuse_unmarked(cursor_script_path(home_dir))


def write_cursor(home_dir, command):
    script = cursor_script_path(home_dir)
    refuse_unmarked(script)
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(cursor_script(command), encoding="utf-8")
    script.chmod(0o755)
    path = home_dir / ".cursor" / "hooks.json"
    data = runtime.read_json(path) if path.is_file() else {"version": 1, "hooks": {}}
    hooks = data.setdefault("hooks", {})
    for event in ("stop", "sessionEnd"):
        entries = list(hooks.get(event, []))
        if not any("agent-memory.sh" in str(item.get("command", "")) for item in entries):
            entries.append({"command": "./hooks/agent-memory.sh"})
        hooks[event] = entries
    runtime.write_json(path, data)


def _uninstall_cursor(home_dir):
    cursor_hooks = home_dir / ".cursor" / "hooks.json"
    if cursor_hooks.is_file():
        data = runtime.read_json(cursor_hooks)
        hooks = data.get("hooks", {})
        for event in ("stop", "sessionEnd"):
            hooks[event] = [item for item in hooks.get(event, []) if "agent-memory.sh" not in item.get("command", "")]
            if not hooks[event]:
                hooks.pop(event, None)
        runtime.write_json(cursor_hooks, data)
    script = cursor_script_path(home_dir)
    if script.is_file() and runtime.MARKER in script.read_text(encoding="utf-8"):
        script.unlink()


def _read_cursor_commands(home_dir):
    found = []
    try:
        for line in cursor_script_path(home_dir).read_text(encoding="utf-8").splitlines():
            if line.startswith("exec "):
                found.append(runtime.first_word(line[len("exec "):]))
    except (OSError, UnicodeDecodeError):
        pass
    return found


def write_claude(home_dir, command):
    path = home_dir / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = runtime.read_json(path) if path.is_file() else {}
    hooks = data.setdefault("hooks", {})
    hooks["Stop"] = command_entries(hooks.get("Stop", []), hook_command("claude-code", "stop", command))
    hooks["SessionEnd"] = command_entries(
        hooks.get("SessionEnd", []),
        hook_command("claude-code", "session-end", command),
    )
    runtime.write_json(path, data)


def _uninstall_claude(home_dir):
    settings = home_dir / ".claude" / "settings.json"
    if settings.is_file():
        data = runtime.read_json(settings)
        hooks = data.get("hooks", {})
        for event in ("Stop", "SessionEnd"):
            hooks[event] = strip_commands(hooks.get(event, []))
            if not hooks[event]:
                hooks.pop(event, None)
        runtime.write_json(settings, data)


def codex_hooks_in_toml(home_dir):
    path = home_dir / ".codex" / "config.toml"
    if not path.is_file():
        return False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() == "[hooks]":
            return True
    return False


def _check_codex(home_dir):
    if codex_hooks_in_toml(home_dir):
        raise SystemExit(
            "Codex already has [hooks] in ~/.codex/config.toml. Remove that table, then run install again. "
            "This tool writes ~/.codex/hooks.json only. Nothing was written."
        )


def write_codex(home_dir, command):
    if codex_hooks_in_toml(home_dir):
        raise SystemExit("Codex already has [hooks] in ~/.codex/config.toml. Remove that table, then run install again. This tool writes ~/.codex/hooks.json only.")
    directory = home_dir / ".codex"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "hooks.json"
    data = runtime.read_json(path) if path.is_file() else {"hooks": {}}
    hooks = data.setdefault("hooks", {})
    hooks["Stop"] = command_entries(hooks.get("Stop", []), hook_command("codex", "stop", command))
    hooks["SessionEnd"] = command_entries(
        hooks.get("SessionEnd", []),
        hook_command("codex", "session-end", command),
    )
    runtime.write_json(path, data)


def _uninstall_codex(home_dir):
    codex = home_dir / ".codex" / "hooks.json"
    if codex.is_file():
        data = runtime.read_json(codex)
        hooks = data.get("hooks", {})
        for event in ("Stop", "SessionEnd"):
            hooks[event] = strip_commands(hooks.get(event, []))
            if not hooks[event]:
                hooks.pop(event, None)
        runtime.write_json(codex, data)


def _check_pi(home_dir):
    refuse_unmarked(pi_extension_path(home_dir))


def write_pi(home_dir, command):
    path = pi_extension_path(home_dir)
    refuse_unmarked(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"""// {runtime.MARKER}
import {{ spawn }} from "node:child_process";

function send(eventName: string, event: {{ reason?: string; aborted?: boolean }}, ctx: any) {{
  const payload = JSON.stringify({{
    hook_event_name: eventName,
    session_id: ctx.sessionManager.getSessionId(),
    transcript_path: ctx.sessionManager.getSessionFile(),
    cwd: ctx.cwd,
    reason: event?.reason,
    aborted: event?.aborted,
  }});
  const child = spawn({json.dumps(str(command))}, ["capture", "--tool", "pi", "--event", eventName], {{
    stdio: ["pipe", "ignore", "ignore"],
  }});
  child.stdin.write(payload);
  child.stdin.end();
}}

export default function (pi: any) {{
  pi.on("agent_settled", async (event: {{ aborted?: boolean }}, ctx: any) => {{
    send("agent_settled", event, ctx);
  }});
  pi.on("session_shutdown", async (event: {{ reason?: string }}, ctx: any) => {{
    send("session_shutdown", event, ctx);
  }});
}}
""",
        encoding="utf-8",
    )


def _uninstall_pi(home_dir):
    extension = pi_extension_path(home_dir)
    if extension.is_file() and runtime.MARKER in extension.read_text(encoding="utf-8"):
        shutil.rmtree(extension.parent)


def _read_pi_commands(home_dir):
    found = []
    try:
        match = re.search(r'spawn\(("(?:[^"\\]|\\.)*")', pi_extension_path(home_dir).read_text(encoding="utf-8"))
        if match:
            found.append(json.loads(match.group(1)))
    except (OSError, UnicodeDecodeError, ValueError):
        pass
    return found


HARNESSES: tuple[HarnessSpec, ...] = (
    HarnessSpec(
        name="cursor",
        config_rel=(".cursor",),
        binary="cursor",
        check_writable=_check_cursor,
        write=write_cursor,
        uninstall=_uninstall_cursor,
        read_commands=_read_cursor_commands,
    ),
    HarnessSpec(
        name="claude-code",
        config_rel=(".claude",),
        binary="claude",
        check_writable=lambda home_dir: None,
        write=write_claude,
        uninstall=_uninstall_claude,
        read_commands=lambda home_dir: _read_json_hook_commands(home_dir / ".claude" / "settings.json"),
    ),
    HarnessSpec(
        name="codex",
        config_rel=(".codex",),
        binary="codex",
        check_writable=_check_codex,
        write=write_codex,
        uninstall=_uninstall_codex,
        read_commands=lambda home_dir: _read_json_hook_commands(home_dir / ".codex" / "hooks.json"),
    ),
    HarnessSpec(
        name="pi",
        config_rel=(".pi", "agent"),
        binary="pi",
        check_writable=_check_pi,
        write=write_pi,
        uninstall=_uninstall_pi,
        read_commands=_read_pi_commands,
    ),
)

HARNESS_BY_NAME: dict[str, HarnessSpec] = {spec.name: spec for spec in HARNESSES}
WRITERS = {spec.name: spec.write for spec in HARNESSES}


def present_tools():
    home_dir = runtime.home()
    found = []
    for spec in HARNESSES:
        if spec.config_path(home_dir).exists() or shutil.which(spec.binary):
            found.append(spec.name)
    return found


def check_writable(tool, home_dir):
    """Refuse before anything is written, so install changes all of the tools or none."""
    spec = HARNESS_BY_NAME.get(tool)
    if spec is not None:
        spec.check_writable(home_dir)


def hooked_commands(home_dir):
    """The executables the hooks we marked run today, from each tool's files."""
    found = []
    # Preserve Claude/Codex then Cursor then Pi ordering.
    for name in ("claude-code", "codex", "cursor", "pi"):
        found.extend(HARNESS_BY_NAME[name].read_commands(home_dir))
    return [Path(item) for item in found if item]


def hooked_clones(home_dir):
    """Clones whose bin/agent-memory the hooks still run: where the old state may be."""
    clones = []
    for command in hooked_commands(home_dir):
        if command.name == "agent-memory" and command.parent.name == "bin":
            clone = command.parent.parent
            if local_state.is_clone(clone) and clone not in clones:
                clones.append(clone)
    return clones


def prompt_yes_no(label, default_no=True):
    if not sys.stdin.isatty():
        raise SystemExit("re-run in a terminal, or pass --yes with explicit flags")
    suffix = "[y/N]" if default_no else "[Y/n]"
    answer = input(f"{label} {suffix} ").strip().lower()
    if not answer:
        return not default_no
    return answer in {"y", "yes"}


def install(args):
    tools = present_tools()
    if not tools and not args.git_repo:
        raise SystemExit("no Cursor, Claude Code, Codex, or Pi install was found (pass --git-repo for repo-only setup)")

    home_dir = runtime.home()
    command = runtime.hook_bin()
    # Clones whose bin/agent-memory the editor hooks run before this install
    # rewrites them: their own git hooks are likely to run it too.
    old_clones = hooked_clones(home_dir)
    write = False
    if tools:
        for tool in tools:
            check_writable(tool, home_dir)
        print("This will write capture hooks for:")
        for tool in tools:
            print(f"  {tool}")
        print(f"They run {command}.")
        print("Hooks this tool wrote are updated where they are. Other hooks in those files are left in place.")
        try:
            stale, _unread = editor_mcp.stale_stdio(home_dir, command, editor_mcp.read_record())
        except server_client.ConfigError:
            stale = []
        for tool, names in stale:
            print(f"The MCP entry {', '.join(names)} that connect --editor wrote in {editor_mcp.display(tool, home_dir)} runs {command} too.")
        if not args.yes:
            if not sys.stdin.isatty():
                raise SystemExit("re-run in a terminal, or pass --yes")
            answer = input("Write these hooks? [y/N] ").strip().lower()
            write = answer in {"y", "yes"}
            if not write:
                print("editor hooks left unchanged")
        else:
            write = True
        if write:
            # The hooks may still run an old clone's bin/agent-memory. Its
            # inbox and outbox move here before the hooks stop pointing at it.
            if not os.environ.get("AGENT_MEMORY_DIR"):
                for clone in old_clones:
                    runtime.move_state(clone)
            for tool in tools:
                WRITERS[tool](home_dir, command)
                print(f"wrote {tool}")
            # The MCP entry connect --editor wrote runs the same command: it follows a move too.
            try:
                done, failed = editor_mcp.repoint_stdio(home_dir, command)
            except (server_client.ConfigError, OSError) as error:
                done, failed = [], [("the editors", error)]
            for tool, path, names in done:
                print(f"pointed the MCP entry {', '.join(names)} in {tool} ({path}) at {command}")
            for tool, error in failed:
                print(f"the MCP entry in {tool} was left as it was: {error}")

    if args.git_repo:
        repo_path = Path(args.git_repo).resolve()
        if not repo_path.is_dir():
            raise SystemExit(f"not a directory: {repo_path}")
        if runtime.run(["git", "rev-parse", "--is-inside-work-tree"], str(repo_path)) != "true":
            raise SystemExit(f"not a git repository: {repo_path}")

        want_git = False
        auto_ap = False
        if args.yes:
            gh = getattr(args, "install_git_hooks", None)
            if gh is None:
                raise SystemExit("with --yes --git-repo, pass --install-git-hooks true|false")
            want_git = gh == "true"
            aa = getattr(args, "install_auto_approve", None)
            auto_ap = aa == "true" if aa is not None else False
        else:
            print()
            print("Git hooks: after each commit or merge, file an inbox bundle for this repo")
            print(f"  ({repo_path})")
            want_git = prompt_yes_no(
                "Install post-commit and post-merge hooks here?",
                default_no=True,
            )
            if want_git:
                auto_ap = prompt_yes_no(
                    "Auto-approve those memories (skip review UI)?",
                    default_no=True,
                )
            else:
                auto_ap = False

        if want_git:
            hooks_dir = git_hooks.write_git_hooks(str(repo_path), command)
            print(f"wrote git hooks in {hooks_dir}")
        else:
            git_hooks.remove_git_hooks(str(repo_path))
        updates = {"git_hooks": want_git, "auto_approve": auto_ap}
        repo.write_repo_config(str(repo_path), updates)
        print(f"repo policy: {repo.repo_policy_path(repo_path)}")

    # Last, once every hook this run writes is written: git hooks in repos we
    # know of that still run another agent-memory.
    known = list(git_hooks.read_git_hooks_record()) + [str(clone) for clone in old_clones]
    for repo_s, stale in git_hooks.repoint_git_hooks(command, known, rewrite=write).items():
        for runs in sorted({str(runs) for runs in stale.values()}):
            print(
                f"Git hooks in {repo_s} still run {runs}. "
                f"Run `agent-memory config {repo_s} --git-hooks true` to point them at {command}."
            )
    return 0


def config_cmd(args):
    repo_path = Path(args.repo).resolve()
    if not repo_path.is_dir():
        raise SystemExit(f"not a directory: {repo_path}")
    if runtime.run(["git", "rev-parse", "--is-inside-work-tree"], str(repo_path)) != "true":
        raise SystemExit(f"not a git repository: {repo_path}")
    repo_s = str(repo_path)

    def snapshot():
        c = repo.read_repo_config(repo_s)
        return {
            "repo": repo_s,
            "git_hooks_config": c.get("git_hooks", False),
            "git_hooks_installed": git_hooks.git_hooks_installed(repo_s),
            "auto_approve": c.get("auto_approve", False),
            "capture": c.get("capture", True),
        }

    gh_arg = getattr(args, "git_hooks", None)
    mut = args.auto_approve is not None or gh_arg is not None
    if not mut:
        show = snapshot()
        if getattr(args, "json_out", False):
            print(json.dumps(show, indent=2))
        else:
            print(f"repo: {repo_s}")
            print(f"git_hooks (config): {show['git_hooks_config']}")
            print(f"git_hooks (installed): {show['git_hooks_installed']}")
            print(f"auto_approve: {show['auto_approve']}")
            print(f"capture: {show['capture']}")
            stale_dir = git_hooks.git_hooks_in_cursor_folder(repo_s)
            if stale_dir is not None:
                print(
                    f"The git hooks are files in {stale_dir}, which Cursor manages and can rebuild without them. "
                    f"Run `agent-memory config {repo_s} --git-hooks true` to move them out."
                )
        return 0

    updates = {}
    if args.auto_approve is not None:
        updates["auto_approve"] = args.auto_approve == "true"
    if gh_arg is not None:
        updates["git_hooks"] = gh_arg == "true"
        if gh_arg == "true":
            hooks_dir = git_hooks.write_git_hooks(repo_s)
            print(f"wrote git hooks in {hooks_dir}")
        else:
            git_hooks.remove_git_hooks(repo_s)
            print("removed agent-memory git hooks (post-commit, post-merge)")
    if updates:
        repo.write_repo_config(repo_s, updates)
        print(f"updated {repo.repo_policy_path(repo_path)}")

    show = snapshot()
    if getattr(args, "json_out", False):
        print(json.dumps(show, indent=2))
    else:
        print(f"git_hooks (config): {show['git_hooks_config']}")
        print(f"git_hooks (installed): {show['git_hooks_installed']}")
        print(f"auto_approve: {show['auto_approve']}")
    return 0


def uninstall(args):
    home_dir = runtime.home()
    for spec in HARNESSES:
        spec.uninstall(home_dir)
    print("removed agent-memory hooks")

    # Keep going on an error: the other repos and the MCP entries below are removed either way.
    try:
        recorded = list(git_hooks.read_git_hooks_record())
    except SystemExit as error:
        print(f"git hooks left in place: {error}")
        recorded = []
    for repo_s in recorded:
        try:
            git_hooks.remove_git_hooks(repo_s)
            print(f"removed agent-memory git hooks (post-commit, post-merge) for {repo_s}")
        except (SystemExit, OSError) as error:
            print(f"git hooks for {repo_s} left in place: {error}")

    try:
        removed = editor_mcp.remove_all(home_dir)
    except (editor_mcp.EditorError, server_client.ConfigError) as error:
        raise SystemExit(f"MCP entries left in place: {error}") from None
    for tool, path, names, ids in removed:
        print(f"removed MCP {', '.join(names)} from {tool} ({path})")
        for server, token_id in ids:
            print(f"  its read token stays valid until revoked, on {server}: agent-memory-server token revoke {token_id}")

    held = mcp_local.read_token_entries()
    if held:
        mcp_local.save_read_tokens({})
        print(f"removed {mcp_local.read_tokens_path()}")
        for url, entry in sorted(held.items()):
            if entry.get("minted") and entry.get("token_id"):
                print(f"  agent-memory mcp's read token stays valid until revoked, on {url}: agent-memory-server token revoke {entry['token_id']}")
    return 0

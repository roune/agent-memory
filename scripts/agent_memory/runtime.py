"""Runtime paths, JSON/log I/O, subprocess runner, CLI version, and hook binary discovery.

Layer 1 of the agent_memory package: depends only on stdlib and Layer 0
(local_state, memory_rules).
"""

import importlib.metadata
import json
import os
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tomllib
from datetime import datetime, timezone
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import local_state  # noqa: E402
import memory_rules  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
# Optional explicit override; None means resolve Path.home() dynamically on every call.
HOME = None

# The name on PyPI, which uv and pipx also name the tool after. Every metadata
# lookup and install hint uses it. agent_memory_server keeps its own copy.
DIST = "roune-agent-memory"
INSTALL_HINT = (
    f"`uv tool install {DIST}`, "
    "or `uv tool install git+https://github.com/roune/agent-memory` for the unreleased main"
)
WINDOWS_MESSAGE = (
    "agent-memory runs on macOS, Linux and WSL 2. On Windows, install it inside WSL: "
    "https://github.com/roune/agent-memory/blob/main/docs/deploy.md#windows-wsl-2"
)
# The clone's own wrapper. Hooks point here only when install runs from a clone
# without a tool install; see hook_bin().
BIN = ROOT / "bin" / "agent-memory"
PORT_START = 4173
KINDS = memory_rules.KINDS
DOMAINS = memory_rules.DOMAINS
RECORDS = memory_rules.RECORDS
END_EVENTS = {"session-end", "sessionend", "session_shutdown"}
MARKER = "agent-memory-hook"
GIT_HOOK_MARKER = "agent-memory-git-hook"
# The tool a note is filed under: no harness wrote it.
NOTE_TOOL = "note"


def package_dir():
    """Directory of the installed agent_memory package (contains __main__.py)."""
    return Path(__file__).resolve().parent


def home():
    """Current user's home directory, read dynamically unless HOME is overridden."""
    if HOME is not None:
        return Path(HOME)
    return Path.home()


def store_root():
    """inbox/, outbox/, review.json and capture.log: the XDG data directory, or AGENT_MEMORY_DIR."""
    return local_state.root()


def inbox_root():
    return store_root() / "inbox"


def session_dir(tool, session_id):
    return inbox_root() / tool / session_id


def now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def log(message):
    path = store_root() / "capture.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"{now()} {message}\n")


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise SystemExit(f"{path} is not JSON ({error}). Left it unchanged.") from error


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def git(command, cwd):
    """Run a command and never raise for a missing program (gh is optional)."""
    try:
        return subprocess.run(command, cwd=cwd, text=True, capture_output=True, check=False)
    except FileNotFoundError as error:
        return subprocess.CompletedProcess(command, 127, "", str(error))


def run(command, cwd=None):
    result = git(command, cwd)
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def ok(command, cwd):
    return git(command, cwd).returncode == 0


def sh_quote(value):
    return "'" + str(value).replace("'", "'\\''") + "'"


def first_word(command):
    try:
        words = shlex.split(command)
    except ValueError:
        return ""
    return words[0] if words else ""


def cli_version():
    """This CLI's version: the installed package's, or pyproject.toml in a clone with no install."""
    try:
        return importlib.metadata.version(DIST)
    except importlib.metadata.PackageNotFoundError:
        with open(ROOT / "pyproject.toml", "rb") as handle:
            return tomllib.load(handle)["project"]["version"]


def path_without_own_env():
    """PATH minus the folder of the environment this code runs in.

    uvx and `pipx run` put their temporary environment's bin first on PATH, so
    a plain which() finds the cached copy itself. A tool install, pipx install
    or Homebrew puts a link in another folder (~/.local/bin, $(brew --prefix)/bin),
    which stays. The price: a pip install into an activated venv is refused too,
    because its bin is the running environment's own.
    """
    own = os.path.realpath(sysconfig.get_path("scripts"))
    keep = [entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry and os.path.realpath(entry) != own]
    return os.pathsep.join(keep)


def lasting_agent_memory():
    """The agent-memory on PATH that isn't this run's own temporary environment, or None."""
    return shutil.which("agent-memory", path=path_without_own_env())


def lasting_command(command):
    """Refuse a command that won't be there when a hook fires: a uvx or pipx run.

    The clone's own bin/agent-memory is fine. Otherwise the running file must be
    the agent-memory on PATH, which is what a tool install or Homebrew gives.
    """
    if command == BIN:
        return command
    found = lasting_agent_memory()
    try:
        if found and os.path.samefile(found, sys.argv[0]):
            return command
    except OSError:
        pass
    if found:
        why = f"this is {command}; `agent-memory` on PATH is {found}"
    else:
        why = f"this is {command}, and no `agent-memory` that lasts is on PATH"
    raise SystemExit(
        f"{why}. Hooks that point at this run could break when it is cleaned up, so nothing was written. "
        f"Install the CLI first with {INSTALL_HINT}, then run this command again."
    )


def hook_bin():
    """The command the hooks run: the agent-memory that is running install.

    A tool install (uv tool install) runs as a console script named
    agent-memory, so the hooks get that path as it was called, without
    resolving links: ~/.local/bin/agent-memory stays put across upgrades. Run
    from a clone (bin/agent-memory, or python3 scripts/agent_memory), they
    get the clone's bin/agent-memory, as before.
    """
    called = Path(sys.argv[0])
    if called.name == "agent-memory" and called.is_file():
        return lasting_command(Path(os.path.abspath(called)))
    if BIN.is_file():
        return BIN
    # python -m agent_memory, or a script run by path: the command is the one on
    # PATH, found without this run's own temporary environment.
    found = lasting_agent_memory()
    if found:
        return Path(os.path.abspath(found))
    raise SystemExit(
        "could not find the agent-memory command for the hooks to run. Install it with "
        f"{INSTALL_HINT}, then run `agent-memory install` again."
    )


def move_state(old_root):
    """The one-time move of old_root's inbox/, outbox/ and the rest (local_state). It never stops a command."""
    new_root = store_root()
    try:
        moved, left = local_state.move(old_root, new_root)
    except OSError as error:
        print(f"agent-memory: could not move the state in {old_root} to {new_root}: {error}", file=sys.stderr)
        return
    lines = [f"moved {source} to {target}" for source, target in moved]
    lines += [f"left {source} where it is: {reason}" for source, reason in left]
    for line in lines:
        print(f"agent-memory: {line}", file=sys.stderr)
        try:
            log(line)
        except OSError:
            pass


def move_old_state():
    """State that sits where it was before the move: in this clone, or in AGENT_MEMORY_DIR's data/."""
    override = os.environ.get("AGENT_MEMORY_DIR")
    if override:
        move_state(Path(override))
        return
    try:
        local_state.ensure_root()
    except OSError as error:
        print(f"agent-memory: could not create {store_root()}: {error}", file=sys.stderr)
        return
    if local_state.is_clone(ROOT):
        move_state(ROOT)
    # Clones moved from before: an older CLI there (a git hook in a repo not
    # set up again) may have filed new bundles since.
    for old in local_state.recorded(store_root()):
        if old != ROOT and local_state.is_clone(old):
            move_state(old)

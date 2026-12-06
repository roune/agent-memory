"""`agent-memory setup`: the server in Docker for a tool install, with no clone. Standard library only.

It does what ./scripts/setup does in a clone. It runs the published image
instead of building one, from a folder that holds compose.yaml, .env and
data/ together: ${XDG_DATA_HOME:-~/.local/share}/agent-memory/server/, or the
folder --dir names, which ~/.config/agent-memory/setup remembers.

That is the default server, on port 8765. `--name <name> --port <port>` runs
another one beside it: its own folder (server-<name>/), compose project
(agent-memory-server-<name>), data/, Qdrant and port. The record keeps each
named server's folder and port, so a rerun needs only --name.

The order is strict. Every check runs first and writes nothing: Docker works,
no newer server's compose.yaml is there, and the port is free or already ours.
Only then does it write compose.yaml (the copy in agent_memory_assets),
.setup.json, data/ and .env, pull, start, wait for /v1/health, and point the
CLI at the server. A refusal leaves every file as it was.

It never runs `docker compose down -v` and never deletes anything in data/.
Rerunning it is the upgrade step: it rewrites compose.yaml for this CLI's
version, keeps .env and data/, pulls and restarts.

Every Docker call goes through one runner (argv in, returncode, stdout and
stderr out), and the health check and the port probe are passed in too, so
the tests need no Docker and no server.
"""

import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

import agent_memory_assets
import editors
import local_state
import server_client

# A fixed project name keeps setup's containers apart from a clone's, which
# compose names after the clone's folder. A named server adds -<name>.
PROJECT = "agent-memory-server"
URL = "http://127.0.0.1:8765"
PORT = server_client.DEFAULT_PORT
# The names that reach the same server; compose.yaml allows both hosts.
SAME_SERVER = {URL, "http://localhost:8765"}
# A named server's name: a short, lower-case word, which becomes part of a
# folder and a compose project name. The CLI's server names follow the same rule.
NAME = server_client.SERVER_NAME
HEALTH_TIMEOUT = 120
LOG_LINES = 40
SIDECAR = ".setup.json"
RECORD = "setup"
COMPOSE = "compose.yaml"
# Docker's words for a bind mount it can't make: Docker Desktop's file sharing,
# and snap Docker, which can't see hidden folders under $HOME.
MOUNT_ERRORS = (
    "mounts denied",
    "is not shared from the host",
    "error while creating mount source path",
    "bind source path does not exist",
    "invalid mount config",
)
DOCKER_HINT = "Docker Desktop, OrbStack or colima on macOS, or Docker Engine on Linux and in WSL"


class SetupFailed(Exception):
    """A check refused, or a step failed. The text is one line that says what to do next."""


@dataclass
class Ran:
    returncode: int
    stdout: str = ""
    stderr: str = ""


def run_docker(argv, env=None):
    """The real runner: argv in, Ran out. Output is captured, never streamed. env, when given, replaces the environment."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, errors="replace", env=env)
    except OSError as error:
        return Ran(127, "", str(error))
    return Ran(done.returncode, done.stdout, done.stderr)


def run_docker_stream(argv, env=None):
    """Interactive runner: inherits stdout/stderr so `docker compose pull` and `logs` stream live."""
    try:
        done = subprocess.run(argv, env=env)
    except OSError as error:
        return Ran(127, "", str(error))
    return Ran(done.returncode, "", "")


def health_ok(url=URL):
    """True when url's /v1/health answers with JSON."""
    try:
        server_client.Client(url, timeout=2.0).health()
    except (server_client.ServerError, server_client.ServerUnreachable):
        return False
    return True


def fetch_health(url=URL):
    """url's /v1/health answer as a dict, or None when it can't be read."""
    try:
        health = server_client.Client(url, timeout=2.0).health()
    except (server_client.ServerError, server_client.ServerUnreachable):
        return None
    return health if isinstance(health, dict) else None


def probe_port(url=URL):
    """Who answers on the port: "agent-memory" for a health answer, "other" for any listener, else None."""
    if health_ok(url):
        return "agent-memory"
    host, _, port = url.split("//", 1)[1].partition(":")
    try:
        with socket.create_connection((host, int(port or 80)), timeout=1.0):
            return "other"
    except OSError:
        return None


def interactive():
    return sys.stdin.isatty() and sys.stdout.isatty()


@dataclass
class Deps:
    """What setup calls outside itself. The tests replace each of these."""

    version: str
    run: Callable = run_docker
    stream: Callable = None
    which: Callable = shutil.which
    health: Callable = health_ok
    health_answer: Callable = fetch_health
    port_holder: Callable = probe_port
    sleep: Callable = time.sleep
    clock: Callable = time.monotonic
    now: Callable = datetime.now
    interactive: Callable = interactive
    ask: Callable = input
    present_tools: Callable = lambda: []
    # connect --editor for these tools; returns its exit code.
    connect_editors: Callable = None
    is_lasting: Callable = None
    editor_connected: Callable = None
    read_identity: Callable = None
    write_identity: Callable = None
    suggest_identity: Callable = None
    out: Callable = print

    def err(self, line):
        self.out(line, file=sys.stderr)


# The server: which one, and its folder.


@dataclass
class Instance:
    """One server setup runs. name is "" for the default one on 8765."""

    name: str
    port: int
    folder: Path
    chosen: bool = False  # --dir named the folder
    moved: bool = False  # a named server's port differs from the one recorded
    old_port: int = 0  # the recorded port, when moved

    @property
    def project(self):
        return f"{PROJECT}-{self.name}" if self.name else PROJECT

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    @property
    def label(self):
        return f"the agent-memory server {self.name}" if self.name else "the agent-memory server"

    @property
    def command(self):
        """The setup command that reruns this server."""
        return f"agent-memory setup --name {self.name}" if self.name else "agent-memory setup"


def default_dir(name=""):
    """${XDG_DATA_HOME:-~/.local/share}/agent-memory/server, or server-<name> for a named server.

    AGENT_MEMORY_DIR is the CLI's state, and doesn't move it."""
    return local_state.default_root() / (f"server-{name}" if name else "server")


def record_path():
    return server_client.config_dir() / RECORD


def dir_key(name):
    return f"dir.{name}" if name else "dir"


def recorded_dir(name="", record=None):
    """The folder an earlier run recorded for that server, or None."""
    record = server_client.setup_record() if record is None else record
    found = record.get(dir_key(name), "")
    return Path(found) if found and os.path.isabs(found) else None


def pick_dir(flag, name=""):
    """(folder, whether --dir chose it). --dir wins, then the remembered folder, then the default."""
    if flag:
        return Path(os.path.abspath(os.path.expanduser(flag))), True
    return recorded_dir(name) or default_dir(name), False


def remember(instance):
    """Record the folder --dir chose, and a named server's folder and port. Every other line stays."""
    record = server_client.setup_record()
    want = {}
    if instance.name:
        want = {dir_key(instance.name): str(instance.folder), f"port.{instance.name}": str(instance.port)}
    elif instance.chosen:
        want = {"dir": str(instance.folder)}
    if all(record.get(key) == value for key, value in want.items()):
        return
    record.update(want)
    path = record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Written by agent-memory setup: each server's folder, and a named server's port."]
    lines += [f"{key} = {value}" for key, value in sorted(record.items())]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def same_folder(one, other):
    """True when two paths name one folder: the same file when both exist (so case and links don't matter), else the same real path."""
    one, other = Path(one), Path(other)
    if one.exists() and other.exists():
        try:
            return os.path.samefile(one, other)
        except OSError:
            pass
    return os.path.realpath(one) == os.path.realpath(other)


def live(folder):
    """A recorded server still exists while its folder holds compose.yaml. A deleted folder frees its name and port."""
    return (Path(folder) / COMPOSE).exists()


def recorded_servers(record):
    """{name: (folder, port)} for each named server in the record, live or not."""
    return {
        name: (recorded_dir(name, record) or default_dir(name), port)
        for name, port in server_client.recorded_ports(record).items()
    }


def refuse_a_taken_folder(name, folder, record):
    """Another server's folder can't be this one's: two stacks on one data/ would share Qdrant's storage."""
    others = {"": recorded_dir("", record) or default_dir()} if name else {}
    for other, (other_folder, _port) in recorded_servers(record).items():
        if other != name and live(other_folder):
            others[other] = other_folder
    for other, other_folder in others.items():
        if same_folder(other_folder, folder):
            which = f"the server {other}" if other else "the default server"
            mine = f"--name {name}" if name else "the default server"
            raise SetupFailed(f"{folder} is {which}'s folder. Pass --dir with another folder for {mine}.")


def pick_instance(options):
    """The server these options name, or SetupFailed. Checks only the options and the record; writes nothing."""
    name = (getattr(options, "name", "") or "").strip()
    port = getattr(options, "port", None)
    lifecycle = bool(
        getattr(options, "status", False)
        or getattr(options, "stop", False)
        or getattr(options, "logs", False)
    )
    if lifecycle and port is not None:
        raise SetupFailed("--port doesn't go with --status, --stop, or --logs.")
    if not name:
        if port is not None:
            raise SetupFailed(
                f"--port goes with --name: the default server keeps {PORT}. Run agent-memory setup --name <name> "
                "--port <port> for another server beside it."
            )
        folder, chosen = pick_dir(options.dir)
        if not options.print_dir and not lifecycle:
            refuse_a_taken_folder("", folder, server_client.setup_record())
        return Instance("", PORT, folder, chosen)
    if name == "default":
        raise SetupFailed("default is the server agent-memory setup starts without --name. Leave --name out to use it.")
    if not NAME.fullmatch(name):
        raise SetupFailed(
            f"{name!r} can't name a server: use lower-case letters, digits and -, starting with a letter or digit, "
            "at most 32 characters."
        )
    record = server_client.setup_record()
    folder, chosen = pick_dir(options.dir, name)
    recorded = server_client.recorded_ports(record).get(name)
    if options.print_dir or lifecycle:
        return Instance(name, recorded or 0, folder, chosen)
    if port is None:
        if recorded is None:
            raise SetupFailed(f"A new server needs a port: agent-memory setup --name {name} --port <port>.")
        port = recorded
    if not 1024 <= port <= 65535:
        raise SetupFailed(f"--port must be from 1024 to 65535, not {port}.")
    if port == PORT:
        raise SetupFailed(f"{PORT} is the default server's port. Pick another one for {name}.")
    for other, (other_folder, other_port) in recorded_servers(record).items():
        if other != name and other_port == port and live(other_folder):
            raise SetupFailed(f"Port {port} is recorded for the server {other}. Pick another one, or run agent-memory setup --list.")
    refuse_a_taken_folder(name, folder, record)
    instance = Instance(name, port, folder, chosen)
    instance.moved = recorded is not None and recorded != port
    instance.old_port = recorded if instance.moved else 0
    return instance


# Step 3: what's in the folder now.


@dataclass
class Found:
    compose: bytes = None  # the current compose.yaml, or None
    sidecar: dict = None  # .setup.json, or None when missing or unreadable
    env: bytes = None  # the current .env, or None

    @property
    def ours(self):
        """setup wrote this compose.yaml: its hash is the one .setup.json recorded."""
        if self.compose is None or not self.sidecar:
            return False
        return self.sidecar.get("compose_sha256") == sha256(self.compose)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read_folder(folder):
    if folder.exists() and not folder.is_dir():
        raise SetupFailed(f"{folder} is a file, not a folder. Pass --dir with a folder for the server.")
    found = Found()
    compose = folder / COMPOSE
    try:
        if compose.exists():
            found.compose = compose.read_bytes()
    except OSError as error:
        raise SetupFailed(f"Could not read {compose}: {error.strerror}. Fix its permissions, then run agent-memory setup again.") from None
    # .env too, so one that can't be read refuses here, before compose.yaml is touched.
    env = folder / ".env"
    try:
        if env.exists():
            found.env = env.read_bytes()
    except OSError as error:
        raise SetupFailed(f"Could not read {env}: {error.strerror}. Fix it, then run agent-memory setup again.") from None
    try:
        sidecar = json.loads((folder / SIDECAR).read_text(encoding="utf-8"))
        found.sidecar = sidecar if isinstance(sidecar, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        found.sidecar = None
    return found


# Step 4: no downgrade.


def version_tuple(value):
    """'0.2.0' -> (0, 2, 0); None for anything else, such as 'dev' or '0.2.0rc1'."""
    if not isinstance(value, str) or not re.fullmatch(r"\d+(\.\d+)*", value):
        return None
    return tuple(int(part) for part in value.split("."))


def check_downgrade(found, folder, version, force, deps):
    """Refuse to run an older image on data a newer one may have written. Reports a pin it can't compare."""
    if found.compose is None:
        return
    compose = folder / COMPOSE
    pinned = agent_memory_assets.pins(found.compose.decode("utf-8", errors="replace"))
    if len(pinned) != 1:
        deps.out(f"{compose} pins no {agent_memory_assets.IMAGE} version setup can read, so its version is unknown. Going on.")
        return
    old, new = version_tuple(pinned[0]), version_tuple(version)
    if old is None or new is None:
        deps.out(f"{compose} pins the server at {pinned[0]}, and this CLI is {version}: setup can't compare them. Going on.")
        return
    if old > new and not force:
        raise SetupFailed(
            f"{compose} runs the server at {pinned[0]}, newer than this CLI ({version}), and an older server may not read "
            "its data. Upgrade the CLI, then run agent-memory setup again, or pass --force to go back anyway."
        )
    if old > new:
        deps.out(f"{compose} ran the server at {pinned[0]}. Going back to {version}, because of --force.")


# Steps 1 and 5: Docker, and who holds the port.


def compose_argv(instance, *command):
    # -f stops compose from searching parent folders; --project-directory makes
    # it read this folder's .env.
    folder = instance.folder
    return ["docker", "compose", "-p", instance.project, "-f", str(folder / COMPOSE), "--project-directory", str(folder), *command]


def compose_env(instance):
    """The environment for a compose call: this one's, with AGENT_MEMORY_PORT set to the server's port.

    A variable in the environment beats .env, so an AGENT_MEMORY_PORT exported
    in the shell would otherwise move whichever server setup starts."""
    return {**os.environ, "AGENT_MEMORY_PORT": str(instance.port)}


def compose(instance, deps, *command):
    return deps.run(compose_argv(instance, *command), env=compose_env(instance))


def check_docker(deps):
    if not deps.which("docker"):
        raise SetupFailed(f"Docker is not installed. Install {DOCKER_HINT}, then run agent-memory setup again.")
    if deps.run(["docker", "compose", "version"]).returncode != 0:
        raise SetupFailed(
            "docker compose doesn't work. Install the Docker Compose plugin (Docker Desktop and OrbStack include it), "
            "then run agent-memory setup again."
        )
    if deps.run(["docker", "info", "--format", "{{.ServerVersion}}"]).returncode != 0:
        raise SetupFailed(
            f"Docker is installed, but its daemon isn't running. Start {DOCKER_HINT}, then run agent-memory setup again."
        )


def compose_projects(deps):
    """[(name, status, [config files])] for each compose project, running or stopped."""
    # -a: a stopped project still owns its containers, and up -d from here would recreate them.
    ran = deps.run(["docker", "compose", "ls", "-a", "--format", "json"])
    if ran.returncode != 0:
        raise SetupFailed("docker compose ls failed, so setup can't tell what runs on the server's port. Check Docker, then run agent-memory setup again.")
    text = ran.stdout.strip()
    if not text:
        return []
    try:
        listed = json.loads(text)
    except json.JSONDecodeError:
        listed = None
    if not isinstance(listed, list) or not all(isinstance(item, dict) for item in listed):
        raise SetupFailed(
            "docker compose ls answered with something setup can't read, so it can't tell what runs on the server's port. "
            "Update Docker Compose, then run agent-memory setup again."
        )
    projects = []
    missing = False
    for item in listed:
        files = [part.strip() for part in str(item.get("ConfigFiles") or "").split(",") if part.strip()]
        missing = missing or "ConfigFiles" not in item
        projects.append((str(item.get("Name") or ""), str(item.get("Status") or ""), files))
    if missing:
        # Compose before 2.4 lists no ConfigFiles. Its containers carry them in a label.
        labelled = config_files_from_labels(deps)
        projects = [(name, status, files or labelled.get(name, [])) for name, status, files in projects]
    return projects


def config_files_from_labels(deps):
    """{project: [config files]} from the compose labels on every container, running or stopped. {} when docker ps fails."""
    ran = deps.run(
        ["docker", "ps", "-a", "--format", '{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.project.config_files"}}']
    )
    if ran.returncode != 0:
        return {}
    found = {}
    for line in ran.stdout.splitlines():
        name, _, files = line.partition("\t")
        listed = [part.strip() for part in files.split(",") if part.strip()]
        if name.strip() and listed:
            found.setdefault(name.strip(), listed)
    return found


def is_running(status):
    return "running" in status.lower()


def refuse_other_project(instance, status, files):
    """Our project name, from files that aren't this folder's compose.yaml. Says how to stop it, never looping."""
    project, folder = instance.project, instance.folder
    state = "runs" if is_running(status) else "exists, stopped,"
    if not files:
        raise SetupFailed(
            f"The {project} compose project {state} in another folder, and starting it here would replace its "
            f"containers. Remove it with `docker compose -p {project} down`, then run {instance.command} again."
        )
    down = shlex.join(["docker", "compose", "-p", project, *[part for path in files for part in ("-f", path)], "down"])
    where = Path(files[0]).parent
    real_files = {os.path.realpath(path) for path in files}
    # --dir helps only when that folder's own compose.yaml is what runs. Otherwise
    # (compose.team.yaml, say, or this very folder through another file) it would refuse again.
    if os.path.realpath(where) != os.path.realpath(folder) and os.path.realpath(where / COMPOSE) in real_files:
        raise SetupFailed(
            f"The {project} compose project {state} in {where}, and starting it here would replace its containers. "
            f"Run {instance.command} --dir {shlex.quote(str(where))} to keep using that folder, or remove it with `{down}`."
        )
    raise SetupFailed(
        f"The {project} compose project {state} from {', '.join(files)}, which setup doesn't manage, and starting it "
        f"here would replace its containers. Remove it with `{down}`, then run {instance.command} again."
    )


def port_owner(port, deps):
    """The compose project of the container that publishes port, or "" when there is none or Docker doesn't say.

    docker compose ls doesn't show ports, so this asks docker ps."""
    ran = deps.run(["docker", "ps", "--filter", f"publish={port}", "--format", '{{.Label "com.docker.compose.project"}}'])
    if ran.returncode != 0:
        return ""
    return next((line.strip() for line in ran.stdout.splitlines() if line.strip()), "")


def check_port(instance, deps):
    """The server's port must be free, or held by this folder's own project, which setup then restarts."""
    own = os.path.realpath(instance.folder / COMPOSE)
    projects = compose_projects(deps)
    for name, status, files in projects:
        if name != instance.project and any(os.path.realpath(path) == own for path in files):
            raise SetupFailed(
                f"The {name} compose project runs from {instance.folder}, so this folder belongs to another server. "
                f"Pass --dir with another folder, or stop it with `docker compose -p {name} down`."
            )
        if name != instance.project:
            continue
        if any(os.path.realpath(path) == own for path in files):
            # Its own project holds the port, unless the port moves: then the new one must be free.
            if not instance.moved:
                return
            break
        refuse_other_project(instance, status, files)
    holder = deps.port_holder(instance.url)
    if holder == "agent-memory":
        owner = port_owner(instance.port, deps)
        others = [f"{name} in {Path(files[0]).parent}" if files else name for name, status, files in projects if is_running(status)]
        running = f" Running compose projects: {', '.join(others)}." if others else ""
        if owner == PROJECT or owner.startswith(f"{PROJECT}-"):
            raise SetupFailed(
                f"Another agent-memory server already answers on {instance.url}: setup's {owner} compose project. "
                "Pick another --port; agent-memory setup --list shows which server uses which port."
            )
        if owner:
            another = " or pick another --port," if instance.name else ""
            raise SetupFailed(
                f"Another agent-memory server already answers on {instance.url}: the {owner} compose project. "
                f"Stop it with `docker compose -p {owner} down`,{another} then run {instance.command} again."
            )
        raise SetupFailed(
            f"Another agent-memory server already answers on {instance.url}, most likely a clone's ./scripts/setup.{running} "
            f"Stop it with `docker compose down` in that clone, then run {instance.command} again."
        )
    if holder == "other":
        raise SetupFailed(
            f"Another program already listens on 127.0.0.1:{instance.port}. Stop it, then run {instance.command} again."
        )


# Steps 6 to 8: the writes.


def write_atomic(path, data, mode):
    temp = path.with_name(path.name + ".tmp")
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    os.chmod(temp, mode)
    os.replace(temp, path)


def make_folders(folder):
    """The folder, mode 0700 when setup creates it, and data/server and data/qdrant.

    The data folders must exist before Docker starts: on Linux Docker creates a
    missing bind folder owned by root, and the server couldn't write to it.
    """
    if not folder.exists():
        folder.parent.mkdir(parents=True, exist_ok=True)
        folder.mkdir(mode=0o700)
        os.chmod(folder, 0o700)
    for name in ("server", "qdrant"):
        (folder / "data" / name).mkdir(parents=True, exist_ok=True)


def backup_name(folder, now):
    stamp = now.strftime("%Y%m%d-%H%M%S")
    path = folder / f"{COMPOSE}.{stamp}.bak"
    count = 1
    while path.exists():
        path = folder / f"{COMPOSE}.{stamp}-{count}.bak"
        count += 1
    return path


def write_compose(folder, found, version, deps):
    """compose.yaml from the package, and .setup.json with its hash. A file setup didn't write is kept as a .bak first."""
    data = agent_memory_assets.compose_bytes()
    compose = folder / COMPOSE
    if found.compose is not None and not found.ours:
        backup = backup_name(folder, deps.now())
        os.replace(compose, backup)
        deps.out(
            f"Saved the {COMPOSE} setup didn't write as {backup}. Put your settings in {folder / '.env'} "
            "instead, such as AGENT_MEMORY_IMAGE or AGENT_MEMORY_EMBEDDER."
        )
    write_atomic(compose, data, 0o644)
    sidecar = {"version": version, "compose_sha256": sha256(data)}
    write_atomic(folder / SIDECAR, (json.dumps(sidecar, indent=2) + "\n").encode("utf-8"), 0o644)


def env_has(text, key):
    return re.search(rf"^\s*(?:export\s+)?{key}\s*=", text, re.MULTILINE) is not None


def write_env(instance, found):
    """.env, mode 0600, with the host's uid and gid added when missing. Every other line stays.

    A named server's .env also holds AGENT_MEMORY_PORT, so a docker compose
    command run by hand in its folder publishes the same port. A line with
    another port is replaced."""
    path = instance.folder / ".env"
    old = found.env or b""
    text = old.decode("utf-8", errors="replace")
    add = []
    # The server runs as you, so the files it writes in data/server are yours.
    if not env_has(text, "AGENT_MEMORY_UID"):
        add.append(f"AGENT_MEMORY_UID={os.getuid()}")
    if not env_has(text, "AGENT_MEMORY_GID"):
        add.append(f"AGENT_MEMORY_GID={os.getgid()}")
    changed = False
    if instance.name:
        line = f"AGENT_MEMORY_PORT={instance.port}"
        pattern = re.compile(r"^\s*(?:export\s+)?AGENT_MEMORY_PORT\s*=.*$", re.MULTILINE)
        if pattern.search(text):
            replaced = pattern.sub(line, text)
            changed = replaced != text
            text = replaced
        else:
            add.append(line)
    if not add and not changed and found.env is not None:
        os.chmod(path, 0o600)
        return
    data = text.encode("utf-8")
    if add:
        separator = b"\n" if data and not data.endswith(b"\n") else b""
        data += separator + ("\n".join(add) + "\n").encode("utf-8")
    write_atomic(path, data, 0o600)


def env_value(folder, key):
    """key's value as compose sees it: the environment first, then .env. Empty counts as unset, as ${KEY:-...} does."""
    if os.environ.get(key):
        return os.environ[key]
    try:
        text = (folder / ".env").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    found = ""
    for raw in text.splitlines():
        match = re.match(rf"^\s*(?:export\s+)?{key}\s*=(.*)$", raw)
        if match:
            value = match.group(1).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
                value = value[1:-1]
            found = value
    return found


def server_image(folder):
    """The image compose will run: AGENT_MEMORY_IMAGE when set, else the pin in the packaged compose.yaml."""
    pinned = agent_memory_assets.pins(agent_memory_assets.compose_text())
    return env_value(folder, "AGENT_MEMORY_IMAGE") or f"{agent_memory_assets.IMAGE}:{pinned[0]}"


# Steps 9 and 10: pull, start, wait.


def show_output(ran, deps, lines=20):
    shown = (ran.stderr or "").strip().splitlines() + (ran.stdout or "").strip().splitlines()
    for line in shown[-lines:]:
        deps.err(line)


def start(instance, deps):
    folder = instance.folder
    image = server_image(folder)
    deps.out(f"Pulling {image} and Qdrant. The first pull can take a few minutes.")
    if deps.stream is not None and deps.interactive():
        pulled = deps.stream(compose_argv(instance, "pull"), env=compose_env(instance))
    else:
        pulled = compose(instance, deps, "pull")
    if pulled.returncode != 0:
        show_output(pulled, deps)
        raise SetupFailed(
            f"docker compose pull failed for {image}. GHCR may be unreachable, or the image isn't public yet. "
            f"Check your network, then run {instance.command} again."
        )
    # compose can warn, not fail, when a pull fails for a service that also has build:.
    if deps.run(["docker", "image", "inspect", "--format", "{{.Id}}", image]).returncode != 0:
        show_output(pulled, deps)
        raise SetupFailed(
            f"{image} isn't on this machine after the pull. GHCR may be unreachable, or the image isn't public yet. "
            f"Check your network, then run {instance.command} again."
        )
    # --no-build: the packaged file keeps build: . for clones, and this folder has no Dockerfile.
    started = compose(instance, deps, "up", "-d", "--no-build")
    if started.returncode != 0:
        show_output(started, deps)
        said = f"{started.stderr}\n{started.stdout}".lower()
        if any(words in said for words in MOUNT_ERRORS):
            raise SetupFailed(
                f"Docker couldn't mount {folder / 'data'}. Snap-installed Docker can't mount hidden folders under your "
                f"home, and Docker Desktop mounts only the folders it shares. Run {instance.command} --dir with a folder "
                f"Docker can see, such as ~/agent-memory-server{'-' + instance.name if instance.name else ''}."
            )
        raise SetupFailed(f"docker compose up failed; its output is above. Fix the cause, then run {instance.command} again.")


def wait_for_health(instance, deps):
    url = instance.url
    deps.out(f"Waiting for {url}/v1/health, for up to {HEALTH_TIMEOUT} seconds.")
    deadline = deps.clock() + HEALTH_TIMEOUT
    while not deps.health(url):
        if deps.clock() >= deadline:
            deps.err("Recent logs from the server and Qdrant:")
            show_output(compose(instance, deps, "logs", "--tail", str(LOG_LINES), "server", "qdrant"), deps, lines=2 * LOG_LINES)
            raise SetupFailed(
                f"The server didn't answer {url}/v1/health within {HEALTH_TIMEOUT} seconds. Check the logs above, "
                f"then run {instance.command} again."
            )
        deps.sleep(1)


# Steps 11 and 12: the CLI, then the editors.


@dataclass
class CliConfig:
    """What connect_cli found: whether the config names this server, why not, and a write that failed."""

    this_server: bool
    why_not: str = ""
    failed: str = ""


def connect_named(instance, deps):
    """A named server joins the CLI's servers.toml under its name. Routes are left to the person.

    A moved port re-points every server of the CLI that named the old URL, since
    setup runs that server. A name the CLI already gives another URL is left alone."""
    name, url = instance.name, instance.url
    try:
        routing, moved = server_client.editable_routing()
    except server_client.ConfigError as error:
        deps.out(f"Left the CLI's config as it is: {error}.")
        deps.out(f"To add this server, run: agent-memory server add {name} --url {url}")
        return CliConfig(False, "the CLI's config can't be read")
    path = server_client.routes_path()
    changed = []
    if instance.moved:
        old = {f"http://127.0.0.1:{instance.old_port}", f"http://localhost:{instance.old_port}"}
        deps.out(f"The server {name} moved from http://127.0.0.1:{instance.old_port} to {url}.")
        for known, known_url in sorted(routing.servers.items()):
            if known_url in old:
                routing.servers[known] = url
                changed.append(f"The CLI's server {known} now points at {url}.")
        if changed:
            changed.append("Items queued in the outbox for the old URL wait until something answers there.")
    existing = routing.servers.get(name)
    same = [known for known, known_url in routing.servers.items() if known_url in {url, f"http://localhost:{instance.port}"}]
    if existing is not None and existing not in {url, f"http://localhost:{instance.port}"}:
        deps.out(
            f"The CLI already has a server named {name}, at {existing}, so its config is left as it is. "
            f"To point that name here, run: agent-memory server add {name} --url {url}"
        )
        return CliConfig(False, f"the CLI's server {name} is another server")
    if not same:
        routing.servers[name] = url
        same = [name]
        changed.insert(0, f"Added the server {name} ({url}) to {path}.")
    known = name if name in same else same[0]
    if changed:
        try:
            server_client.write_routing(routing)
        except (OSError, server_client.ConfigError) as error:
            return CliConfig(False, f"setup couldn't write {path}", f"The server runs, but setup couldn't write {path}: {error}.")
        note = server_client.old_files_note(moved)
        if note:
            deps.out(note)
        for line in changed:
            deps.out(line)
    else:
        deps.out(f"The CLI already has this server, as {known}.")
    if not server_client.routes_using(routing, known):
        deps.out(f"No route uses it yet. To send repos to it: agent-memory route set '<repo pattern>' {known}")
    return CliConfig(True)


def connect_cli(deps):
    """Write the CLI's config when it has none, and say what it names."""
    path = server_client.config_dir() / "server"
    if server_client.routes_path().exists():
        # The CLI's config is servers.toml: read_config() gives its default server.
        path = server_client.routes_path()
    try:
        if not server_client.has_config():
            # servers.toml: the server default here, and a * route to it.
            path = server_client.routes_path()
            written = server_client.add_default_server(URL)
            deps.out(f"Wrote {written}, so the CLI sends approved memories to {URL}.")
            return CliConfig(True)
        if server_client.routes_path().exists():
            return connect_cli_routes(deps)
        config = server_client.read_config()
    except server_client.ConfigError as error:
        deps.out(f"Left {path} as it is: {error}.")
        deps.out(f"To use this server, run: agent-memory connect --url {URL}")
        return CliConfig(False, "the CLI's server config can't be read")
    except OSError as error:
        return CliConfig(
            False,
            f"setup couldn't write {path}",
            f"The server runs, but setup couldn't write {path}: {error.strerror}. Fix that, then run agent-memory connect --url {URL}.",
        )
    if config is None:
        deps.out(f"Left {path} as it is. It names no server; to use this one, run: agent-memory connect --url {URL}")
        return CliConfig(False, "the CLI's server config names no server")
    if config["url"] in SAME_SERVER:
        deps.out(f"Left {path} as it is. It already points at {config['url']}.")
        return CliConfig(True)
    deps.out(f"Left {path} as it is. It points the CLI at {config['url']}, not at this server.")
    say_how_to_add(deps)
    # connect --editor registers the servers the CLI's config names, which isn't this one.
    return CliConfig(False, "the CLI points at another server")


def say_how_to_add(deps):
    """Two ways to use this server: beside the others, or for every repo. Never only the second."""
    deps.out(f"To add it beside them: agent-memory server add local --url {URL}, then agent-memory route set '<repo pattern>' local")
    deps.out(f"To send every repo here instead: agent-memory connect --url {URL}")


def connect_cli_routes(deps):
    """The default server, when the CLI's config is servers.toml.

    A server of the CLI that already is this one is named. A config that routes
    nothing (a named server set up first) gets this server and a * route to it.
    Otherwise the routes are left alone, and setup says how to add it."""
    path = server_client.routes_path()
    try:
        routing = server_client.read_routing()
    except server_client.ConfigError as error:
        deps.out(f"Left {path} as it is: {error}.")
        return CliConfig(False, "the CLI's server config can't be read")
    known = [name for name, url in sorted(routing.servers.items()) if url in SAME_SERVER]
    if known:
        deps.out(f"The CLI already has this server, as {known[0]}.")
        return CliConfig(True)
    if not routing.routes:
        name = server_client.DEFAULT_SERVER if server_client.DEFAULT_SERVER not in routing.servers else "local"
        routing.servers[name] = URL
        routing.routes.append(server_client.Route("*", name))
        try:
            server_client.write_routing(routing)
        except (OSError, server_client.ConfigError) as error:
            return CliConfig(False, f"setup couldn't write {path}", f"The server runs, but setup couldn't write {path}: {error}.")
        deps.out(f"Added the server {name} ({URL}) to {path}, with a * route: the CLI had no route.")
        return CliConfig(True)
    deps.out(f"Left {path} as it is. Its routes send repos to other servers.")
    say_how_to_add(deps)
    return CliConfig(False, "the CLI's routes don't use this server")


def offer_identity(options, deps):
    """Offer solo-laptop defaults for ~/.config/agent-memory/identity when it is missing or incomplete."""
    if not (deps.read_identity and deps.write_identity and deps.suggest_identity):
        return
    current = deps.read_identity() or {}
    if current.get("org") and current.get("team") and current.get("person"):
        return
    suggested = deps.suggest_identity()
    org_d = current.get("org") or suggested["org"]
    team_d = current.get("team") or suggested["team"]
    person_d = current.get("person") or suggested["person"]
    hint = (
        f"agent-memory identity --org {shlex.quote(org_d)} "
        f"--team {shlex.quote(team_d)} --person {shlex.quote(person_d)}"
    )
    lead = (
        "Local identity (~/.config/agent-memory/identity) is incomplete."
        if any(current.values())
        else "No local identity set yet (~/.config/agent-memory/identity)."
    )
    if options.no_input or not deps.interactive():
        deps.out(f"{lead} Set one with: {hint}")
        return
    try:
        answer = deps.ask(
            f"{lead} Save defaults (org={org_d}, team={team_d}, person={person_d})? [Y/n/edit] "
        ).strip().lower()
    except EOFError:
        answer = "n"
    if answer in {"", "y", "yes"}:
        org, team, person = org_d, team_d, person_d
    elif answer in {"e", "edit"}:
        try:
            org = deps.ask(f"Org [{org_d}]: ").strip() or org_d
            team = deps.ask(f"Team [{team_d}]: ").strip() or team_d
            person = deps.ask(f"Person [{person_d}]: ").strip() or person_d
        except EOFError:
            deps.out(f"Skipped local identity. Set it later with: {hint}")
            return
    else:
        deps.out(f"Skipped local identity. Set it later with: {hint}")
        return
    try:
        path = deps.write_identity(org, team, person)
    except (ValueError, OSError) as error:
        deps.err(f"Could not save local identity: {error}. Set it later with: {hint}")
        return
    deps.out(f"Saved local identity in {path} (org={org}, team={team}, person={person}).")


def offer_editors(found, cli, options, deps):
    """Offer to add MCP to the editors found through connect --editor (one confirmation prompt).

    Returns (exit_code, written): exit_code is 0 on success/skip/decline, non-zero on failure;
    written is True when editor files were updated (or already connected) so next_steps omits the repeat line.
    """
    if not found:
        return 0, False
    if not cli.this_server:
        deps.out(f"Setup doesn't offer to add MCP to your editors, because {cli.why_not}.")
        return 0, False
    if options.no_input or not deps.interactive():
        return 0, False
    if deps.is_lasting is not None and not deps.is_lasting():
        deps.out(
            "Skipped MCP setup because this copy won't last (e.g. uvx). "
            f"Install the CLI first, then run: agent-memory connect --editor {','.join(found)}"
        )
        return 0, False
    to_connect = found
    if deps.editor_connected is not None:
        to_connect = [tool for tool in found if not deps.editor_connected(tool)]
        if not to_connect:
            deps.out(f"MCP is already connected for {', '.join(found)}.")
            return 0, True
    # connect --editor prints the exact file paths and read-token plan and asks once before writing.
    deps.out("")
    deps.out(f"Found MCP-capable editors: {', '.join(to_connect)}.")
    try:
        result = deps.connect_editors(to_connect)
    except SystemExit as error:
        if isinstance(error.code, str):
            deps.err(error.code)
            return 1, False
        return (error.code or 0), False
    if isinstance(result, dict):
        code = result.get("code") or 0
        written = bool(result.get("written")) and code == 0
        return code, written
    code = result or 0
    return code, code == 0


def next_steps(instance, found, deps, *, editors_connected=False):
    deps.out("")
    deps.out("Next steps:")
    deps.out("  agent-memory install    # capture hooks for your editors, after a yes")
    if not editors_connected:
        deps.out(f"  agent-memory connect --editor {','.join(found) or 'claude-code,cursor,codex'}    # the read-only MCP tools")
    deps.out("  agent-memory doctor     # check servers, identity, hooks, and MCP")
    deps.out("")
    deps.out(f"Status:  {instance.command} --status")
    deps.out(f"Logs:    {instance.command} --logs")
    deps.out(f"Stop:    {instance.command} --stop")
    deps.out(f"After you upgrade the CLI, run {instance.command} again. It keeps .env and data/.")
    if instance.name:
        deps.out("agent-memory setup --list shows every server setup runs.")


def status_instance(instance, deps):
    """Print container state, /v1/health, version match, and folder for one local setup instance."""
    label = instance.name or "default"
    if not live(instance.folder) or instance.port <= 0:
        where = instance.url if instance.port > 0 else "(no port recorded)"
        deps.out(f"{label}  {where}  not set up ({instance.folder})")
        hint = f"{instance.command} --port <port>" if instance.name and instance.port <= 0 else instance.command
        deps.out(f"Start it with: {hint}")
        return 1
    try:
        check_docker(deps)
        projects = compose_projects(deps)
    except SetupFailed as error:
        deps.err(str(error))
        return 1
    own = os.path.realpath(instance.folder / COMPOSE)
    states = [
        status
        for name, status, files in projects
        if name == instance.project and any(os.path.realpath(path) == own for path in files)
    ]
    state = ("running" if is_running(states[0]) else "stopped") if states else "not started"
    health = deps.health_answer(instance.url)
    if state != "running":
        health_line = (
            f"another server answers on {instance.url}" if health is not None else "unreachable"
        )
    elif health is not None:
        server_ver = health.get("version") or "pre-0.2.0"
        health_line = f"ok (server {server_ver}, CLI {deps.version})"
    else:
        health_line = "unreachable"
    deps.out(f"{label}  {instance.url}")
    deps.out(f"  state:   {state}")
    deps.out(f"  health:  {health_line}")
    deps.out(f"  folder:  {instance.folder}")
    warning = (
        server_client.version_line(health, deps.version, instance.url if instance.name else None)
        if state == "running" and health
        else ""
    )
    if warning:
        deps.err(warning)
    return 0 if state == "running" and health is not None else 1


def stop_instance(instance, deps):
    """Stop one local setup instance with `docker compose down` (never `-v`; data/ is always kept)."""
    if not live(instance.folder):
        raise SetupFailed(f"{instance.folder} has no {COMPOSE}. Nothing to stop.")
    check_docker(deps)
    stopped = compose(instance, deps, "down")
    if stopped.returncode != 0:
        show_output(stopped, deps)
        raise SetupFailed(f"docker compose down failed for {instance.label}.")
    deps.out(f"Stopped {instance.label} ({instance.url}). Data in {instance.folder / 'data'} was kept.")
    return 0


def logs_instance(instance, deps, *, follow=False, tail=None):
    """Show logs for one local setup instance, streaming directly when a stream runner is wired."""
    lines = 50 if tail is None else int(tail)
    if lines < 0:
        raise SetupFailed(f"--tail must be 0 or greater, not {lines}.")
    if not live(instance.folder):
        raise SetupFailed(f"{instance.folder} has no {COMPOSE}. Start it first with {instance.command}.")
    check_docker(deps)
    args = ["logs", "--tail", str(lines)]
    if follow:
        args.append("-f")
    try:
        if deps.stream is not None:
            ran = deps.stream(compose_argv(instance, *args), env=compose_env(instance))
            if ran.returncode != 0 and ran.stderr:
                deps.err(ran.stderr.rstrip("\n"))
        else:
            ran = compose(instance, deps, *args)
            if ran.stdout:
                deps.out(ran.stdout.rstrip("\n"))
            if ran.stderr:
                deps.err(ran.stderr.rstrip("\n"))
    except KeyboardInterrupt:
        return 0
    return ran.returncode


# --list.


def instances(record=None):
    """Every server setup recorded or the default folder holds: [Instance], the default one first."""
    record = server_client.setup_record() if record is None else record
    found = []
    default = Instance("", PORT, recorded_dir("", record) or default_dir())
    if (default.folder / COMPOSE).exists():
        found.append(default)
    for name, (folder, port) in sorted(recorded_servers(record).items()):
        found.append(Instance(name, port, folder))
    return found


def list_instances(deps):
    """Print each server setup runs: its name, URL, state and folder."""
    servers = instances()
    if not servers:
        deps.out("setup runs no server yet. Run agent-memory setup.")
        return 0
    try:
        check_docker(deps)
        projects = compose_projects(deps)
    except SetupFailed as error:
        deps.err(str(error))
        projects = None
    for instance in servers:
        if not live(instance.folder):
            state = "folder missing; its name and port are free"
        elif projects is None:
            state = "unknown"
        else:
            own = os.path.realpath(instance.folder / COMPOSE)
            states = [status for name, status, files in projects if name == instance.project and any(os.path.realpath(path) == own for path in files)]
            state = ("running" if is_running(states[0]) else "stopped") if states else "not started"
        deps.out(f"{instance.name or 'default'}  {instance.url}  {state}  {instance.folder}")
    return 0


# The command.


def setup(options, deps):
    """options has dir, force, no_input, print_dir, name, port, list_instances, status, stop, logs, follow, tail.

    Returns the exit code, or raises SetupFailed."""
    logs_mode = bool(getattr(options, "logs", False))
    follow = bool(getattr(options, "follow", False))
    tail = getattr(options, "tail", None)
    if (follow or tail is not None) and not logs_mode:
        raise SetupFailed("--follow and --tail only go with --logs.")
    if getattr(options, "list_instances", False):
        return list_instances(deps)
    instance = pick_instance(options)
    folder = instance.folder
    if options.print_dir:
        deps.out(str(folder))
        return 0
    if getattr(options, "status", False):
        return status_instance(instance, deps)
    if getattr(options, "stop", False):
        return stop_instance(instance, deps)
    if logs_mode:
        return logs_instance(instance, deps, follow=follow, tail=tail)

    # Checks: nothing is written until all of them pass.
    check_docker(deps)
    found = read_folder(folder)
    check_downgrade(found, folder, deps.version, options.force, deps)
    check_port(instance, deps)

    # Writes.
    try:
        remember(instance)
        make_folders(folder)
        write_compose(folder, found, deps.version, deps)
        write_env(instance, found)
    except OSError as error:
        raise SetupFailed(f"Could not write {error.filename or folder}: {error.strerror}. Fix that, then run {instance.command} again.") from None

    start(instance, deps)
    wait_for_health(instance, deps)
    deps.out(f"{instance.label[0].upper()}{instance.label[1:]} is ready at {instance.url}, from {folder}.")
    # A custom AGENT_MEMORY_IMAGE can run another version than the pin; say so.
    warning = server_client.version_line(deps.health_answer(instance.url), deps.version, instance.url if instance.name else None)
    if warning:
        deps.err(warning)

    cli = connect_named(instance, deps) if instance.name else connect_cli(deps)
    if not instance.name and cli.this_server:
        offer_identity(options, deps)
    tools = [tool for tool in deps.present_tools() if tool not in editors.NO_MCP]
    code, editors_connected = offer_editors(tools, cli, options, deps)
    next_steps(instance, tools, deps, editors_connected=editors_connected)
    if cli.failed:
        raise SetupFailed(cli.failed)
    if code:
        raise SetupFailed(f"The server runs, but adding MCP to the editors failed. Fix the cause above, then run agent-memory connect --editor {','.join(tools)}.")
    return 0

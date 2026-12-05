"""agent-memory mcp: a local, read-only MCP server over stdio. Standard library only.

An editor starts it (connect --editor writes the entry). It finds the project
an agent works in, looks up the agent-memory servers that repo reads (its
route's read set, docs/multi-server-plan.md), and answers search, get, list
and repos by asking each of them over /v1. It never writes: there is no write
tool, and it reads only servers.toml and read-tokens.json, never the CLI's
write tokens in tokens or the old server file.

The protocol is MCP over stdio: one JSON-RPC message per line on stdin, one
answer per line on stdout, which carries nothing else. Logs go to stderr. It
speaks the initialize handshake of the 2024-11-05 to 2025-11-25 revisions,
which every editor still uses for stdio, and answers -32601 to anything else,
server/discover included, so a client that also speaks a later revision
falls back to initialize. It exits when stdin closes.
"""

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import server_client
import store_core

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LATEST = VERSIONS[0]
# structuredContent came with this revision; earlier clients get the text only.
STRUCTURED_FROM = "2025-06-18"
READ_TOKENS = "read-tokens.json"
# One request gets at most this long, and one tool call at most CALL_BUDGET in all,
# so a call stays well inside Codex's 60-second tool timeout.
SERVER_TIMEOUT = 8.0
CALL_BUDGET = 20.0
SEARCH_LIMIT = (10, 50)
LIST_LIMIT = (20, 100)
LIST_PAGE = 100
# The most rows list asks one server for: offset + limit. A deeper page needs a filter.
MAX_LIST_ROWS = 2000
MAX_INSTRUCTIONS = 4000
FILTERS = ("repo", "domain", "kind", "org", "team", "person")
CONNECT_EDITOR = "agent-memory connect --editor"


class ToolError(Exception):
    """A call that can't be answered. Its text goes back to the agent as an isError result."""


# --- Config: servers.toml and read-tokens.json, nothing else. ---------------------------


def read_tokens_path():
    return server_client.config_dir() / READ_TOKENS


def read_tokens():
    """{url: read token} from read-tokens.json ({url: {"token", "token_id", "minted"}}). {} when missing or unreadable."""
    try:
        found = json.loads(read_tokens_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(found, dict):
        return {}
    tokens = {}
    for url, entry in found.items():
        token = entry.get("token") if isinstance(entry, dict) else None
        if isinstance(url, str) and isinstance(token, str) and token:
            tokens[url.rstrip("/")] = token
    return tokens


def read_token_entries():
    """{url: {"token", "token_id", "minted"}} as read-tokens.json holds them. {} when missing or unreadable."""
    try:
        found = json.loads(read_tokens_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(found, dict):
        return {}
    return {url: entry for url, entry in found.items() if isinstance(url, str) and isinstance(entry, dict) and entry.get("token")}


def save_read_tokens(entries):
    """Write read-tokens.json, mode 0600. An empty one is removed."""
    path = read_tokens_path()
    if not entries:
        if path.exists():
            path.unlink()
        return path
    server_client._write_private(path, json.dumps(entries, indent=2, sort_keys=True) + "\n")
    return path


def read_routing():
    """servers.toml as a Routing. ToolError when it is missing or broken: this never reads the old files."""
    path = server_client.routes_path()
    if not path.is_file():
        raise ToolError(f"there is no {path}: run {CONNECT_EDITOR}, which writes it, then restart the editor")
    try:
        return server_client.parse_routing(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as error:
        raise ToolError(f"{path} can't be read: {error}") from None
    except server_client.ConfigError as error:
        raise ToolError(str(error)) from None


# --- Which project, and which servers it reads. -----------------------------------------


class Project:
    """Where the project came from, and its remote id (None when none was found)."""

    def __init__(self, remote, how):
        self.remote = remote
        self.how = how


def find_project(argument, environ, cwd, git_remote):
    """The project, in order: the project argument, CLAUDE_PROJECT_DIR, then the working folder when it
    is a git repo other than the home folder. git_remote(folder) gives a folder's remote id, or ""."""
    if argument is not None and str(argument).strip():
        text = str(argument).strip()
        folder = Path(text).expanduser()
        if folder.is_dir():
            remote = git_remote(str(folder))
            if not remote:
                raise ToolError(f"{text} has no origin remote and no repo = in .agent-memory.toml, so it has no remote id")
            return Project(remote, f"the folder {text}")
        # A path that isn't a folder here is a mistake, not a remote id: a typo, or a folder this process can't see.
        if text.startswith(("/", "~", ".")) or folder.exists():
            raise ToolError(f"there is no folder {text} here; pass your workspace folder as this computer sees it, or a remote id")
        host = text.split("/", 1)[0]
        if "/" not in text or ("." not in host and host != "localhost"):
            raise ToolError(f"project is a folder or a remote id such as github.com/owner/name, not {text!r}")
        return Project(text, "the project argument")
    root = (environ.get("CLAUDE_PROJECT_DIR") or "").strip()
    if root and Path(root).is_dir():
        remote = git_remote(root)
        if remote:
            return Project(remote, "CLAUDE_PROJECT_DIR")
    here = Path(cwd)
    home = Path(environ.get("HOME") or Path.home())
    try:
        at_home = here.resolve() == home.resolve()
    except OSError:
        at_home = False
    if not at_home:
        remote = git_remote(str(here))
        if remote:
            return Project(remote, "the working folder")
    return Project(None, "no project")


def describe_routes(routing):
    return "; ".join(f"{route.repo} -> {', '.join(route.reads())}" for route in routing.routes) or "none"


def read_set(project, routing):
    """[(name, url)] the project reads: its route's home first, then the rest."""
    try:
        if project.remote:
            route = server_client.route_for(project.remote, routing)
        else:
            route = next((route for route in routing.routes if route.repo == "*"), None)
            if route is None:
                raise ToolError(
                    "no project was found and there is no * route, so there is no server to ask. Pass project: "
                    f"your workspace folder, or a remote id such as github.com/owner/name. Routes: {describe_routes(routing)}"
                )
    except server_client.ConfigError as error:
        raise ToolError(f"{error}. Routes: {describe_routes(routing)}") from None
    return [(name, routing.servers[name]) for name in route.reads()]


# --- Asking the servers. ------------------------------------------------------------------


OLD_SERVER = (
    "this server is older than this CLI and has no /v1/search or /v1/repos, so search and repos can't ask it; "
    "list and get still can. Upgrade the server: `agent-memory setup` for one setup runs (with --name for a named one), "
    "or ask whoever runs it"
)


def unavailable(name, url, error):
    found = {"server": name, "url": url, "error": server_client.explain(error) if isinstance(error, server_client.ServerError) else str(error)}
    if isinstance(error, server_client.ServerError) and error.status == 401:
        found["fix"] = f"{CONNECT_EDITOR}, which saves a read token for it"
    elif isinstance(error, server_client.ServerError) and error.status == 404:
        # get turns a 404 into "not found", so only search and repos land here: a server older than them.
        found["fix"] = OLD_SERVER
    return found


class Budget:
    """What is left of one tool call's time. Each request gets min(SERVER_TIMEOUT, what is left)."""

    def __init__(self, seconds=None, clock=time.monotonic):
        self.clock = clock
        self.ends = clock() + (CALL_BUDGET if seconds is None else seconds)

    def arm(self, client):
        left = self.ends - self.clock()
        if left <= 0.05:
            raise server_client.ServerUnreachable(f"the server at {client.url} did not answer within this call's {CALL_BUDGET:.0f} seconds")
        client.timeout = min(SERVER_TIMEOUT, left)
        return client


def fan_out(servers, call, client_for):
    """Ask every server at once. Returns ([(name, url, answer)], [unavailable]).

    A server that fails, a 400 included, is listed under unavailable while the
    others still answer; all_failed reports it when none answered."""
    def one(server):
        name, url = server
        try:
            return name, url, call(client_for(url)), None
        except (server_client.ServerError, server_client.ServerUnreachable) as error:
            return name, url, None, unavailable(name, url, error)
        except (KeyError, TypeError, ValueError) as error:
            # An answer of a shape this doesn't know: that server's problem, not the call's.
            return name, url, None, {"server": name, "url": url, "error": f"answered in an unexpected shape ({type(error).__name__})"}

    with ThreadPoolExecutor(max_workers=max(1, len(servers))) as pool:
        done = list(pool.map(one, servers))
    answers = [(name, url, answer) for name, url, answer, failed in done if failed is None]
    failed = [failed for *_rest, failed in done if failed is not None]
    return answers, failed


def whole_number(value, name, bounds):
    default, maximum = bounds
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{name} must be a whole number, not {value!r}")
    return min(max(value, 1), maximum)


def text_filters(arguments):
    filters = {}
    for key in FILTERS:
        value = arguments.get(key)
        if value is None or value == "":
            continue
        if not isinstance(value, str):
            raise ToolError(f"{key} must be a string, not {value!r}")
        filters[key] = value.strip()
    return filters


def all_failed(failed, what):
    lines = "; ".join(f"{entry['server']}: {entry['error']}" + (f" ({entry['fix']})" if entry.get("fix") else "") for entry in failed)
    raise ToolError(f"no server could {what}: {lines}")


# --- The tools. ---------------------------------------------------------------------------


class Tools:
    """search, get, list and repos over the project's read set."""

    def __init__(self, environ, cwd, git_remote, client_for=None):
        self.environ = environ
        self.cwd = cwd
        self.git_remote = git_remote
        self.client_for = client_for or self._client
        self.collections = {}
        self.budget = Budget()

    def _client(self, url):
        return self.budget.arm(server_client.Client(url, read_tokens().get(url.rstrip("/")), SERVER_TIMEOUT))

    def start(self):
        """A new tool call: a new time budget."""
        self.budget = Budget()

    def servers(self, arguments):
        routing = read_routing()
        project = find_project(arguments.get("project"), self.environ, self.cwd, self.git_remote)
        return project, read_set(project, routing)

    def collection(self, client):
        """The server's active collection, from /v1/health, asked once per process."""
        if client.url not in self.collections:
            health = client.health()
            embedder = health.get("embedder") if isinstance(health, dict) else None
            self.collections[client.url] = (embedder or {}).get("collection") if isinstance(embedder, dict) else None
        return self.collections[client.url]

    def search(self, arguments):
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ToolError("query is blank")
        limit = whole_number(arguments.get("limit"), "limit", SEARCH_LIMIT)
        filters = text_filters(arguments)
        project, servers = self.servers(arguments)

        def ask(client):
            collection = self.collection(client)
            self.budget.arm(client)
            return collection, client.search(query, limit=limit, **filters)

        answers, failed = fan_out(servers, ask, self.client_for)
        if not answers:
            all_failed(failed, "search")
        per_server = [[{**hit, "server": name} for hit in found.get("results") or []] for name, _url, (_c, found) in answers]
        collections = {collection for _name, _url, (collection, _found) in answers}
        # Servers older than v0.4.0 omit search_mode and return cosine scores (0..1),
        # which must not be compared directly against RRF scores (<= 2/(k+1)).
        modes = {found.get("search_mode") or "dense" for _name, _url, (_c, found) in answers}
        notices = [
            {"server": name, "notice": found["notice"]}
            for name, _url, (_c, found) in answers
            if found.get("notice")
        ]
        if len(collections) == 1 and None not in collections and len(modes) == 1:
            # One embedder and search mode everywhere: the scores compare.
            merged = sorted((hit for hits in per_server for hit in hits), key=lambda hit: -float(hit.get("score") or 0))
        else:
            # Different embedders or search modes: their scores don't compare, so take each server's best in turn.
            merged = [hit for rank in zip_longest_hits(per_server) for hit in rank]
        merged = store_core.supersedes_first(
            merged,
            key=lambda hit: (hit["server"], hit["document_id"]),
            newer=lambda hit: (hit["server"], hit["superseded_by"]) if hit.get("superseded_by") else None,
        )[:limit]
        result = {
            "query": query.strip(),
            "filter": filters,
            "results": merged,
            "not_yet_searchable": sum(int(found.get("not_yet_searchable") or 0) for _n, _u, (_c, found) in answers),
            "project": project.remote,
            "servers": [name for name, _url in servers],
            "unavailable": failed,
        }
        if notices:
            result["notices"] = notices
        return result

    def get(self, arguments):
        document_id = arguments.get("document_id")
        if not isinstance(document_id, str) or not document_id.strip():
            raise ToolError("document_id is blank")
        wanted = arguments.get("server")
        if wanted is not None and wanted != "":
            # The server a hit named: no project is needed to read it there.
            routing = read_routing()
            if wanted not in routing.servers:
                raise ToolError(f"there is no server named {wanted!r}; servers: {', '.join(sorted(routing.servers))}")
            servers = [(wanted, routing.servers[wanted])]
        else:
            _project, servers = self.servers(arguments)
        # Every server at once; the first in read-set order that holds it answers, so home wins.
        answers, failed = fan_out(servers, lambda client: client.get_memory(document_id.strip()), self.client_for)
        found = {name: memory for name, _url, memory in answers if memory is not None}
        for name, _url in servers:
            if name in found:
                return {**found[name], "server": name}
        if not answers:
            all_failed(failed, "look it up")
        checked = ", ".join(name for name, _url, _memory in answers)
        text = f"no approved memory {document_id.strip()} on {checked}"
        if failed:
            text += "; not asked, so it may be there: " + "; ".join(f"{entry['server']}: {entry['error']}" for entry in failed)
        raise ToolError(text)

    def list(self, arguments):
        limit = whole_number(arguments.get("limit"), "limit", LIST_LIMIT)
        offset = arguments.get("offset", 0)
        if offset is None or offset == "":
            offset = 0
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ToolError(f"offset must be a whole number from 0, not {offset!r}")
        if offset + limit > MAX_LIST_ROWS:
            raise ToolError(f"offset + limit can be at most {MAX_LIST_ROWS} across servers; narrow the list with a filter or since")
        filters = text_filters(arguments)
        for key in ("since", "until"):
            value = arguments.get(key)
            if value is not None and value != "":
                if not isinstance(value, str):
                    raise ToolError(f"{key} must be a string, not {value!r}")
                filters[key] = value.strip()
        project, servers = self.servers(arguments)
        need = offset + limit

        def ask(client):
            rows, more = [], False
            while len(rows) < need:
                self.budget.arm(client)
                page = client.list_memories(limit=LIST_PAGE, offset=len(rows), **filters)
                rows.extend(page)
                if len(page) < LIST_PAGE:
                    break
            else:
                more = True
            return rows[:need], more or len(rows) > need

        answers, failed = fan_out(servers, ask, self.client_for)
        if not answers:
            all_failed(failed, "list")
        merged = [{**row, "server": name} for name, _url, (rows, _more) in answers for row in rows]
        # As the server orders a page: newest occurred_at first, a missing one last, then the id, descending.
        merged.sort(key=lambda row: (row.get("occurred_at") is not None, row.get("occurred_at") or "", row.get("document_id") or ""), reverse=True)
        page = merged[offset:need]
        more = len(merged) > need or any(more for _n, _u, (_rows, more) in answers)
        return {
            "filter": filters,
            "limit": limit,
            "offset": offset,
            "memories": page,
            "next_offset": need if more else None,
            "project": project.remote,
            "servers": [name for name, _url in servers],
            "unavailable": failed,
        }

    def repos(self, arguments):
        project, servers = self.servers(arguments)
        answers, failed = fan_out(servers, lambda client: client.repos(), self.client_for)
        if not answers:
            all_failed(failed, "list its repos")
        return {
            "project": project.remote,
            "servers": [{"server": name, "url": url, "repos": repos} for name, url, repos in answers],
            "unavailable": failed,
        }


def zip_longest_hits(lists):
    """[[best of each list], [second of each], ...]."""
    depth = max((len(hits) for hits in lists), default=0)
    return [[hits[index] for hits in lists if index < len(hits)] for index in range(depth)]


# --- What the agent sees: instructions and tool schemas. -----------------------------------

_PROJECT = {
    "type": "string",
    "description": "Your workspace folder, or a remote id such as github.com/owner/name. It picks the servers to ask. "
    "Leave it out when the instructions name your project.",
}
_FILTER_PROPERTIES = {key: {"type": "string"} for key in FILTERS}

TOOLS = [
    {
        "name": "search",
        "description": "Search approved memories in words, on every server this project reads. Each hit names its server.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "project": _PROJECT,
                **_FILTER_PROPERTIES,
                "limit": {"type": "integer", "minimum": 1, "maximum": SEARCH_LIMIT[1]},
            },
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "get",
        "description": "Read one memory by document_id. Pass the server a hit named; without it the project's servers are asked in turn.",
        "inputSchema": {
            "type": "object",
            "properties": {"document_id": {"type": "string"}, "server": {"type": "string"}, "project": _PROJECT},
            "required": ["document_id"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "list",
        "description": "Browse approved memories, newest occurred_at first, across this project's servers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": _PROJECT,
                **_FILTER_PROPERTIES,
                "since": {"type": "string", "description": "ISO-8601 time with a zone, or a date"},
                "until": {"type": "string", "description": "ISO-8601 time with a zone, or a date"},
                "limit": {"type": "integer", "minimum": 1, "maximum": LIST_LIMIT[1]},
                "offset": {"type": "integer", "minimum": 0},
            },
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "repos",
        "description": "Each server this project reads, with the repos it holds memories for: use it to find another repo's remote id.",
        "inputSchema": {"type": "object", "properties": {"project": _PROJECT}},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
]

ABOUT = """\
Approved memories from past coding sessions and git history: what changed and why
(kind change), what was learned (learning), and what was decided (decision), in the
domains code, architecture, and operations. Each memory names its repo as a remote id
such as github.com/owner/name. A repo reads one or more agent-memory servers, its home
first: search, list and repos ask all of them, and every hit names its server.

Use search for a question in words; pass repo to stay inside one repository, such as
another repo of yours whose memories this project reads. Use repos to find a remote id.
Use get with the document_id and the server a hit named. A memory with superseded_by
has a newer one: get that too and read both. A change memory points at its commits;
read the diff with `git show --stat <sha>` in that repository."""


def instructions(environ, cwd, git_remote):
    """The text initialize returns: the project's servers when one was found, else how to pass project."""
    try:
        routing = read_routing()
    except ToolError as error:
        return f"{ABOUT}\n\nNot set up yet: {error}"
    try:
        project = find_project(None, environ, cwd, git_remote)
        servers = read_set(project, routing) if project.remote else None
    except ToolError:
        project, servers = Project(None, "no project"), None
    if servers:
        names = ", ".join(f"{name} (home)" if index == 0 else name for index, (name, _url) in enumerate(servers))
        text = f"{ABOUT}\n\nThis project is {project.remote}. It reads: {names}. Leave project out; pass it only to ask about another repo's servers."
    else:
        text = (
            f"{ABOUT}\n\nNo project was found when this server started (one process may serve several windows). "
            "Pass project on every call: your workspace folder, or a remote id. Routes: " + describe_routes(routing)
        )
    return text[:MAX_INSTRUCTIONS]


# --- JSON-RPC over stdio. -----------------------------------------------------------------


def error(message_id, code, text):
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": text}}


class Session:
    def __init__(self, tools, version_of_cli, environ, cwd, git_remote):
        self.tools = tools
        self.version_of_cli = version_of_cli
        self.environ = environ
        self.cwd = cwd
        self.git_remote = git_remote
        self.protocol = LATEST

    def handle(self, message):
        """The answer to one JSON-RPC message, or None for a notification."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return error(message.get("id") if isinstance(message, dict) else None, -32600, "not a JSON-RPC 2.0 request")
        method = message["method"]
        if "id" not in message:
            return None  # notifications/initialized, notifications/cancelled, and any other: no answer
        message_id = message["id"]
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "initialize":
            asked = params.get("protocolVersion")
            self.protocol = asked if asked in VERSIONS else LATEST
            return {
                "jsonrpc": "2.0",
                "id": message_id,
                "result": {
                    "protocolVersion": self.protocol,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "agent-memory", "version": self.version_of_cli},
                    "instructions": instructions(self.environ, self.cwd, self.git_remote),
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": message_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": message_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            tool = getattr(self.tools, name, None) if name in {tool["name"] for tool in TOOLS} else None
            if tool is None:
                return error(message_id, -32602, f"unknown tool: {name!r}")
            try:
                self.tools.start()
                found = tool(arguments)
            except ToolError as failure:
                return {"jsonrpc": "2.0", "id": message_id, "result": {"content": [{"type": "text", "text": str(failure)}], "isError": True}}
            result = {"content": [{"type": "text", "text": json.dumps(found)}], "isError": False}
            if self.protocol >= STRUCTURED_FROM:
                result["structuredContent"] = found
            return {"jsonrpc": "2.0", "id": message_id, "result": result}
        return error(message_id, -32601, f"method not found: {method}")


def write(out, answer):
    # ASCII: a lone surrogate in an id or a query would make UTF-8 output raise, and end the server.
    out.write(json.dumps(answer, separators=(",", ":")) + "\n")
    out.flush()


def serve(stdin, stdout, git_remote, version_of_cli, environ=None, cwd=None, client_for=None, log=None):
    """Answer one message per line until stdin closes. Returns 0."""
    environ = os.environ if environ is None else environ
    cwd = os.getcwd() if cwd is None else cwd
    log = log or (lambda line: print(line, file=sys.stderr, flush=True))
    session = Session(Tools(environ, cwd, git_remote, client_for), version_of_cli, environ, cwd, git_remote)
    for raw in stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            write(stdout, error(None, -32700, "not JSON"))
            continue
        try:
            if isinstance(message, list):
                if not message:
                    write(stdout, error(None, -32600, "an empty batch"))
                    continue
                answers = [answer for item in message if (answer := session.handle(item)) is not None]
                if answers:
                    write(stdout, answers)
                continue
            answer = session.handle(message)
        except Exception as failure:  # never let one message end the server
            log(f"agent-memory mcp: {type(failure).__name__}: {failure}")
            answer = error(message.get("id") if isinstance(message, dict) else None, -32603, "internal error; see the editor's MCP log")
        if answer is not None:
            write(stdout, answer)
    return 0

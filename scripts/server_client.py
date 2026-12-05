"""The CLI's side of the agent-memory server: its config files and its HTTP calls.

Standard library only (pooled http.client with urllib proxy fallback), so the CLI keeps no third-party dependencies.

Config lives in ~/.config/agent-memory/:

- servers.toml  named servers and repo routes (docs/multi-server-plan.md):
                [servers.<name>] url = "..."; [[routes]] repo = "<pattern>",
                home = "<name>", read = ["<name>", ...]. The CLI writes it.
- tokens        <server url> = am_...
- server        the old config: url = ..., token = am_... (optional),
                mode = shared or per-repo
- servers       the old per-repo map: <remote id> = <server url>

When servers.toml is missing, the old files are read and converted in memory:
the server file's url becomes a server named default with a * route, and in
per-repo mode each servers line becomes a server named after its host and an
exact route. Nothing is written.

servers.toml, server and tokens are written with mode 0600. The legacy
database and databases files are read only to carry their mode over.

Every request sends Content-Type: application/json (the server's browser rules
refuse a POST without it) and never an Origin header.
"""

import atexit
import contextlib
import fnmatch
import hashlib
import http.client
import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import http_pool

TIMEOUT = 10.0
HOOK_TIMEOUT = 2.0
USER_AGENT = "agent-memory-cli"
MODES = ("shared", "per-repo")
ROUTES_FILE = "servers.toml"
# A server's name: a short, lower-case word. agent-memory setup --name uses the same rule.
SERVER_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
DEFAULT_SERVER = "default"


class ConfigError(Exception):
    """A config file that can't be used. Its text says which file and why."""


class ServerError(Exception):
    """The server answered with an error status."""

    def __init__(self, status, message, body=None, url=None):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.message = message
        self.body = body or {}
        # The server's URL, so a 401 can name the login command for it.
        self.url = url


class ServerUnreachable(Exception):
    """No answer: refused, timed out, or not HTTP."""


def config_dir():
    return Path.home() / ".config" / "agent-memory"


def parse_lines(text, lower_keys=False):
    """key = value lines. # starts a comment, quotes around a value are dropped, the last key wins."""
    found = {}
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if lower_keys:
            key = key.lower().replace("-", "_")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key:
            found[key] = value
    return found


def _read(name, lower_keys=False):
    path = config_dir() / name
    if not path.is_file():
        return {}
    return parse_lines(path.read_text(encoding="utf-8"), lower_keys)


def clean_url(value, where="url"):
    """http(s)://host[:port][/path] without a trailing slash. Refuses anything else."""
    url = (value or "").strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ConfigError(f"{where} must be an http:// or https:// URL, not {value!r}")
    if parts.query or parts.fragment or parts.username or parts.password:
        raise ConfigError(f"{where} must be a plain URL without user, query or fragment: {value!r}")
    return url


def _mode(value, where):
    mode = (value or "shared").strip().lower().replace("_", "-")
    if mode not in MODES:
        raise ConfigError(f"{where} has mode {mode!r}; use shared or per-repo")
    return mode


def legacy_mode():
    """The mode in the legacy database file, or shared."""
    return _mode(_read("database", lower_keys=True).get("mode"), config_dir() / "database")


def read_config():
    """The CLI's default server as {url, token, mode}, or None when no server is configured.

    With servers.toml it is built from the routes: url is the * route's home
    (else the first route's, else the first server's), token the one tokens
    holds for it, and mode per-repo when there is more than one server. Without
    it, it is the old server file. Callers that need a repo's server use
    target(); this is for those that show one server, such as the review banner."""
    if routes_path().is_file():
        routing = read_routing()
        if not routing.servers:
            return None
        star = next((route for route in routing.routes if route.repo == "*"), None)
        first = star or (routing.routes[0] if routing.routes else None)
        url = routing.servers[first.home] if first else routing.servers[sorted(routing.servers)[0]]
        # shared only when every repo goes to one server, as the old shared mode meant.
        shared = star is not None and all(route.home == star.home for route in routing.routes)
        return {"url": url, "token": read_tokens().get(url), "mode": "shared" if shared else "per-repo"}
    return read_server_file()


def read_server_file():
    """The old server file as {url, token, mode}, or None when there is no server file or it has no url."""
    path = config_dir() / "server"
    found = _read("server", lower_keys=True)
    if not found.get("url", "").strip():
        return None
    return {
        "url": clean_url(found["url"], f"{path}: url"),
        "token": found.get("token", "").strip() or None,
        "mode": _mode(found.get("mode"), path),
    }


def read_servers():
    """repo pattern -> server URL: each route's home with servers.toml, else the old servers file."""
    if routes_path().is_file():
        routing = read_routing()
        return {route.repo: routing.servers[route.home] for route in routing.routes}
    return read_servers_file()


def read_servers_file():
    """remote id -> server URL, from the old servers file."""
    path = config_dir() / "servers"
    return {remote: clean_url(url, f"{path}: {remote}") for remote, url in _read("servers").items()}


def read_tokens():
    """server URL -> token, from the tokens file."""
    return {url.strip().rstrip("/"): token.strip() for url, token in _read("tokens").items() if token.strip()}


@dataclass
class Route:
    """A repo pattern, the server it writes to, and the other servers it reads."""

    repo: str
    home: str
    read: list = field(default_factory=list)

    @property
    def glob(self):
        return "*" in self.repo

    def reads(self):
        """The read set: home first, then the others in order, without repeats."""
        found = [self.home]
        for name in self.read:
            if name not in found:
                found.append(name)
        return found


@dataclass
class Routing:
    """Named servers and repo routes. source is the file they came from, or "old files"."""

    servers: dict
    routes: list
    source: str
    # Token changes write_routing makes after servers.toml: {url: token, or None to remove}.
    tokens: dict = field(default_factory=dict)


def routes_path():
    return config_dir() / ROUTES_FILE


def _routes_error(message):
    return ConfigError(f"{routes_path()}: {message}")


def routing_pattern(pattern):
    """A route's pattern, checked: a remote id, a pattern with *, or *. ConfigError otherwise."""
    return _check_pattern(pattern, "a route")


def _check_pattern(pattern, where):
    if not isinstance(pattern, str) or not pattern.strip():
        raise _routes_error(f"{where} needs a repo: a remote id such as github.com/owner/name, a pattern with *, or *")
    if any(character in pattern for character in "?[]"):
        raise _routes_error(f"{where}: {pattern!r} may use * as a wildcard, and nothing else")
    return pattern.strip()


def parse_routing(text):
    """servers.toml's text -> Routing, or ConfigError naming the file and the route."""
    try:
        found = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise _routes_error(f"not valid TOML: {error}") from None
    servers = {}
    table = found.get("servers", {})
    if not isinstance(table, dict):
        raise _routes_error("[servers] must be a table of named servers")
    for name, entry in table.items():
        if not SERVER_NAME.fullmatch(name):
            raise _routes_error(f"server {name!r}: a name is lower-case letters, digits and -, at most 32 characters")
        if not isinstance(entry, dict) or "url" not in entry:
            raise _routes_error(f"server {name} needs a url")
        if not isinstance(entry["url"], str):
            raise _routes_error(f"server {name}: url must be a string")
        servers[name] = clean_url(entry["url"], f"{routes_path()}: server {name} url")
    routes = []
    seen = set()
    listed = found.get("routes", [])
    if not isinstance(listed, list) or not all(isinstance(entry, dict) for entry in listed):
        raise _routes_error("routes must be [[routes]] tables")
    for entry in listed:
        pattern = _check_pattern(entry.get("repo"), "a route")
        where = f"route {pattern}"
        if pattern.lower() in seen:
            raise _routes_error(f"{where} is there twice")
        seen.add(pattern.lower())
        home = entry.get("home")
        if not isinstance(home, str) or not home:
            raise _routes_error(f"{where} needs a home: the name of a server under [servers]")
        read = entry.get("read", [])
        if not isinstance(read, list) or not all(isinstance(name, str) for name in read):
            raise _routes_error(f"{where}: read must be a list of server names")
        for name in [home, *read]:
            if name not in servers:
                raise _routes_error(f"{where} names server {name!r}, which isn't under [servers]")
        routes.append(Route(pattern, home, list(read)))
    return Routing(servers, routes, str(routes_path()))


def _host_name(url):
    """A server name for an old config's url: its host as lower-case words, cut with a hash when too long."""
    host = urlsplit(url).hostname or ""
    name = re.sub(r"[^a-z0-9]+", "-", host.lower()).strip("-") or "server"
    if len(name) > 32:
        name = f"{name[:23].rstrip('-')}-{hashlib.sha256(url.encode()).hexdigest()[:8]}"
    return name


def _url_key(url):
    """What makes two URLs one server, as editors.server_urls compares them."""
    parts = urlsplit(url)
    return (parts.scheme.lower(), parts.netloc.lower(), parts.path)


def _from_old_files(config):
    """The old server and servers files as a Routing, in memory. None when no server is configured.

    Servers are named in the order editors.entry_names names their MCP entries
    (sorted by URL, the port and then a number on a clash), so an editor entry
    keeps its name when these become servers.toml. Only routes servers.toml
    accepts are made: a servers line whose key holds * ? [ or ] never matched a
    remote id, and is left out; of two keys that differ only in case, the first
    in sorted order is kept."""
    if config is None:
        return None
    servers = {DEFAULT_SERVER: config["url"]}
    routes = [Route("*", DEFAULT_SERVER)]
    if config["mode"] == "per-repo":
        mapped = read_servers_file()
        names = {_url_key(config["url"]): DEFAULT_SERVER}
        for url in sorted(set(mapped.values())):
            if _url_key(url) in names:
                continue
            name, parts = _host_name(url), urlsplit(url)
            if name in servers and parts.port:
                name = f"{name}-{parts.port}"[:32]
            base, count = name, 2
            while name in servers:
                suffix = f"-{count}"
                name, count = f"{base[: 32 - len(suffix)]}{suffix}", count + 1
            names[_url_key(url)] = name
            servers[name] = url
        seen = set()
        for remote, url in sorted(mapped.items()):
            if any(character in remote for character in "*?[]") or remote.lower() in seen:
                continue
            seen.add(remote.lower())
            routes.append(Route(remote, names[_url_key(url)]))
    return Routing(servers, routes, "old files")


def read_routing(config=None):
    """Named servers and routes: servers.toml, else the old files converted in memory, else None.

    config is the old server file as read_config() returns it, for a caller that
    has read it already; None reads it here when servers.toml is missing."""
    path = routes_path()
    if path.is_file():
        try:
            return parse_routing(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as error:
            raise _routes_error(f"can't be read: {error}") from None
    return _from_old_files(config if config is not None else read_server_file())


def _toml_string(value):
    # A JSON string is a valid TOML basic string: the same quotes and escapes.
    return json.dumps(value)


def render_routing(routing):
    """servers.toml's text for a Routing."""
    lines = ["# Written by agent-memory. Change it with `agent-memory server` and `agent-memory route`.", ""]
    for name in sorted(routing.servers):
        lines += [f"[servers.{name}]", f"url = {_toml_string(routing.servers[name])}", ""]
    for route in routing.routes:
        lines += ["[[routes]]", f"repo = {_toml_string(route.repo)}", f"home = {_toml_string(route.home)}"]
        if route.read:
            lines.append(f"read = [{', '.join(_toml_string(name) for name in route.read)}]")
        lines.append("")
    return "\n".join(lines)


def write_routing(routing):
    """Write servers.toml, mode 0600, then the token changes routing holds.

    What it writes is read back first, so a broken file is never left. A
    command that fails before this call has written nothing, tokens included."""
    text = render_routing(routing)
    parse_routing(text)
    _write_private(routes_path(), text)
    for url, token in routing.tokens.items():
        save_token(url, token)
    return routes_path()


def editable_routing():
    """(Routing to change, moved) for a command that writes the config. It writes nothing itself.

    Without servers.toml, the old files are converted as read_routing does, and
    moved is True: the caller's write_routing creates servers.toml, and the old
    files are no longer read. The default server's token goes into tokens then,
    since servers.toml finds a token by URL there alone: in shared mode the
    server file's own (a stale tokens line, which shared mode never read, is
    replaced or removed); in per-repo mode a tokens line for that URL wins, as
    it did for a mapped remote. Nothing else is deleted."""
    if routes_path().is_file():
        return read_routing(), False
    config = read_server_file()
    routing = _from_old_files(config) or Routing({}, [], str(routes_path()))
    if config is not None:
        held = read_tokens()
        if config["mode"] == "shared" or config["url"] not in held:
            if config["token"]:
                routing.tokens[config["url"]] = config["token"]
            elif config["url"] in held:
                routing.tokens[config["url"]] = None
    return routing, config is not None


def add_default_server(url):
    """For a CLI with no config at all: servers.toml with the server default at url and a * route. Returns its path."""
    return write_routing(Routing({DEFAULT_SERVER: clean_url(url)}, [Route("*", DEFAULT_SERVER)], str(routes_path())))


def has_config():
    """True when the CLI has a config to keep: servers.toml, or the old server file."""
    return routes_path().exists() or (config_dir() / "server").exists()


def old_files_note(moved):
    """The one line a command prints when its write moved the old config into servers.toml, else ""."""
    if not moved:
        return ""
    return (
        f"moved the CLI's config into {routes_path()}; {config_dir() / 'server'} and {config_dir() / 'servers'} "
        "are no longer read, and are left as they were"
    )


def server_name_for(url, routing):
    """The name of the server at url, or a new name from its host that no server has yet."""
    url = clean_url(url)
    for name, known in routing.servers.items():
        if known == url:
            return name
    name, parts = _host_name(url), urlsplit(url)
    if name in routing.servers and parts.port:
        name = f"{name}-{parts.port}"[:32]
    base, count = name, 2
    while name in routing.servers:
        suffix = f"-{count}"
        name, count = f"{base[: 32 - len(suffix)]}{suffix}", count + 1
    return name


def set_route(routing, pattern, home, read=()):
    """Add or replace the route for pattern (case doesn't matter). Returns the Route."""
    pattern = _check_pattern(pattern, "a route")
    for name in [home, *read]:
        if name not in routing.servers:
            raise ConfigError(f"there is no server named {name!r}: add it with agent-memory server add {name} --url <url>")
    route = Route(pattern, home, [name for name in read if name != home])
    for index, existing in enumerate(routing.routes):
        if existing.repo.lower() == pattern.lower():
            routing.routes[index] = route
            return route
    routing.routes.append(route)
    return route


def routes_using(routing, name):
    """[(pattern, "home" or "read")] for each route that names the server."""
    used = []
    for route in routing.routes:
        if route.home == name:
            used.append((route.repo, "home"))
        elif name in route.read:
            used.append((route.repo, "read"))
    return used


def route_for(remote_id, routing):
    """The route a remote id takes: an exact pattern first, then the glob with the
    longest text before its first *, then *. Case doesn't matter. ConfigError when none fits."""
    remote = (remote_id or "").strip().lower()
    if remote:
        for route in routing.routes:
            if not route.glob and route.repo.lower() == remote:
                return route
        globs = [route for route in routing.routes if route.glob and route.repo != "*"]
        globs.sort(key=lambda route: (len(route.repo.split("*", 1)[0]), len(route.repo)), reverse=True)
        for route in globs:
            if fnmatch.fnmatchcase(remote, route.repo.lower()):
                return route
    for route in routing.routes:
        if route.repo == "*":
            return route
    if remote:
        raise ConfigError(
            f"no route sends {remote_id} to a server, and there is no * route: run "
            f"agent-memory route set {remote_id} <server>, or route set '*' <server>"
        )
    raise ConfigError("this repo has no remote id, and there is no * route: run agent-memory route set '*' <server>")


def target(remote_id=None, config=None):
    """(url, token) of the server a repo's memories go to, its route's home, or None when no server is configured.

    config is the old server file, as read_config() returns it. Without
    servers.toml it is the routes; with it, it only gives its token for its own
    url. The token is the one tokens names for that url, else the server
    file's when the url is the same. With only the old files, in shared mode or
    for no remote id, it is the server file's own token, as it always was.
    """
    config = config if config is not None else read_config()
    routing = read_routing(config)
    if routing is None:
        return None
    if routing.source == "old files" and (config["mode"] == "shared" or not remote_id):
        # As before routes: the server file's url and its own token. tokens isn't read here.
        return config["url"], config["token"]
    url = routing.servers[route_for(remote_id, routing).home]
    token = read_tokens().get(url)
    if token is None and config is not None and url == config["url"]:
        token = config["token"]
    return url, token


def token_for(url, config=None):
    """The token for a server url: the server file's for its own url, else the tokens file's."""
    config = config if config is not None else read_config()
    url = clean_url(url)
    if config is not None and url == config["url"]:
        return config["token"]
    return read_tokens().get(url)


def _write_private(path, text):
    """Write text with mode 0600, also when the file already exists with looser bits."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def write_config(url, token=None, mode="shared"):
    """Write the server file. A missing token means none (auth off)."""
    lines = ["# Written by agent-memory connect.", f"url = {clean_url(url)}", f"mode = {_mode(mode, 'mode')}"]
    if token:
        lines.append(f"token = {token}")
    path = config_dir() / "server"
    _write_private(path, "\n".join(lines) + "\n")
    return path


def _set_line(name, key, value, private):
    """Set key = value in a key = value file, keeping every other line. value None removes it."""
    path = config_dir() / name
    kept = []
    if path.is_file():
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.split("#", 1)[0].strip()
            if "=" in line and line.partition("=")[0].strip() == key:
                continue
            kept.append(raw)
    if value is not None:
        kept.append(f"{key} = {value}")
    text = "\n".join(kept) + "\n" if kept else ""
    if private:
        _write_private(path, text)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return path


def save_token(url, token):
    """Keep url's token in tokens (mode 0600). None removes it."""
    return _set_line("tokens", clean_url(url), token or None, private=True)


def map_repo(remote_id, url, token=None):
    """Per-repo mode: send remote_id to url, with that url's token (none removes it)."""
    url = clean_url(url)
    servers = _set_line("servers", remote_id, url, private=False)
    tokens = _set_line("tokens", url, token or None, private=True)
    return servers, tokens


def check_token(token):
    text = (token or "").strip()
    if not text:
        return None
    if any(character.isspace() for character in text) or not text.isprintable():
        raise ConfigError("a token is one word with no spaces")
    return text


class _NoRedirects(HTTPRedirectHandler):
    """Never follow a redirect. urllib would send the Authorization header to
    whatever host Location names, https to http included, and turn a POST into
    a GET. The API never redirects, so a 3xx is answered as an error."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = build_opener(_NoRedirects)
_POOL = http_pool.ConnectionPool()


def close_pool():
    """Close idle HTTP keep-alive connections held by Client."""
    _POOL.close()


atexit.register(close_pool)


class Client:
    """One server. Every call returns the decoded JSON or raises ServerError / ServerUnreachable."""

    def __init__(self, url, token=None, timeout=TIMEOUT, opener=None):
        self.url = clean_url(url)
        self.token = token
        self.timeout = timeout
        self._open = opener

    def request(self, method, path, body=None, params=None):
        target_url = self.url + path
        if params:
            target_url += "?" + urlencode({key: value for key, value in params.items() if value is not None})
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": USER_AGENT}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        opener = self._open
        if opener is None and http_pool.uses_proxy(target_url):
            opener = _OPENER.open
        if opener is not None:
            request = Request(target_url, data=data, method=method, headers=headers)
            try:
                with opener(request, timeout=self.timeout) as response:
                    raw = response.read()
            except HTTPError as error:
                with contextlib.closing(error):
                    raw = error.read() or b""
                self._raise_http_error(error.code, error.reason, error.headers, raw)
            except (URLError, TimeoutError, OSError, http.client.HTTPException) as error:
                reason = getattr(error, "reason", error)
                raise ServerUnreachable(f"the server at {self.url} did not answer: {reason}") from None
        else:
            try:
                status, reason, resp_headers, raw = _POOL.request(
                    method, target_url, body=data, headers=headers, timeout=self.timeout
                )
            except (TimeoutError, OSError, http.client.HTTPException, ValueError) as error:
                raise ServerUnreachable(f"the server at {self.url} did not answer: {error}") from None
            if status < 200 or status >= 300:
                self._raise_http_error(status, reason, resp_headers, raw)
        try:
            return json.loads(raw) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ServerUnreachable(f"{self.url}{path} did not answer with JSON; is that the agent-memory server?") from None

    def _raise_http_error(self, status, reason, headers, raw):
        try:
            decoded = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            decoded = {}
        message = decoded.get("error") if isinstance(decoded, dict) else None
        if 300 <= status < 400:
            location = headers.get("Location") if headers is not None else None
            message = (
                f"the server redirected to {location or 'another URL'}, and agent-memory "
                "never follows a redirect; connect to the URL it should use instead"
            )
        raise ServerError(status, message or reason or "error", decoded if isinstance(decoded, dict) else {}, url=self.url) from None

    def health(self):
        return self.request("GET", "/v1/health")

    def whoami(self):
        return self.request("GET", "/v1/whoami")

    def list_memories(self, **filters):
        return self.request("GET", "/v1/memories", params=filters)["memories"]

    def get_memory(self, document_id):
        """One memory, or None for a 404."""
        try:
            return self.request("GET", "/v1/memories/" + quote(document_id, safe=""))
        except ServerError as error:
            if error.status == 404:
                return None
            raise

    def search(self, query, limit=None, **filters):
        """POST /v1/search: {query, filter, results, not_yet_searchable}, best match first."""
        body = {"query": query, **{key: value for key, value in filters.items() if value is not None}}
        if limit is not None:
            body["limit"] = limit
        answer = self.request("POST", "/v1/search", body)
        if not isinstance(answer, dict) or not isinstance(answer.get("results"), list):
            raise ServerUnreachable(f"{self.url}/v1/search answered without results; is that the agent-memory server?")
        return answer

    def repos(self):
        """GET /v1/repos: [{repo, memories, last_occurred_at}], by repo."""
        answer = self.request("GET", "/v1/repos")
        repos = answer.get("repos") if isinstance(answer, dict) else None
        if not isinstance(repos, list):
            raise ServerUnreachable(f"{self.url}/v1/repos answered without repos; is that the agent-memory server?")
        return repos

    def commits_status(self, repo, shas):
        answer = self.request("POST", "/v1/commits/status", {"repo": repo, "shas": list(shas)})
        commits = answer.get("commits") if isinstance(answer, dict) else None
        if not isinstance(commits, dict):
            raise ServerUnreachable(f"{self.url}/v1/commits/status answered without commits; is that the agent-memory server?")
        return commits

    def mint_token(self, label):
        """A read-only child of this client's token, for an editor: {id, token, ...}. The same label replaces the earlier one."""
        answer = self.request("POST", "/v1/tokens", {"label": label})
        if not isinstance(answer, dict) or not isinstance(answer.get("token"), str) or not answer["token"]:
            raise ServerUnreachable(f"{self.url}/v1/tokens answered without a token; is that the agent-memory server?")
        check_token(answer["token"])
        return answer

    def import_rows(self, memories, rejections):
        return self.request("POST", "/v1/admin/import", {"memories": list(memories), "rejections": list(rejections)})


def _version_tuple(value):
    try:
        return tuple(int(part) for part in str(value).split("."))
    except ValueError:
        return None


DEFAULT_PORT = 8765


def setup_record():
    """~/.config/agent-memory/setup as {key: value}, which agent-memory setup writes.

    `dir` is the default server's folder when --dir chose it; `dir.<name>` and
    `port.<name>` are a named server's. Only a whole line starting with # is a
    comment, because a folder's name may hold a #. The last key wins.
    """
    try:
        lines = (config_dir() / "setup").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return {}
    found = {}
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and not line.lstrip().startswith("#") and key.strip():
            found[key.strip()] = value.strip()
    return found


def recorded_ports(record=None):
    """{name: port} for each named server agent-memory setup recorded."""
    record = setup_record() if record is None else record
    ports = {}
    for key, value in record.items():
        if key.startswith("port.") and value.isdigit():
            ports[key[len("port.") :]] = int(value)
    return ports


def local_instance(url):
    """The setup server url names: "" for the default one on 8765, a name for a
    named one on its recorded port, None for any other url (a team or remote server)."""
    parts = urlsplit(url or "")
    try:
        if parts.hostname not in {"127.0.0.1", "localhost"} or parts.port is None:
            return None
        port = parts.port
    except ValueError:
        return None
    if port == DEFAULT_PORT:
        return ""
    for name, recorded in recorded_ports().items():
        if recorded == port:
            return name
    return None


def _is_local_server(url):
    """True for a server agent-memory setup runs: 127.0.0.1 or localhost on 8765, or on a named server's port."""
    return local_instance(url) is not None


def version_line(health, cli, url=None):
    """One line when the server's /v1/health version differs from the CLI's, else "".

    A health answer with no version comes from a server older than 0.2.0. The
    advice to run `agent-memory setup` fits only a server setup runs: a newer
    server needs a newer CLI, and another URL is a team or remote server that
    setup doesn't manage. url is that server's URL; None means the default local one.
    """
    if not isinstance(health, dict):
        return ""
    seen = health.get("version")
    if seen == cli:
        return ""
    name = "" if url is None else local_instance(url)
    shown = seen or "a version older than 0.2.0"
    if name is None:
        return f"the server at {url} runs {shown} and this CLI is {cli}"
    old, new = _version_tuple(seen), _version_tuple(cli)
    which = f"the server {name}" if name else "the server"
    if old is not None and new is not None and old > new:
        return f"{which} runs {seen} and this CLI is {cli}: upgrade this CLI"
    command = f"agent-memory setup --name {name}" if name else "agent-memory setup"
    return f"{which} runs {shown} and this CLI is {cli}: run `{command}` to upgrade the server"


def login_command(url):
    """agent-memory login, with the server's name when url is a server other than default."""
    try:
        routing = read_routing() if url else None
    except ConfigError:
        routing = None
    for name, known in sorted((routing.servers if routing else {}).items()):
        if known == url and name != DEFAULT_SERVER:
            return f"agent-memory login {name}"
    return "agent-memory login"


def explain(error):
    """One line for a person, with what to do next."""
    if isinstance(error, ServerError):
        if error.status == 401:
            command = login_command(getattr(error, "url", None))
            if (error.body or {}).get("code") == "expired":
                # The server's own words say how to renew: agent-memory login for a sign-in token.
                return f"{error.message.replace('agent-memory login', command)}."
            return (
                f"{error.message}. If it has sign-in, run {command}; else connect again with --token-stdin, "
                "or server add <name> --url <url> --token-stdin."
            )
        if error.status == 403:
            return f"{error.message}. Ask for a token with that scope, then run agent-memory connect again."
        return f"the server refused: {error.message} ({error.status})"
    return str(error)

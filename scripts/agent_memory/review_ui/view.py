"""Review page view-model: server status, whoami caching, and Send to choices.

Layer 4 of the agent_memory package: pure data/status queries, zero HTML or HTTP server code.
"""

from urllib.parse import urlparse

import outbox
import server_client

from agent_memory import delivery, runtime


def page_status():
    """What the banner and the identity fields need: the server, whoami, and the outbox."""
    root = runtime.store_root()
    status = {
        "configured": False,
        "url": None,
        "connected": False,
        "error": "",
        "who": None,
        "config": None,
        "outbox": outbox.summary(root),
        "failed": outbox.failed(root),
    }
    try:
        config = server_client.read_config()
    except server_client.ConfigError as error:
        status["error"] = str(error)
        return status
    if config is None:
        status["error"] = delivery.NO_SERVER
        return status
    status.update(configured=True, url=config["url"], config=config, whos={})
    try:
        who = server_client.Client(config["url"], config["token"], delivery.PAGE_TIMEOUT).whoami()
    except (server_client.ServerError, server_client.ServerUnreachable) as error:
        status["error"] = server_client.explain(error)
        status["whos"][config["url"]] = None
        note_refused(status, config["url"], error)
        return status
    if isinstance(who, dict):
        status.update(connected=True, who=who)
        status["whos"][config["url"]] = who
    return status


def note_refused(status, url, error):
    """A 4xx from whoami: the server answered and turned this CLI down. Approve and Reject then get the same
    answer, and deliver() queues nothing (it raises Refused); only no answer or a 5xx queues."""
    if isinstance(error, server_client.ServerError) and error.status < 500:
        status.setdefault("refused", set()).add(url)


def refused(status, url):
    """Whether url answered whoami with a 4xx on this page."""
    return url in ((status or {}).get("refused") or ())


def server_who(status, url, token):
    """(pinned, whoami) for one server, asked once per page."""
    whos = status.setdefault("whos", {})
    if url not in whos:
        try:
            found = server_client.Client(url, token, delivery.PAGE_TIMEOUT).whoami()
        except (server_client.ServerError, server_client.ServerUnreachable) as error:
            found = None
            status.setdefault("errors", {})[url] = server_client.explain(error)
            note_refused(status, url, error)
        whos[url] = found if isinstance(found, dict) else None
    who = whos[url]
    return bool(token) and (who is None or who.get("auth") == "on"), who


def server_names(status):
    """url -> server name, as servers.toml (or the old files, converted) names them. {} without a server."""
    try:
        routing = server_client.read_routing() if (status or {}).get("config") else None
    except server_client.ConfigError:
        return {}
    return {url: name for name, url in routing.servers.items()} if routing else {}


def bundle_home(status, remote):
    """(name, url) of the server a bundle of remote goes to by default, its route's home. None when there is none."""
    try:
        routing = server_client.read_routing() if (status or {}).get("config") else None
        route = server_client.route_for(remote, routing) if routing else None
    except server_client.ConfigError:
        return None
    return (route.home, routing.servers[route.home]) if route else None


def host_of(url):
    """127.0.0.1:8765 for http://127.0.0.1:8765: the part of a server's URL a person tells servers apart by."""
    parsed = urlparse(url or "")
    return (parsed.netloc + parsed.path.rstrip("/")) or (url or "")


def server_view(status, remote):
    """(pinned, whoami) for the server that keeps remote's memories, as the page shows it.

    pinned means the server takes person from a token: there is a token, and
    whoami says auth is on (or didn't answer). In per-repo mode each server is
    asked once per page.
    """
    config = (status or {}).get("config")
    if not config:
        return False, None
    try:
        url, token = server_client.target(remote or None, config)
    except server_client.ConfigError:
        return False, None
    # The banner shows these: the servers the page's bundles go to by default.
    status.setdefault("homes", set()).add(url)
    return server_who(status, url, token)


def send_to_choices(status, remote):
    """[(name, url, token)] a session or note bundle of remote may go to: its home first, then each other
    server its route reads that answers and lets this CLI's token write. [] when there is nothing to choose."""
    if not (status or {}).get("config"):
        return []
    try:
        routing = server_client.read_routing()
        route = server_client.route_for(remote, routing) if routing else None
    except server_client.ConfigError:
        return []
    if route is None:
        return []
    # The home server is one the page's bundles go to by default: the banner shows it, as server_view does.
    status.setdefault("homes", set()).add(routing.servers[route.home])
    if len(route.reads()) < 2:
        return []
    choices = []
    for name in route.reads():
        url = routing.servers[name]
        token = server_client.token_for(url)
        _pinned, who = server_who(status, url, token)
        can_write = who is not None and (who.get("auth") == "off" or "write" in (who.get("scopes") or []))
        if name == route.home or can_write:
            choices.append((name, url, token))
    return choices if len(choices) > 1 else []


def identity_summary(status, iden, remote, choices):
    """{org, team, person} as the home server will file the note, and whether a person must look.

    With Send to it is home's: the block sent without JS. A blank value needs a look only when the
    page fills it from the identity file, because a token fills its own.
    """
    if choices:
        _name, url, token = choices[0]
        pinned, who = server_who(status, url, token)
    else:
        pinned, who = server_view(status, remote)
    if pinned:
        who = who or {}
        if who.get("auth") == "on":
            return {"org": who.get("org") or "", "team": who.get("team") or "", "person": who.get("person") or ""}, False
        return {"org": "your token's", "team": "your token's", "person": "set by your token", "token": True}, False
    values = {key: iden.get(key) or "" for key in ("org", "team", "person")}
    return values, not all(values.values())

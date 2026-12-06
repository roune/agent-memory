"""CLI handlers for list, flush, sync, connect, server, and route commands.

Layer 4 of the agent_memory package: depends on Layers 0-2 (editors, mcp_local,
outbox, server_client, server_setup, runtime, repo, delivery).
"""

import argparse
import json
import os
import sys

import editors
import outbox
import signin_client
import server_client

from agent_memory import delivery, repo, runtime

LIST_FILTERS = ("team", "org", "repo", "person", "since", "until", "kind", "domain", "tool", "session_id", "limit", "offset")
MCP_LABEL = "agent-memory-mcp"


def _server_config():
    try:
        return server_client.read_config()
    except server_client.ConfigError as error:
        raise SystemExit(str(error)) from None


def list_from_server(args, config):
    """Ask one server: --server by name, else the home server of --database, --repo or this folder's repo."""
    name = (getattr(args, "server", None) or "").strip()
    remote = (args.database or "").strip()
    try:
        if name:
            if remote:
                raise SystemExit("--server and --database each pick a server; pass one")
            routing = server_client.read_routing(config)
            url = (routing.servers if routing else {}).get(name)
            if url is None:
                raise SystemExit(f"there is no server named {name!r}: agent-memory server list shows them")
            token = server_client.token_for(url, config)
        else:
            remote = remote or (args.repo or "").strip() or repo.git_remote_repo_id(repo.git_root(os.getcwd()))
            url, token = server_client.target(remote or None, config)
        filters = {field: getattr(args, field) for field in LIST_FILTERS}
        hits = server_client.Client(url, token).list_memories(**filters)
    except (server_client.ConfigError, server_client.ServerError, server_client.ServerUnreachable) as error:
        raise SystemExit(server_client.explain(error)) from None
    print(json.dumps(hits, indent=2))
    return 0


def list_memories(args):
    config = _server_config()
    if config is None:
        raise SystemExit(delivery.NO_SERVER)
    delivery.warn_legacy()
    delivery.sync_first(quiet=False)
    return list_from_server(args, config)


def flush_cmd(args):
    """Retired with the cutover: Approve sends to the server, and the outbox holds what waits."""
    print("flush is retired: use `agent-memory sync`", file=sys.stderr)
    return 1


def resolve_failed(root, name, choice, replace_link=False):
    """sync --resolve: settle one item in outbox/failed/. Exit 1 when it stays there."""
    try:
        done = outbox.resolve(root, name, choice, delivery.client_for, replace_link=replace_link)
    except outbox.ResolveError as error:
        print(f"resolve: {error}", file=sys.stderr)
        return 1
    except (server_client.ServerError, server_client.ServerUnreachable) as error:
        print(f"resolve: {server_client.explain(error)}. The item stays in {outbox.failed_root(root)}.", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"resolve failed: {error}", file=sys.stderr)
        return 1
    item = done["item"] or {}
    if done["choice"] == "drop":
        body = item.get("body") if isinstance(item.get("body"), dict) else {}
        if item.get("stored_id"):
            print(f"dropped {done['name']}: the server keeps {item['stored_id']} as it is")
        else:
            print(f"dropped {done['name']}")
        if item.get("op") == "memory" and body.get("text"):
            print("The queued text was:")
            print(body["text"])
        elif item.get("op") == "rejection" and body.get("shas"):
            print(f"It rejected, in {body.get('repo') or '?'}: {', '.join(map(str, body['shas']))}")
        elif done.get("raw") or item.get("raw"):
            print("The file held:")
            print(done.get("raw") or item.get("raw"))
    elif done["already"]:
        print(f"{done['id']} already keeps this text; removed {done['name']}")
    else:
        sent = f"sent as {done['id']}" if done.get("id") else "sent"
        print(f"{sent}, which supersedes {done['supersedes']}; removed {done['name']}")
        if done.get("dropped_link"):
            print(f"note: the queued memory named {done['dropped_link']} in supersedes; it now supersedes {done['supersedes']}")
    return 0


def sync_cmd(args):
    """Send the outbox to the server, in order. Exit 1 when anything is left waiting or failed."""
    root = runtime.store_root()
    if not args.quiet:
        delivery.warn_legacy()
    if getattr(args, "resolve", None):
        if args.quiet:
            print("sync: --quiet doesn't go with --resolve, which says what it did", file=sys.stderr)
            return 2
        return resolve_failed(root, *args.resolve, replace_link=getattr(args, "replace_link", False))
    if getattr(args, "replace_link", False):
        print("sync: --replace-link goes with --resolve <item> supersede", file=sys.stderr)
        return 2
    try:
        report = outbox.sync(root, delivery.client_for, retry=args.retry_failed)
    except OSError as error:
        if args.quiet:
            runtime.log(f"sync failed: {error}")
            return 1
        raise SystemExit(f"sync failed: {error}") from None
    lines = report.lines(root)
    if not args.quiet:
        delivery.warn_ending()
    if args.quiet:
        if report.sent or report.failed or report.stopped:
            for line in lines:
                runtime.log(f"sync: {line}")
    else:
        for line in lines:
            print(line)
        details = outbox.describe_failed(root)
        if details:
            print()
            print(f"In {outbox.failed_root(root)}:")
            for line in details:
                print(line)
    left = outbox.summary(root)
    return 1 if left["queued"] or left["failed"] or report.failed else 0


def read_token_plan(routing):
    """[(name, url, action, token)] for each server, and [(name, url, why)] for those it can't have a token for.

    Asks each with /v1/whoami; mints nothing. action is "none" (auth off),
    "keep" (the token read-tokens.json holds still works), "mint" (a read-only
    child of the CLI's read-and-write token) or "store" (the CLI's own token
    can only read, as another owner's usually does, so agent-memory mcp uses
    it as it is). A token that can't write but can do more than read, such as
    migrate's read and admin, is never stored: admin can write through
    /v1/admin/import."""
    import mcp_local

    saved = mcp_local.read_token_entries()
    plans, failures = [], []
    for name in sorted(routing.servers):
        url = routing.servers[name]
        try:
            token = server_client.token_for(url)
            who = server_client.Client(url, token).whoami()
        except (server_client.ServerError, server_client.ServerUnreachable) as error:
            failures.append((name, url, server_client.explain(error)))
            continue
        except server_client.ConfigError as error:
            failures.append((name, url, str(error)))
            continue
        if who.get("auth") == "off":
            plans.append((name, url, "none", None))
            continue
        held = saved.get(url)
        if held and held.get("minted") is False and held.get("token") != token:
            # A token stored as it is follows the CLI's: after connect rotates it, the new one is stored.
            held = None
        if held:
            try:
                server_client.Client(url, held["token"]).whoami()
                plans.append((name, url, "keep", None))
                continue
            except server_client.ServerError as error:
                if error.status != 401:
                    failures.append((name, url, server_client.explain(error)))
                    continue
            except server_client.ServerUnreachable as error:
                failures.append((name, url, server_client.explain(error)))
                continue
        scopes = set(who.get("scopes") or [])
        if {"read", "write"} <= scopes:
            plans.append((name, url, "mint", token))
        elif scopes == {"read"}:
            plans.append((name, url, "store", token))
        elif "read" in scopes:
            failures.append((
                name,
                url,
                f"your token for it has {', '.join(sorted(scopes))}: agent-memory mcp keeps only a token that can just "
                "read, and minting one takes a token with read and write",
            ))
        else:
            failures.append((name, url, "its token can't read, so agent-memory mcp couldn't ask it"))
    return plans, failures


def save_read_token_plan(plans):
    """Mint or store each server's read token, keeping read-tokens.json's others. Returns [(name, url, why)] for those that failed."""
    import mcp_local

    entries = mcp_local.read_token_entries()
    own = set(server_client.read_tokens().values())
    failures = []
    for name, url, action, token in plans:
        if action == "store":
            entries[url] = {"token": token, "token_id": None, "minted": False}
        elif action == "mint":
            try:
                minted = server_client.Client(url, token).mint_token(MCP_LABEL)
            except (server_client.ServerError, server_client.ServerUnreachable, server_client.ConfigError) as error:
                why = error if isinstance(error, server_client.ConfigError) else server_client.explain(error)
                failures.append((name, url, f"minting its read token failed: {why}"))
                continue
            if minted["token"] in own or minted["token"] == token:
                failures.append((name, url, "the server answered with the CLI's own token, which agent-memory mcp never holds"))
                continue
            entries[url] = {"token": minted["token"], "token_id": minted.get("id"), "minted": True}
    mcp_local.save_read_tokens(entries)
    return failures


def connect_editors(args):
    """Register agent-memory mcp in each editor, and save a read token for each server. Writes only after a yes."""
    for flag, value in (("--url", args.url), ("--token-stdin", args.token_stdin), ("--mode", args.mode), ("--repo", args.repo)):
        if value:
            raise SystemExit(f"--editor uses the servers connect already wrote; run connect {flag} on its own first")
    try:
        tools, notes = editors.parse_editors(args.editor)
        record = editors.read_record()
        routing, moved = server_client.editable_routing()
    except server_client.ConfigError as error:
        raise SystemExit(str(error)) from None
    for line in notes:
        print(line)
    if not tools:
        return 0
    if not routing.servers:
        raise SystemExit(delivery.NO_SERVER)
    command = str(runtime.hook_bin())

    # Each server's read token, checked with whoami. Nothing is minted before the yes.
    plans, skipped = read_token_plan(routing)

    # Each editor: the one stdio entry, and the HTTP entries an earlier connect --editor wrote, which it replaces.
    home_dir = runtime.home()
    plan = []
    stdio = {editors.DEFAULT_NAME: editors.Stdio(command)}
    try:
        for tool in tools:
            owned = editors.ours(tool, home_dir, record)
            remove = [name for name in owned if name != editors.DEFAULT_NAME]
            editors.check(tool, home_dir, stdio, remove)
            present = editors.current_entries(tool, home_dir)
            plan.append((tool, present, owned, remove))
    except editors.EditorError as error:
        raise SystemExit(str(error)) from None

    # An old HTTP entry gives way only once agent-memory mcp has a token for its server, so it never loses one.
    replaced = {
        editors.server_of(record[tool][name]).rstrip("/")
        for tool, _present, owned, _remove in plan
        for name in owned
        if "url" in record[tool][name]
    }

    def blocking(failures):
        return [url for _name, url, _why in failures if url.rstrip("/") in replaced]

    def say_skipped(failures, indent=""):
        for name, url, why in failures:
            print(f"{indent}{name} ({url}): skipped: {why}")
        if failures:
            print(
                f"{indent}agent-memory mcp shows a skipped server as unavailable. Once it answers, run this again "
                "if it needs a read token."
            )

    if not args.print and blocking(skipped):
        say_skipped(skipped)
        raise SystemExit(
            "no editor file was written: the old entry for those servers would be removed before agent-memory mcp "
            "could ask them. Fix the cause, or remove the server with agent-memory server remove, then run this again."
        )

    actions = {
        "none": "auth is off, so it needs no token",
        "keep": "keeps its read token",
        "mint": f"a new read-only token, label {MCP_LABEL}",
        "store": "your token for it can only read, so agent-memory mcp uses it as it is",
    }

    def say_plans():
        print("It asks every server a repo reads. Read tokens for it, in read-tokens.json:")
        for name, url, action, _token in plans:
            print(f"  {name} ({url}): {actions[action]}")
        say_skipped(skipped, "  ")

    def move_config():
        if moved:
            # agent-memory mcp reads servers.toml only, so the old files' routes are written out first.
            server_client.write_routing(routing)
            print(server_client.old_files_note(moved))

    if args.print:
        move_config()
        say_plans()
        failed = save_read_token_plan(plans)
        say_skipped(failed)
        for tool in tools:
            print(f"{tool}:")
            for line in editors.shown(tool, editors.DEFAULT_NAME, editors.Stdio(command)).splitlines():
                print(f"  {line}")
        print(f"Read tokens for agent-memory mcp are in {server_client.config_dir() / 'read-tokens.json'}. No editor file was written.")
        return 0

    print(f"This will write one MCP entry, {editors.DEFAULT_NAME}, that runs `{command} mcp`:")
    for tool, present, owned, remove in plan:
        print(f"  {tool}: {editors.display(tool, home_dir)}")
        if editors.DEFAULT_NAME in present and editors.DEFAULT_NAME not in owned:
            print(f"    {editors.DEFAULT_NAME}: replaces an entry you added")
        for name in remove:
            print(f"    {name}: removed, agent-memory mcp asks its server")
    say_plans()
    print("Other MCP servers in those files are left in place.")
    if not args.yes:
        if not sys.stdin.isatty():
            raise SystemExit("re-run in a terminal, or pass --yes (or --print to only print the lines)")
        try:
            answer = input("Write these entries? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in {"y", "yes"}:
            print("editor configs left unchanged; no token was minted")
            args._written = False
            return 0

    move_config()
    failed = save_read_token_plan(plans)
    if blocking(failed):
        for name, url, why in failed:
            print(f"{name} ({url}): {why}")
        print("No editor file was written; the read tokens that worked are saved. Fix the cause, then run this again.")
        return 1
    say_skipped(failed)
    for tool, _present, owned, remove in plan:
        try:
            path = editors.apply(tool, home_dir, stdio, remove)
        except editors.EditorError as error:
            raise SystemExit(str(error)) from None
        entries = record.setdefault(tool, {})
        revoke = [
            (editors.server_of(entries[name]), entries[name]["token_id"])
            for name in owned
            if entries.get(name, {}).get("token_id")
        ]
        for name in remove:
            entries.pop(name, None)
        entries[editors.DEFAULT_NAME] = editors.Stdio(command).recorded()
        editors.write_record(record)
        print(f"wrote {tool}: {path} ({editors.DEFAULT_NAME} runs {command} mcp)")
        for server, token_id in revoke:
            print(f"  the old {tool} entry's read token stays valid until revoked, on {server}: agent-memory-server token revoke {token_id}")
    print("Restart the editors to pick up the change. Pi keeps capture through its extension and has no MCP entry.")
    if hasattr(args, "_written"):
        args._written = True
    return 0


def say_followers(routing, name, before, url):
    """When a server's URL changed, name the routes other than * that now go to the new URL with it."""
    if not before or before == url:
        return
    following = [f"{r} ({role})" for r, role in server_client.routes_using(routing, name) if r != "*"]
    if following:
        print(f"these routes use {name}, so they now go to {url} too: {', '.join(following)}")


def read_token_stdin(args):
    """The token on stdin's first line with --token-stdin, else None."""
    if not getattr(args, "token_stdin", False):
        return None
    token = server_client.check_token(sys.stdin.readline())
    if not token:
        raise server_client.ConfigError("--token-stdin read an empty line")
    return token


def check_server(url, token, timeout=server_client.TIMEOUT):
    """/v1/whoami on url, or SystemExit saying what to do. Nothing is written before it answers.

    A 401 from a server with sign-in names --sign-in."""
    try:
        return server_client.Client(url, token, timeout).whoami()
    except (server_client.ServerError, server_client.ServerUnreachable) as error:
        message = server_client.explain(error)
        if isinstance(error, server_client.ServerError) and error.status == 401:
            try:
                signin_client.metadata(url, timeout=min(timeout, 5.0))
            except signin_client.SignInError:
                pass
            else:
                message = f"{error.message}. {url} has sign-in: add --sign-in to sign in with your organization's account."
        raise SystemExit(message) from None


def save_routing(routing, moved, url=None, token=None, who=None):
    """Write servers.toml and the token changes, and say once that the old files are no longer read.

    With auth on, url's token is the one given (None keeps the saved one).
    With auth off (who says so), a token saved for url is removed: Approve
    takes a token to mean the server pins person, and an auth-off server
    then refuses the note."""
    if who is not None and who.get("auth") == "off":
        if url in server_client.read_tokens() or routing.tokens.get(url):
            routing.tokens[url] = None
            print(f"removed the token saved for {url}: the server has auth off")
    elif url and token:
        routing.tokens[url] = token
    path = server_client.write_routing(routing)
    note_text = server_client.old_files_note(moved)
    if note_text:
        print(note_text)
    return path


def editable():
    try:
        return server_client.editable_routing()
    except server_client.ConfigError as error:
        raise SystemExit(str(error)) from None


def routing_or_exit():
    try:
        routing = server_client.read_routing()
    except server_client.ConfigError as error:
        raise SystemExit(str(error)) from None
    if routing is None:
        raise SystemExit(delivery.NO_SERVER)
    return routing


def connect_cmd(args, token=None):
    """Check the server with /v1/whoami, then write the config. Nothing is written when the check fails.

    token: one --sign-in just got, in place of --token-stdin."""
    if getattr(args, "editor", ""):
        return connect_editors(args)
    if getattr(args, "print", False) or getattr(args, "yes", False):
        raise SystemExit("--print and --yes go with --editor")
    if not args.url:
        raise SystemExit("connect needs --url <server>, or --editor <tools>")
    try:
        url = server_client.clean_url(args.url)
        token = token or read_token_stdin(args)
        remote = (args.repo or "").strip()
        if remote:
            server_client.routing_pattern(remote)
        routing, moved = server_client.editable_routing()
    except server_client.ConfigError as error:
        raise SystemExit(str(error)) from None
    who = check_server(url, token)
    if token and who.get("auth") == "off":
        # Approve takes a token to mean the server pins person; with auth off it doesn't.
        print("the server has auth off, so the token is not saved")
    if args.mode:
        print("--mode is ignored: routes decide where each repo goes (agent-memory route list)")
    if remote:
        name = server_client.server_name_for(url, routing)
        routing.servers[name] = url
        server_client.set_route(routing, remote, name)
        save_routing(routing, moved, url, token, who)
        print(f"{remote} now goes to {url}, the server {name}")
    else:
        name = server_client.DEFAULT_SERVER
        before = routing.servers.get(name)
        routing.servers[name] = url
        star = next((route for route in routing.routes if route.repo == "*"), None)
        if star is None:
            server_client.set_route(routing, "*", name)
        save_routing(routing, moved, url, token, who)
        print(f"the server {name} is {url}" + (f" (was {before})" if before and before != url else ""))
        say_followers(routing, name, before, url)
        if star is not None and star.home != name:
            print(f"the * route sends repos to {star.home}; to send them here, run: agent-memory route set '*' {name}")
    print(f"connected to {url} as {delivery.describe_caller(who)}")
    if who.get("auth") == "on" and "write" not in (who.get("scopes") or []):
        print("this token can't write: Approve needs a token with the write scope")
    return 0


def server_add(args, token=None):
    """token: one --sign-in just got, in place of --token-stdin."""
    signed_in = token is not None
    name = (args.name or "").strip()
    if not server_client.SERVER_NAME.fullmatch(name):
        raise SystemExit(f"{name!r} can't name a server: use lower-case letters, digits and -, at most 32 characters")
    try:
        url = server_client.clean_url(args.url)
        token = token or read_token_stdin(args)
        if token is None:
            # A token already saved for that URL, the old server file's included.
            token = server_client.token_for(url)
    except server_client.ConfigError as error:
        raise SystemExit(str(error)) from None
    routing, moved = editable()
    who = check_server(url, token)
    given = args.token_stdin or signed_in
    if given and who.get("auth") == "off":
        print("the server has auth off, so the token is not saved")
    before = routing.servers.get(name)
    routing.servers[name] = url
    if who.get("auth") != "off" and not given and token and url not in server_client.read_tokens():
        # The old server file's token: servers.toml finds a token in tokens alone.
        routing.tokens[url] = token
    save_routing(routing, moved, url, token if given else None, who)
    if before is None:
        print(f"added the server {name}: {url}")
    elif before != url:
        print(f"the server {name} is now {url} (was {before})")
        say_followers(routing, name, before, url)
    print(f"connected to {url} as {delivery.describe_caller(who)}")
    if who.get("auth") == "on" and "write" not in (who.get("scopes") or []):
        print(f"this token can't write: {name} can be read, and can't be a route's home")
    if not server_client.routes_using(routing, name):
        print(f"no route uses {name} yet: agent-memory route set '<repo pattern>' {name}, or add it to a route with --read")
    return 0


def describe_server(name, url, routing, instances):
    """What server list shows for one server: it asks /v1/whoami and /v1/health, two seconds each."""
    token = server_client.token_for(url)
    found = {"name": name, "url": url, "answers": False, "auth": None, "who": None, "version": None, "error": ""}
    try:
        client = server_client.Client(url, token, timeout=2.0)
        who = client.whoami()
        found.update(answers=True, auth=who.get("auth"), who=delivery.describe_caller(who), ends=who.get("expires_at"))
        found["version"] = (client.health() or {}).get("version")
    except (server_client.ServerError, server_client.ServerUnreachable) as error:
        found["error"] = server_client.explain(error)
    found["routes"] = [{"repo": r, "as": role} for r, role in server_client.routes_using(routing, name)]
    found["folder"] = instances.get(url)
    return found


def setup_folders():
    """url -> folder for each server agent-memory setup runs on this machine."""
    import server_setup

    folders = {}
    for instance in server_setup.instances():
        folders[instance.url] = str(instance.folder)
        folders[f"http://localhost:{instance.port}"] = str(instance.folder)
    return folders


def server_list(args):
    routing = routing_or_exit()
    rows = [describe_server(name, routing.servers[name], routing, setup_folders()) for name in sorted(routing.servers)]
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for row in rows:
        print(f"{row['name']}  {row['url']}")
        if row["answers"]:
            parts = [f"as {row['who']}" if row["auth"] == "on" else row["who"]]
            if row["auth"] == "on":
                parts.append(f"token {signin_client.describe_end(row.get('ends'))}")
            if row["version"]:
                parts.append(f"version {row['version']}")
        else:
            parts = [f"not answering: {row['error']}"]
        if row["folder"]:
            parts.append(f"run by agent-memory setup from {row['folder']}")
        print("  " + "; ".join(parts))
        routes = ", ".join(f"{route['repo']} ({route['as']})" for route in row["routes"]) or "none"
        print(f"  routes: {routes}")
    delivery.warn_ending(routing)
    return 0


def server_remove(args):
    routing, moved = editable()
    name = args.name
    url = routing.servers.get(name)
    if url is None:
        raise SystemExit(f"there is no server named {name!r}: agent-memory server list shows them")
    used = server_client.routes_using(routing, name)
    if used:
        listed = ", ".join(f"{r} ({role})" for r, role in used)
        raise SystemExit(f"routes use {name}: {listed}. Change them with agent-memory route set, or remove them, first.")
    root = runtime.store_root()
    waiting = outbox.pending_for(root, url) + sum(1 for _, item in outbox.failed(root) if item and item.get("server_url") == url)
    if waiting:
        raise SystemExit(
            f"{waiting} outbox item{'s' if waiting != 1 else ''} wait for {url}: send them with agent-memory sync, "
            "or settle a failed one with agent-memory sync --resolve, first."
        )
    del routing.servers[name]
    save_routing(routing, moved)
    print(f"removed the server {name} ({url})")
    if url in server_client.read_tokens():
        print(f"its token stays in {server_client.config_dir() / 'tokens'}")
    return 0


def route_set(args):
    routing, moved = editable()
    read = [name.strip() for name in (args.read or "").split(",") if name.strip()]
    try:
        route = server_client.set_route(routing, args.pattern, args.home, read)
    except server_client.ConfigError as error:
        raise SystemExit(str(error)) from None
    save_routing(routing, moved)
    print(f"route {route.repo}: home {route.home} ({routing.servers[route.home]}), reads {', '.join(route.reads())}")
    return 0


def route_remove(args):
    routing, moved = editable()
    pattern = (args.pattern or "").strip().lower()
    kept = [route for route in routing.routes if route.repo.lower() != pattern]
    if len(kept) == len(routing.routes):
        raise SystemExit(f"there is no route {args.pattern!r}: agent-memory route list shows them")
    routing.routes = kept
    save_routing(routing, moved)
    print(f"removed the route {args.pattern}")
    if not any(route.repo == "*" for route in kept):
        print("there is no * route: a repo that no route matches can't be approved")
    return 0


def route_list(args):
    routing = routing_or_exit()
    if args.json:
        print(json.dumps([{"repo": route.repo, "home": route.home, "reads": route.reads()} for route in routing.routes], indent=2))
        return 0
    if not routing.routes:
        print("no routes: agent-memory route set '<repo pattern>' <server>")
    for route in routing.routes:
        print(f"{route.repo}  home {route.home}  reads {', '.join(route.reads())}")
    if routing.routes and not any(route.repo == "*" for route in routing.routes):
        print("there is no * route: a repo that no route matches can't be approved")
    if routing.source == "old files":
        print(f"(read from the old server and servers files; the first route or server change writes {server_client.routes_path()})")
    return 0


def route_show(args):
    target = args.target or os.getcwd()
    if os.path.isdir(target):
        remote = repo.git_remote_repo_id(repo.git_root(target))
        if not remote:
            raise SystemExit(f"{target} has no origin remote and no repo = in .agent-memory.toml, so it has no remote id")
    else:
        remote = target
    routing = routing_or_exit()
    try:
        route = server_client.route_for(remote, routing)
    except server_client.ConfigError as error:
        raise SystemExit(str(error)) from None
    print(f"{remote} matches {route.repo}")
    print(f"  home: {route.home} ({routing.servers[route.home]})")
    print(f"  reads: {', '.join(route.reads())}")
    return 0


def connect_found_editors(tools):
    """connect --editor for these tools, as setup's offer runs it: prints the exact plan and asks once."""
    args = argparse.Namespace(
        editor=",".join(tools), url="", token_stdin=False, mode=None, repo="", print=False, yes=False
    )
    args._written = False
    code = connect_editors(args)
    return {"code": code or 0, "written": bool(args._written) and (code or 0) == 0}

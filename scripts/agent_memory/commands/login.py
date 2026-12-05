"""agent-memory login, logout and setup-token, and connect --sign-in (docs/sso-plan.md, C1).

Layer 4: the commands. The sign-in itself is signin_client's; what it
writes goes where connect writes: the token in tokens, servers.toml when a
server is added, a read-only child in read-tokens.json when there was one,
and sign-in.json for the lifetime chosen and when the token ends.
"""

import os
import sys

import server_client
import signin_client

from agent_memory.commands import routing


def _say_err(text):
    print(text, file=sys.stderr)


def _server(value):
    """(name, url) for a server name, a server's URL, or None for the default server."""
    found = routing.routing_or_exit()
    if value is None:
        if server_client.DEFAULT_SERVER in found.servers:
            return server_client.DEFAULT_SERVER, found.servers[server_client.DEFAULT_SERVER]
        if len(found.servers) == 1:
            return next(iter(found.servers.items()))
        raise SystemExit("name the server to sign in to: agent-memory server list shows them")
    if value in found.servers:
        return value, found.servers[value]
    try:
        url = server_client.clean_url(value)
    except server_client.ConfigError:
        url = None
    for name, known in found.servers.items():
        if known == url:
            return name, url
    raise SystemExit(f"there is no server {value!r}: agent-memory server add <name> --url <url> --sign-in adds one")


def _sign_in(url, args, scopes=("read", "write"), purpose="login", say=print):
    lifetime = getattr(args, "lifetime", None)
    if lifetime is None and purpose == "login":
        lifetime = signin_client.read_state().get(url, {}).get("lifetime")
    try:
        return signin_client.sign_in(url, lifetime, scopes=scopes, purpose=purpose, no_browser=args.no_browser, say=say)
    except signin_client.SignInError as error:
        raise SystemExit(str(error)) from None


def summary(answer):
    scopes = answer.get("scope") or ""
    return (
        f"{answer.get('person')} in {answer.get('org')}, team {answer.get('team')}, {answer.get('role')}; "
        f"{scopes.replace(' ', ' and ')}, {signin_client.describe_end(answer.get('expires_at'))}"
    )


def _source(url, token):
    """The token's source from /v1/whoami, or None when the server refuses it or doesn't answer."""
    try:
        return server_client.Client(url, token, timeout=5.0).whoami().get("source")
    except (server_client.ServerError, server_client.ServerUnreachable):
        return None


def _replace_read_token(name, url, old, new, scopes):
    """When read-tokens.json held a token for url, put one from the new token there."""
    import mcp_local

    held = mcp_local.read_token_entries().get(url)
    if not held:
        return
    if held.get("minted") and held.get("token") and old != new:
        # A child of the old token; revoked with it when that one was a sign-in token, and here in any case.
        try:
            signin_client.revoke(url, held["token"])
        except signin_client.SignInError:
            pass
    action = "mint" if {"read", "write"} <= set(scopes) else "store"
    failures = routing.save_read_token_plan([(name, url, action, new)])
    for _, _, why in failures:
        print(f"agent-memory mcp's read token for {name}: {why}; run agent-memory connect --editor <tools> again")
    if not failures:
        print(f"agent-memory mcp's read token for {name} is replaced")


def finish_login(name, url, answer, lifetime, old):
    """After a login: revoke the sign-in token it replaces, renew the read child, remember, and say who."""
    new = answer["access_token"]
    if old and old != new:
        source = _source(url, old)
        if source == "signin":
            try:
                signin_client.revoke(url, old)
            except signin_client.SignInError as error:
                print(f"the earlier sign-in token wasn't revoked: {error}")
        elif source is not None:
            print(f"the {source} token this replaces in {server_client.config_dir() / 'tokens'} still works until it is revoked")
    _replace_read_token(name, url, old, new, (answer.get("scope") or "").split())
    signin_client.remember(url, answer, lifetime)
    print(f"signed in to {name} ({url}) as {summary(answer)}")


def login_cmd(args):
    name, url = _server(args.server)
    lifetime = _lifetime(args)
    routing.editable()
    old = server_client.token_for(url)
    answer = _sign_in(url, args)

    def save():
        found, moved = routing.editable()
        routing.save_routing(found, moved, url, answer["access_token"])

    _or_revoke(url, answer, save)
    finish_login(name, url, answer, lifetime, old)
    return 0


def _lifetime(args):
    try:
        return signin_client.check_lifetime(getattr(args, "lifetime", None))
    except signin_client.SignInError as error:
        raise SystemExit(str(error)) from None


def _quiet_stdout():
    """For the sign-in, point file descriptor 1 at stderr, so a browser that prints can't add to the token on stdout.

    Returns a function that puts it back.
    """
    try:
        sys.stdout.flush()
        saved = os.dup(1)
        os.dup2(2, 1)
    except (OSError, ValueError):
        return lambda: None

    def restore():
        sys.stdout.flush()
        os.dup2(saved, 1)
        os.close(saved)

    return restore


def setup_token_cmd(args):
    """Sign in, print a token for CI on stdout, and keep nothing."""
    if args.server is None or args.server.startswith(("https://", "http://")):
        if args.server is None:
            _, url = _server(None)
        else:
            try:
                url = server_client.clean_url(args.server)
            except server_client.ConfigError as error:
                raise SystemExit(str(error)) from None
    else:
        _, url = _server(args.server)
    _lifetime(args)
    scopes = ("read", "write") if args.write else ("read",)
    restore = _quiet_stdout()
    try:
        answer = _sign_in(url, args, scopes=scopes, purpose="setup", say=_say_err)
    finally:
        restore()
    _say_err(f"a setup token for {url}, {summary(answer)}. It isn't saved anywhere: keep it as a secret, such as AGENT_MEMORY_TOKEN in CI.")
    print(answer["access_token"])
    return 0


def logout_cmd(args):
    """Revoke the server's token and its read-only child, and remove both."""
    import mcp_local

    name, url = _server(args.server)
    token = server_client.token_for(url)
    entries = mcp_local.read_token_entries()
    held = entries.get(url)
    if not token and not held:
        print(f"no token is saved for {name} ({url})")
        signin_client.forget(url)
        return 0
    revoked = []
    source = _source(url, token) if token else None
    if token and source not in ("signin", None):
        # Made by hand or in the panel: it may be in use elsewhere, so it isn't revoked here.
        print(f"the {source} token for {name} isn't revoked, and still works until an admin revokes it")
    for what, secret in (
        ("its read-only token", held.get("token") if held and held.get("minted") else None),
        ("the token", token if source in ("signin", None) else None),
    ):
        if not secret:
            continue
        try:
            signin_client.revoke(url, secret)
            revoked.append(what)
        except signin_client.SignInError as error:
            print(f"{what} for {name} wasn't revoked on the server: {error}")
    if held:
        del entries[url]
        mcp_local.save_read_tokens(entries)
    found, moved = routing.editable()
    found.tokens[url] = None
    routing.save_routing(found, moved)
    signin_client.forget(url)
    done = f"; revoked {' and '.join(revoked)}" if revoked else ""
    print(f"signed out of {name} ({url}): removed its tokens{done}")
    return 0


def _or_revoke(url, answer, save):
    """save(), or, when it fails, revoke the token just signed in for, so no unused one is left on the server."""
    try:
        return save()
    except BaseException:
        try:
            signin_client.revoke(url, answer["access_token"])
        except signin_client.SignInError:
            pass
        raise


def connect_sign_in(args):
    """connect --url <url> --sign-in: sign in, then connect with that token."""
    if getattr(args, "token_stdin", False):
        raise SystemExit("--sign-in and --token-stdin don't go together")
    if getattr(args, "editor", ""):
        raise SystemExit("--sign-in goes with --url; connect --editor uses the servers connect already wrote")
    if getattr(args, "print", False) or getattr(args, "yes", False):
        raise SystemExit("--print and --yes go with --editor")
    try:
        url = server_client.clean_url(args.url or "")
        remote = (args.repo or "").strip()
        if remote:
            server_client.routing_pattern(remote)
        server_client.editable_routing()
    except server_client.ConfigError as error:
        raise SystemExit(str(error)) from None
    lifetime = _lifetime(args)
    old = server_client.token_for(url)
    answer = _sign_in(url, args)
    code = _or_revoke(url, answer, lambda: routing.connect_cmd(args, token=answer["access_token"]))
    servers = routing.routing_or_exit().servers
    name = next((known for known, address in sorted(servers.items()) if address == url), server_client.DEFAULT_SERVER)
    finish_login(name, url, answer, lifetime, old)
    return code


def server_add_sign_in(args):
    """server add <name> --url <url> --sign-in."""
    if getattr(args, "token_stdin", False):
        raise SystemExit("--sign-in and --token-stdin don't go together")
    try:
        url = server_client.clean_url(args.url or "")
    except server_client.ConfigError as error:
        raise SystemExit(str(error)) from None
    if not server_client.SERVER_NAME.fullmatch((args.name or "").strip()):
        raise SystemExit(f"{args.name!r} can't name a server: use lower-case letters, digits and -, at most 32 characters")
    try:
        server_client.editable_routing()
    except server_client.ConfigError as error:
        raise SystemExit(str(error)) from None
    lifetime = _lifetime(args)
    old = server_client.token_for(url)
    answer = _sign_in(url, args)
    code = _or_revoke(url, answer, lambda: routing.server_add(args, token=answer["access_token"]))
    finish_login(args.name.strip(), url, answer, lifetime, old)
    return code

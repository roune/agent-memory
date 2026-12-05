"""The CLI's sign-in to an agent-memory server (docs/sso-plan.md, "Signing in from the CLI").

Standard library only. The server is the authorization server; the CLI is
its built-in public client, agent-memory-cli:

1. It reads the server's authorization server metadata (RFC 8414) and
   refuses an issuer, or an endpoint, on another origin than the server's.
2. It makes a PKCE verifier and a state, and picks one redirect URI at the
   start: a listener on 127.0.0.1 at a random port, or, with no browser or
   --no-browser, the server's own /oauth/code page, whose code the person
   pastes.
3. The browser goes through the server's confirmation page and the
   organization's provider; the code comes back to the listener, which
   checks state and iss (RFC 9207).
4. It exchanges the code, with the verifier and the resource, for an am_
   token, and revokes tokens at the revocation endpoint (RFC 7009).

The token never travels in a URL. sign-in.json, next to tokens, remembers
for each server the lifetime the person chose and what the server said of
the token (its id, person and end), so a warning can come before it ends
without asking the server.
"""

import base64
import hashlib
import html
import json
import secrets
import threading
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request

import server_client

CLIENT_ID = "agent-memory-cli"
STATE_FILE = "sign-in.json"
METADATA_PATH = "/.well-known/oauth-authorization-server"
CODE_PATH = "/oauth/code"
CALLBACK_PATH = "/callback"
# How long login waits for the browser to come back.
WAIT_SECONDS = 300
# How many days before a sign-in token ends the CLI starts saying so.
WARN_DAYS = 7
LIFETIME_HELP = "<n>h, <n>d or never"


class SignInError(Exception):
    """A sign-in that can't go on. The text says why, for a person."""


def origin(url):
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


def check_lifetime(value):
    """'12h', '90d' or 'never', lower-cased; anything else raises SignInError. None stays None."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if text == "never":
        return text
    if len(text) < 2 or text[-1] not in "hd" or not text[:-1].isdigit() or int(text[:-1]) < 1:
        raise SignInError(f"a lifetime is {LIFETIME_HELP}, not {value!r}")
    return text


def _form(url, fields, timeout):
    """POST a form (the token and revocation endpoints take no JSON). Returns (status, decoded JSON or {})."""
    request = Request(
        url,
        data=urlencode(fields).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": server_client.USER_AGENT,
        },
    )
    try:
        with server_client._OPENER.open(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except HTTPError as error:
        status, raw = error.code, error.read() or b""
        error.close()
    except (URLError, TimeoutError, OSError) as error:
        raise SignInError(f"{url} did not answer: {getattr(error, 'reason', error)}") from None
    try:
        decoded = json.loads(raw) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        decoded = {}
    return status, decoded if isinstance(decoded, dict) else {}


def metadata(url, timeout=server_client.TIMEOUT):
    """The server's authorization server metadata, checked. SignInError when it has no sign-in or looks wrong."""
    url = server_client.clean_url(url)
    try:
        found = server_client.Client(url, timeout=timeout).request("GET", METADATA_PATH)
    except server_client.ServerError as error:
        if error.status == 404:
            raise SignInError(f"{url} has no sign-in: ask its owner for a token, and connect with --token-stdin") from None
        raise SignInError(server_client.explain(error)) from None
    except server_client.ServerUnreachable as error:
        raise SignInError(str(error)) from None
    if not isinstance(found, dict) or not isinstance(found.get("issuer"), str):
        raise SignInError(f"{url}{METADATA_PATH} isn't authorization server metadata")
    if origin(found["issuer"]) != origin(url):
        raise SignInError(f"{url} names its issuer {found['issuer']}, on another origin; agent-memory signs in only to the server itself")
    for name in ("authorization_endpoint", "token_endpoint", "revocation_endpoint"):
        endpoint = found.get(name)
        if not isinstance(endpoint, str) or origin(endpoint) != origin(url):
            raise SignInError(f"{url}'s {name} isn't on the server itself")
    if "S256" not in (found.get("code_challenge_methods_supported") or []):
        raise SignInError(f"{url} doesn't offer PKCE with S256")
    return found


def pkce():
    """(verifier, S256 challenge)."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class Listener:
    """The loopback redirect: 127.0.0.1 at a random port, taking one /callback."""

    def __init__(self):
        self.answer = None
        self.done = threading.Event()
        listener = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parts = urlsplit(self.path)
                if parts.path != CALLBACK_PATH or listener.done.is_set():
                    self.send_error(404)
                    return
                listener.answer = {name: values[0] for name, values in parse_qs(parts.query).items()}
                failed = "error" in listener.answer
                text = (
                    "The sign-in didn't finish: " + listener.answer.get("error_description", listener.answer["error"])
                    if failed
                    else "You're signed in. You can close this tab and go back to the terminal."
                )
                raw = (
                    "<!doctype html><meta charset=utf-8><title>agent-memory login</title>"
                    f"<p>{html.escape(text)}</p>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
                listener.done.set()

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.redirect_uri = f"http://127.0.0.1:{self.httpd.server_port}{CALLBACK_PATH}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def wait(self, seconds):
        if not self.done.wait(seconds):
            raise SignInError(f"the browser didn't come back within {seconds // 60} minutes; run the command again")
        return self.answer

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def has_browser():
    try:
        webbrowser.get()
    except webbrowser.Error:
        return False
    return True


def sign_in(
    url,
    lifetime=None,
    scopes=("read", "write"),
    purpose="login",
    no_browser=False,
    open_browser=None,
    ask=None,
    say=None,
    wait=WAIT_SECONDS,
    timeout=server_client.TIMEOUT,
):
    """Sign in to the server at url and return the token endpoint's answer, with url.

    open_browser(url) -> bool opens the browser (webbrowser.open by default);
    ask(prompt) reads the pasted code (input by default); say prints (print).
    Nothing is written here.
    """
    ask = ask or input
    say = say or print
    url = server_client.clean_url(url)
    found = metadata(url, timeout)
    lifetime = check_lifetime(lifetime)
    verifier, challenge = pkce()
    state = secrets.token_urlsafe(24)
    paste = no_browser or (open_browser is None and not has_browser())
    listener = None if paste else Listener()
    redirect_uri = url + CODE_PATH if paste else listener.redirect_uri
    params = {
        "client_id": CLIENT_ID,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "resource": url,
        "scope": " ".join(scopes),
        "lifetime": lifetime,
        "purpose": purpose if purpose != "login" else None,
    }
    address = found["authorization_endpoint"] + "?" + urlencode({k: v for k, v in params.items() if v is not None})
    try:
        if paste:
            say("Open this address in a browser, sign in, and paste the code it shows here:")
            say(address)
            pasted = (ask("code: ") or "").strip()
            code, _, pasted_state = pasted.partition("#")
            if not code or pasted_state != state:
                raise SignInError("that isn't the code for this sign-in; run the command again and paste the code it ends with")
        else:
            say(f"Opening the browser to sign in to {url}. If it doesn't open, go to:")
            say(address)
            if not (open_browser or webbrowser.open)(address):
                say("The browser didn't open; open the address above yourself.")
            answer = listener.wait(wait)
            if answer.get("state") != state:
                raise SignInError("the sign-in came back with another state, so it was refused; run the command again")
            if answer.get("iss") != found["issuer"]:
                raise SignInError("the sign-in came back from another issuer, so it was refused; run the command again")
            if "error" in answer:
                raise SignInError(f"the sign-in didn't finish: {answer.get('error_description') or answer['error']}")
            code = answer.get("code")
            if not code:
                raise SignInError("the sign-in came back without a code")
    finally:
        if listener is not None:
            listener.close()
    status, token = _form(
        found["token_endpoint"],
        {
            "grant_type": "authorization_code",
            "client_id": CLIENT_ID,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
            "resource": url,
        },
        timeout,
    )
    if status != 200 or not isinstance(token.get("access_token"), str):
        raise SignInError(f"the server didn't give a token: {token.get('error_description') or token.get('error') or status}")
    if server_client.check_token(token["access_token"]) is None:
        raise SignInError("the server answered with something that isn't an agent-memory token")
    return {**token, "url": url}


def revoke(url, token, timeout=server_client.TIMEOUT):
    """Revoke token at url's revocation endpoint. Returns whether the server took it (RFC 7009 answers 200 for an unknown one)."""
    found = metadata(url, timeout)
    status, _ = _form(found["revocation_endpoint"], {"token": token, "client_id": CLIENT_ID}, timeout)
    return status == 200


# --- sign-in.json: what the CLI remembers of each server's sign-in. ---------------------


def _state_path():
    return server_client.config_dir() / STATE_FILE


def read_state():
    """{url: {"lifetime", "token_id", "person", "expires_at"}}. {} when missing or unreadable."""
    try:
        found = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return {url: entry for url, entry in found.items() if isinstance(entry, dict)} if isinstance(found, dict) else {}


def write_state(entries):
    path = _state_path()
    if not entries:
        path.unlink(missing_ok=True)
        return
    server_client._write_private(path, json.dumps(entries, indent=2, sort_keys=True) + "\n")


def remember(url, answer, lifetime):
    """Keep what login learned about url's token, and the lifetime asked for (None keeps the one remembered)."""
    entries = read_state()
    entry = entries.get(url, {})
    if lifetime is not None:
        entry["lifetime"] = lifetime
    entry.update(
        token_id=answer.get("token_id"), person=answer.get("person"), expires_at=answer.get("expires_at"), source="signin"
    )
    entries[url] = entry
    write_state(entries)


def forget(url):
    """Drop url's token facts, keeping the lifetime chosen for it."""
    entries = read_state()
    entry = entries.get(url)
    if entry is None:
        return
    kept = {"lifetime": entry["lifetime"]} if entry.get("lifetime") else None
    if kept:
        entries[url] = kept
    else:
        del entries[url]
    write_state(entries)


def parse_end(value):
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def describe_end(value):
    end = parse_end(value)
    return f"until {end.date().isoformat()}" if end else "with no end date"


def ending(names, now=None):
    """Lines for each server whose sign-in token ends within WARN_DAYS, or has ended. names: {url: server name}."""
    now = now or datetime.now(timezone.utc)
    lines = []
    for url, entry in sorted(read_state().items()):
        end = parse_end(entry.get("expires_at"))
        if end is None or url not in names:
            continue
        name = names[url]
        command = "agent-memory login" + ("" if name == server_client.DEFAULT_SERVER else f" {name}")
        if end <= now:
            lines.append(f"your sign-in to {name} ({url}) ended on {end.date().isoformat()}: run {command}")
        elif end - now <= timedelta(days=WARN_DAYS):
            lines.append(f"your sign-in to {name} ({url}) ends on {end.date().isoformat()}: run {command} to renew it")
    return lines

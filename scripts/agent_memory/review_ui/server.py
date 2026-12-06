"""Localhost HTTP server, signal handling, and process lifecycle for `agent-memory review`.

Layer 4 of the agent_memory package: depends on Layers 0-3 and review_ui.view / review_ui.render.
"""

import html
import os
import re
import signal
import sys
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

import agent_memory_assets
import server_client

from agent_memory import approval, delivery, inbox, runtime
from agent_memory.review_ui import render, view


class ReviewHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _send(self, status, body, content_type="text/html; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_asset(self, name, query=""):
        """One of the packaged review files, by exact name. The name never becomes a path."""
        if name not in agent_memory_assets.REVIEW_ASSETS:
            self._send(404, "not found", "text/plain; charset=utf-8")
            return
        data = agent_memory_assets.asset_bytes(name)
        self.send_response(200)
        self.send_header("Content-Type", agent_memory_assets.REVIEW_ASSETS[name])
        self.send_header("Content-Length", str(len(data)))
        # The page links each file with ?v=<content hash>, so a cached copy is never stale. Another ?v=, from
        # a page an older or newer CLI served, would keep this file under that version's URL: no-store then.
        current = parse_qs(query).get("v", [""])[0] == agent_memory_assets.asset_version(name)
        self.send_header("Cache-Control", "max-age=31536000, immutable" if current else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _form_lists(self):
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length).decode("utf-8")
        return parse_qs(raw)

    def _form(self):
        return {key: values[0] for key, values in self._form_lists().items()}

    def _own_origin(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def _host_ok(self):
        """Exactly 127.0.0.1:<port>. A DNS-rebinding name such as 127.0.0.1.example.test is refused."""
        return self.headers.get("Host", "") == self._own_origin()[len("http://") :]

    def _same_origin(self):
        """A POST must come from this page: Origin, or else Referer, names 127.0.0.1:<port>."""
        origin = self.headers.get("Origin")
        if origin is not None:
            return origin == self._own_origin()
        referer = self.headers.get("Referer") or ""
        return referer == self._own_origin() or referer.startswith(self._own_origin() + "/")

    def do_GET(self):
        if not self._host_ok():
            self._send(403, "localhost only")
            return
        url = urlparse(self.path)
        if url.path.startswith("/assets/"):
            self._send_asset(url.path[len("/assets/") :], url.query)
            return
        if url.path != "/":
            # /favicon.ico and the like: without this, each built the whole page, whoami included.
            self._send(404, "not found", "text/plain; charset=utf-8")
            return
        query = parse_qs(url.query)
        include_all = query.get("all", ["0"])[0] == "1"
        done = query.get("done", [""])[0]
        sent_to = query.get("to", [""])[0]
        count = query.get("n", [""])[0]
        counts = {}
        items = inbox.offered(include_all, counts)
        self._send(200, render.render_page(items, include_all, view.page_status(), done, sent_to, counts, count=count))

    def _handle_bulk_reject(self, form_lists, include_all, back):
        raw_entries = form_lists.get("bundle") or []
        all_bundles = inbox.bundles()
        by_key = {(item.get("tool") or "", item.get("session_id") or ""): item for item in all_bundles}
        by_sid = {}
        for item in all_bundles:
            sid = item.get("session_id") or ""
            by_sid.setdefault(sid, []).append(item)
        matched = []
        seen = set()
        for entry in raw_entries:
            tool, sep, session_id = str(entry).partition(":")
            if not sep or not session_id:
                continue
            found = by_key.get((tool, session_id)) if tool else None
            if found is None and not tool:
                candidates = by_sid.get(session_id) or []
                if len(candidates) == 1:
                    found = candidates[0]
            if found is None:
                continue
            key = (found.get("tool") or "", found.get("session_id") or "")
            if key in seen:
                continue
            seen.add(key)
            matched.append(found)
        if not matched:
            self.send_response(303)
            self.send_header("Location", "/?all=1" if include_all else "/")
            self.end_headers()
            return
        report = delivery.reject_bundles(matched)
        if report["failed"]:
            items_html = "".join(
                f"<li><code>{html.escape(str(b.get('tool') or ''))}:{html.escape(str(b.get('session_id') or ''))}</code>: "
                f"{html.escape(str(reason))}</li>"
                for b, reason in report["failed"]
            )
            if report["rejected"]:
                queued_note = (
                    f" ({report['queued']} git rejection(s) queued for agent-memory sync)"
                    if report["queued"]
                    else ""
                )
                prefix = f"<p>Rejected {report['rejected']} bundle(s){queued_note}, but the rest didn't go through:</p>"
            else:
                prefix = ""
            body = f"{prefix}<ul>{items_html}</ul><p>Failed bundles were kept.</p>"
            self._send(400, render.error_page("Reject didn't go through", body, back))
            return
        done = "bulk-rejected-queued" if report["queued"] else "bulk-rejected"
        self.send_response(303)
        location = (
            f"/?all=1&done={done}&n={report['rejected']}"
            if include_all
            else f"/?done={done}&n={report['rejected']}"
        )
        self.send_header("Location", location)
        self.end_headers()

    def do_POST(self):
        if not self._host_ok():
            self._send(403, "localhost only")
            return
        if not self._same_origin():
            self._send(403, "only the review page itself can approve or reject")
            return
        form_lists = self._form_lists()
        form = {key: values[0] for key, values in form_lists.items()}
        url = urlparse(self.path)
        query = parse_qs(url.query)
        # The tab the form came from, kept through the redirect and every Back link.
        include_all = query.get("all", [""])[0] == "1"
        back = f"<p><a href='{'/?all=1' if include_all else '/'}'>Back</a></p>"
        if url.path == "/reject-bulk":
            self._handle_bulk_reject(form_lists, include_all, back)
            return
        session_id = form.get("session_id", "")
        failed = {"/approve": "Approve didn't go through", "/reject": "Reject didn't go through"}.get(url.path, "Not done")
        # The bundle to open at afterwards. http.server doesn't check header values, so only an id goes in Location.
        next_anchor = query.get("next", [""])[0]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", next_anchor):
            next_anchor = ""
        try:
            bundle = inbox.find_bundle(session_id, form.get("tool") or None)
            path = url.path
            if path == "/approve":
                result = approval.approve(
                    bundle,
                    form.get("kind", ""),
                    form.get("domain", ""),
                    form.get("text", ""),
                    form.get("commit", ""),
                    org=form.get("org", ""),
                    team=form.get("team", ""),
                    person=form.get("person", ""),
                    occurred_at=form.get("occurred_at", ""),
                    remote_repo=form.get("remote_repo", ""),
                    record=form.get("record", ""),
                    subject=form.get("subject", ""),
                    alarm=form.get("alarm", ""),
                    look_at=form.get("look_at", ""),
                    supersedes=form.get("supersedes", ""),
                    superseded_by=form.get("superseded_by", ""),
                    updates=form.get("updates", ""),
                    server=form.get("server", ""),
                )
                done = result["status"]
                if result.get("server"):
                    done += "&to=" + quote(result["server"], safe="")
            elif path == "/reject":
                done = "rejected-queued" if delivery.reject_bundle(bundle) == "queued" else "rejected"
            else:
                self._send(404, "not found")
                return
        except approval.AlreadySettled as error:
            self._send(409, render.error_page(failed, f"<p>{html.escape(str(error))}</p>", back))
            return
        except delivery.Refused as error:
            stored = ""
            if error.stored is not None:
                stored = (
                    "<p>The server keeps this text under that id:</p>"
                    f"<pre>{html.escape(error.stored)}</pre>"
                    "<p>To replace it, approve a new note with Supersedes set to that id.</p>"
                )
            self._send(
                error.error.status if 400 <= error.error.status < 500 else 400,
                render.error_page(failed, f"<p>{html.escape(str(error))}</p>{stored}<p>The bundle is kept.</p>", back),
            )
            return
        except (SystemExit, ValueError, OSError, server_client.ConfigError) as error:
            self._send(400, render.error_page(failed, f"<p>{html.escape(str(error))}</p>", back))
            return
        self.send_response(303)
        location = f"/?all=1&done={done}" if include_all else f"/?done={done}"
        self.send_header("Location", location + (f"#{next_anchor}" if next_anchor else ""))
        self.end_headers()


def review_state_path():
    return runtime.store_root() / "review.json"


def review_alive(state):
    pid = state.get("pid")
    port = state.get("port")
    if not isinstance(pid, int) or not isinstance(port, int):
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def warn_server_version():
    """Tell a person on stderr when the server runs another version than this CLI. Says nothing when it can't ask.

    Only review calls this, never a hook: capture, git-hook and sync --quiet must stay fast and silent.
    """
    try:
        routing = server_client.read_routing()
    except (server_client.ConfigError, OSError):
        return
    if routing is None:
        return
    # Each server a route uses, once, all at once: the whole check costs one page timeout at most.
    # One that doesn't answer says nothing.
    urls = list(dict.fromkeys(routing.servers[name] for route in routing.routes for name in route.reads()))

    def line_for(url):
        try:
            health = server_client.Client(url, server_client.token_for(url), delivery.PAGE_TIMEOUT).health()
            return server_client.version_line(health, runtime.cli_version(), url)
        except (server_client.ConfigError, server_client.ServerError, server_client.ServerUnreachable, OSError):
            return ""

    with ThreadPoolExecutor(max_workers=max(1, len(urls))) as pool:
        lines = list(pool.map(line_for, urls))
    for line in lines:
        if line:
            print(line, file=sys.stderr)


def _stop_review(signum, frame):
    # A second signal (a closed terminal can send two) must not cut the cleanup short.
    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is not None and signal.getsignal(number) is _stop_review:
            signal.signal(number, signal.SIG_IGN)
    raise SystemExit(128 + signum)


def stop_on_signals():
    """`kill <pid>` and a closed terminal stop the page through its finally, as Ctrl-C does.

    A SIGHUP that is ignored (nohup) stays ignored.
    """
    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        if name == "SIGHUP" and signal.getsignal(number) == signal.SIG_IGN:
            continue
        signal.signal(number, _stop_review)


def drop_review_state(state_path):
    """Remove review.json if it still names this process, not a page started since.

    A file that is no longer JSON (a kill while it was written) goes too, or the
    next review would refuse to start on it.
    """
    try:
        state = runtime.read_json(state_path)
    except OSError:
        return
    except SystemExit:
        state = None
    if state is None or (isinstance(state, dict) and state.get("pid") == os.getpid()):
        state_path.unlink(missing_ok=True)


def review(args):
    delivery.warn_legacy()
    delivery.sync_first(quiet=False)
    warn_server_version()
    delivery.warn_ending()
    state_path = review_state_path()
    if state_path.is_file():
        state = runtime.read_json(state_path)
        if review_alive(state):
            url = f"http://127.0.0.1:{state['port']}"
            print(url)
            webbrowser.open(url)
            return 0
    port = args.port or runtime.PORT_START
    server = None
    for candidate in range(port, port + 10):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", candidate), ReviewHandler)
            port = candidate
            break
        except OSError:
            continue
    if server is None:
        raise SystemExit(f"no free port from {port}")
    stop_on_signals()
    try:
        runtime.write_json(state_path, {"pid": os.getpid(), "port": port})
        url = f"http://127.0.0.1:{port}"
        print(url)
        webbrowser.open(url)
        server.serve_forever()
    finally:
        # serve_forever only ends by an exception, so the process exits next.
        # The handlers stay, and a later signal is ignored while this runs.
        server.server_close()
        drop_review_state(state_path)
    return 0

"""Server delivery, outbox synchronization, commit settlement queries, and bundle rejection.

Layer 2 of the agent_memory package: depends on Layer 0-1 (memory_rules,
outbox, server_client, runtime, repo).
"""

import shutil
import subprocess
import sys
from pathlib import Path

import memory_rules
import outbox
import server_client

from agent_memory import repo, runtime

NO_SERVER = (
    "no agent-memory server is configured: run agent-memory setup or ./scripts/setup, "
    "or agent-memory connect --url http://127.0.0.1:8765, or agent-memory server add <name> --url <url> "
    "and agent-memory route set '*' <name>"
)
# The commits/status check a git hook makes. The hook does no other network work.
HOOK_STATUS_TIMEOUT = 1.0
# whoami on each page load. Short, so an offline page still opens at once.
PAGE_TIMEOUT = 2.0
STATUS_BATCH = 500


class Refused(ValueError):
    """The server refused an Approve or Reject. The bundle is kept, and nothing is queued."""

    def __init__(self, error):
        super().__init__(server_client.explain(error))
        self.error = error
        self.stored = None
        if error.status == 409:
            self.stored = (error.body.get("stored") or {}).get("text")


_warned_legacy = False


def reset_legacy_warnings():
    """Reset the once-per-process legacy config warning flag (primarily for tests)."""
    global _warned_legacy
    _warned_legacy = False


def warn_legacy():
    """Say once that the legacy database files are no longer read."""
    global _warned_legacy
    if _warned_legacy:
        return
    _warned_legacy = True
    folder = server_client.config_dir()
    found = [name for name in ("database", "databases") if (folder / name).is_file()]
    if found:
        names = " and ".join(str(folder / name) for name in found)
        print(
            f"note: {names} {'is' if len(found) == 1 else 'are'} no longer read. The CLI uses "
            f"{folder / 'server'}; only agent-memory migrate and connect still read the old files.",
            file=sys.stderr,
        )
    if server_client.routes_path().is_file():
        old = [name for name in ("server", "servers") if (folder / name).is_file()]
        if old:
            names = " and ".join(str(folder / name) for name in old)
            print(
                f"note: {names} {'is' if len(old) == 1 else 'are'} no longer read: the CLI uses "
                f"{server_client.routes_path()} (agent-memory server list, agent-memory route list).",
                file=sys.stderr,
            )


def server_config():
    """The server file, or ConfigError when there is none."""
    config = server_client.read_config()
    if config is None:
        raise server_client.ConfigError(NO_SERVER)
    return config


def server_for(remote_id):
    """(url, token) of the server that keeps remote_id's memories: the home server of its route.

    Routes come from servers.toml, or from the old server and servers files when
    it is missing. A repo no route matches, with no * route, is a ConfigError."""
    found = server_client.target(remote_id or None)
    if found is None:
        raise server_client.ConfigError(NO_SERVER)
    return found


def client_for(url, timeout=server_client.TIMEOUT):
    """A client for url, with the token the config files hold for it."""
    try:
        token = server_client.token_for(url)
    except server_client.ConfigError:
        token = None
    return server_client.Client(url, token, timeout)


def deliver(url, op, body, queue_only=False, unless_settled=None):
    """Send one request now, or queue it. Returns ("sent", answer) or ("queued", reason).

    Whatever is already queued for url goes first, so the order is kept. With
    queue_only (the hooks) nothing is sent here: a detached sync sends it.
    Raises Refused for a 4xx, a revoked token included, and then nothing is queued.
    """
    root = runtime.store_root()
    if queue_only:
        outbox.add(root, url, op, body, unless_settled=unless_settled)
        return "queued", None
    with outbox.lock(root):
        report = outbox.drain(root, client_for)
        stopped = report.stopped.get(url)
        if isinstance(stopped, server_client.ServerError) and stopped.status < 500:
            raise Refused(stopped)
        if stopped is None and not outbox.pending_for(root, url):
            try:
                return "sent", outbox.send(client_for(url), {"op": op, "body": body})
            except server_client.ServerError as error:
                if error.status < 500:
                    raise Refused(error) from None
                stopped = error
            except server_client.ServerUnreachable as error:
                stopped = error
        outbox.add(root, url, op, body, unless_settled=unless_settled)
        return "queued", server_client.explain(stopped) if stopped else None


def spawn_sync():
    """Start `agent-memory sync --quiet` detached, so a hook returns at once."""
    if not outbox.queued(runtime.store_root()):
        return
    try:
        subprocess.Popen(
            [sys.executable, str(runtime.package_dir()), "sync", "--quiet"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as error:
        runtime.log(f"could not start agent-memory sync: {error}")


def sync_first(quiet=True):
    """Send what the outbox holds before a command reads the server. Never raises."""
    root = runtime.store_root()
    if not outbox.queued(root):
        return None
    try:
        report = outbox.sync(root, client_for)
    except OSError as error:
        runtime.log(f"sync failed: {error}")
        return None
    if not quiet:
        for line in report.lines(root):
            print(f"sync: {line}", file=sys.stderr)
    return report


def waiting_settled(remote_id, shas):
    """The shas an item in the outbox already settles. No network."""
    waiting = outbox.waiting_commits(runtime.store_root(), remote_id)
    return {sha for sha in shas if any(outbox.same_commit(sha, other) for other in waiting)}


def server_settled(remote_id, shas, timeout=server_client.TIMEOUT):
    """The shas the server reports kept or rejected, in one call per batch.

    If the server can't be reached they count as not settled, so they are
    offered anyway: a duplicate costs one Reject, while a missed memory is lost.
    """
    shas = [sha for sha in dict.fromkeys(shas) if memory_rules.is_sha(sha)]
    if not shas or not remote_id:
        return set()
    try:
        url, token = server_for(remote_id)
        client = server_client.Client(url, token, timeout)
        settled = set()
        for start in range(0, len(shas), STATUS_BATCH):
            batch = shas[start : start + STATUS_BATCH]
            answer = client.commits_status(remote_id, batch)
            for sha in batch:
                info = answer.get(sha)
                if isinstance(info, dict) and (info.get("kept") or info.get("rejected")):
                    settled.add(sha)
        return settled
    except (server_client.ConfigError, server_client.ServerError, server_client.ServerUnreachable) as error:
        runtime.log(f"commits/status: {server_client.explain(error)}; the commits are offered anyway")
        return set()


def settled_commits(remote_id, shas, timeout=server_client.TIMEOUT):
    """The shas review already decided: waiting in the outbox, or kept or rejected on the server."""
    waiting = waiting_settled(remote_id, shas)
    return waiting | server_settled(remote_id, [sha for sha in shas if sha not in waiting], timeout)


def reject_bundle(bundle):
    """Send a git bundle's commits as rejected (or queue them), then delete the bundle.

    Returns "sent", "queued", or None when there was nothing to send. A refusal
    raises Refused and keeps the bundle.
    """
    land = bundle.get("land") or {}
    shas = [str(c.get("sha") or "") for c in land.get("commits") or [] if isinstance(c, dict)]
    shas = [sha for sha in shas if memory_rules.is_sha(sha)]
    status = None
    if bundle.get("tool") == "git" and shas:
        remote_id = (land.get("remote_repo") or "").strip() or repo.git_remote_repo_id(str(bundle.get("repo") or ""))
        if not remote_id:
            raise ValueError("remote repo id is required (origin URL or .agent-memory.toml repo=)")
        url, _ = server_for(remote_id)
        status, _ = deliver(url, "rejection", {"repo": remote_id, "shas": shas})
    shutil.rmtree(runtime.session_dir(bundle["tool"], bundle["session_id"]))
    return status


def _delete_bundle_dir(bundle):
    """Delete one bundle directory, treating already-missing as a no-op and raising other OSErrors."""
    folder = runtime.session_dir(bundle["tool"], bundle["session_id"])
    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        pass


def reject_bundles(bundles):
    """Reject many bundles at once, batching git commit rejections per (server, repo).

    Each POST /v1/rejections batch is capped at STATUS_BATCH (500) SHAs so large
    backlogs never exceed the server's MAX_SHAS (1000) limit. A git bundle is only
    deleted after every chunk carrying its SHAs is sent or queued; bundles whose
    chunk fails (or whose directory cannot be removed) stay intact in `failed`.
    Returns {"rejected": int, "queued": int, "failed": [(bundle, reason), ...]}.
    """
    rejected = 0
    queued = 0
    failed = []
    git_groups = {}  # (url, remote_id) -> [(bundle, [shas])]
    local_only = []

    for bundle in bundles:
        land = bundle.get("land") or {}
        shas = [str(c.get("sha") or "") for c in land.get("commits") or [] if isinstance(c, dict)]
        shas = list(dict.fromkeys(sha for sha in shas if memory_rules.is_sha(sha)))
        if bundle.get("tool") == "git" and shas:
            try:
                remote_id = (land.get("remote_repo") or "").strip()
                if not remote_id:
                    repo_path = str(bundle.get("repo") or "").strip()
                    remote_id = repo.git_remote_repo_id(repo_path) if repo_path and Path(repo_path).is_dir() else ""
                if not remote_id:
                    raise ValueError("remote repo id is required (origin URL or .agent-memory.toml repo=)")
                url, _ = server_for(remote_id)
            except (server_client.ConfigError, ValueError, OSError) as error:
                failed.append((bundle, str(error)))
                continue
            git_groups.setdefault((url, remote_id), []).append((bundle, shas))
        else:
            local_only.append(bundle)

    for (url, remote_id), entries in git_groups.items():
        all_shas = list(dict.fromkeys(sha for _bundle, b_shas in entries for sha in b_shas))
        settled_shas = set()
        queued_shas = set()
        chunk_error = ""
        for start in range(0, len(all_shas), STATUS_BATCH):
            batch = all_shas[start : start + STATUS_BATCH]
            try:
                status, _ = deliver(url, "rejection", {"repo": remote_id, "shas": batch})
            except (Refused, server_client.ConfigError, ValueError, OSError) as error:
                chunk_error = str(error)
                break
            settled_shas.update(batch)
            if status == "queued":
                queued_shas.update(batch)

        for bundle, b_shas in entries:
            if not all(sha in settled_shas for sha in b_shas):
                failed.append((bundle, chunk_error or "rejection batch did not complete"))
                continue
            try:
                _delete_bundle_dir(bundle)
            except OSError as error:
                failed.append((bundle, str(error)))
                continue
            rejected += 1
            if any(sha in queued_shas for sha in b_shas):
                queued += 1

    for bundle in local_only:
        try:
            _delete_bundle_dir(bundle)
        except OSError as error:
            failed.append((bundle, str(error)))
            continue
        rejected += 1

    return {"rejected": rejected, "queued": queued, "failed": failed}


def describe_caller(who):
    if who.get("auth") == "off":
        return "auth is off, so identity comes from ~/.config/agent-memory/identity"
    scopes = ", ".join(who.get("scopes") or []) or "none"
    label = f" (token {who.get('label')})" if who.get("label") else ""
    return f"{who.get('person')} in {who.get('org')}/{who.get('team')}, scopes: {scopes}{label}"


def warn_ending(routing=None, out=None):
    """Say which sign-ins end within a few days, or have ended. It reads sign-in.json and asks no server."""
    import signin_client

    try:
        routing = routing or server_client.read_routing()
    except server_client.ConfigError:
        return
    if routing is None:
        return
    names = {url: name for name, url in sorted(routing.servers.items(), reverse=True)}
    for line in signin_client.ending(names):
        print(line, file=out or sys.stderr)

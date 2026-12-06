"""Coding-agent session capture: transcript timestamps, bundle writing, and session-end auto-approve.

Layer 3 of the agent_memory package: depends on Layers 1-2 (runtime, repo,
delivery) plus git_history and approve.
"""

import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import server_client

from agent_memory import approval, delivery, git_history, repo, runtime

# How much of a large transcript's head and tail transcript_times reads first,
# and how far it widens a window that holds no timestamped line (one huge line).
TRANSCRIPT_TIME_WINDOW = 1 << 20
TRANSCRIPT_TIME_LIMIT = 8 << 20


def claude_slug(path):
    return str(path).replace("/", "-")


def resolve_transcript(payload, repo_path, session_id):
    raw = payload.get("transcript_path") or payload.get("agent_transcript_path")
    if raw:
        candidate = Path(os.path.expanduser(str(raw)))
        if candidate.is_file():
            return candidate
    projects = runtime.home() / ".claude" / "projects"
    if not projects.is_dir() or not session_id:
        return None
    roots = [repo_path]
    common = runtime.run(["git", "rev-parse", "--git-common-dir"], repo_path)
    if common:
        common_path = Path(common)
        if not common_path.is_absolute():
            common_path = Path(repo_path) / common_path
        if common_path.name == ".git":
            roots.append(str(common_path.parent))
    seen = set()
    for root in roots:
        if root in seen:
            continue
        seen.add(root)
        candidate = projects / claude_slug(root) / f"{session_id}.jsonl"
        if candidate.is_file():
            return candidate
    return None


def _transcript_line_time(line):
    """The top-level "timestamp" of one JSONL line, in UTC, or None."""
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    value = entry.get("timestamp") if isinstance(entry, dict) else None
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def transcript_times(path):
    """The first and last times a JSONL transcript records, as UTC text, or None for each.

    Claude Code and Codex put an ISO time on each line's top-level "timestamp".
    Cursor's agent transcript has none, so the caller falls back to now. Only
    the times are read: nothing else from the transcript reaches the bundle. A
    large file is read at its head and its tail only, to keep a hook fast. A
    window that holds no whole line (one huge line) widens, up to
    TRANSCRIPT_TIME_LIMIT.
    """

    def found(lines):
        return [t for t in map(_transcript_line_time, lines or []) if t is not None]

    head = tail = None
    window = TRANSCRIPT_TIME_WINDOW
    try:
        with open(path, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            while True:
                if size <= 2 * window:
                    handle.seek(0)
                    head = tail = handle.read().splitlines()
                    break
                if not head:
                    handle.seek(0)
                    head = handle.read(window).splitlines()[:-1]
                if not tail:
                    handle.seek(size - window)
                    tail = handle.read(window).splitlines()[1:]
                if (head and tail) or window >= TRANSCRIPT_TIME_LIMIT:
                    break
                window *= 2
    except OSError:
        return None, None

    def text(moment):
        return moment.replace(microsecond=0).isoformat()

    first = found(head)
    last = first if tail is head else found(tail)
    return (text(min(first)) if first else None, text(max(last)) if last else None)


def session_times(first_at, last_at, previous):
    """started_at and ended_at for a capture: the transcript's, else the earlier capture's or now.

    When only one side came from the transcript (a line too long to read), the
    start is kept no later than the end, so the landing check still has a window.
    """
    ended = last_at or runtime.now()
    started = first_at or previous.get("started_at") or runtime.now()
    try:
        if datetime.fromisoformat(started) > datetime.fromisoformat(ended):
            started = ended
    except (TypeError, ValueError):
        pass
    return started, ended


def load_payload(args):
    if sys.stdin.isatty():
        raise SystemExit("capture reads the hook JSON on stdin")
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    return json.loads(raw)


def commit_after_session_start(started_at, committer_epoch):
    if not started_at or not committer_epoch:
        return False
    try:
        parsed = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return committer_epoch >= int(parsed.timestamp())


def maybe_auto_approve_session(repo_path, cwd, bundle_path, previous):
    """Approve a commit this session actually made. Otherwise leave the inbox.

    The text is the commit message, never the last assistant reply, and HEAD
    from before the session is not treated as already kept.
    """
    cfg = repo.read_repo_config(repo_path)
    if not cfg.get("auto_approve"):
        return
    started = previous.get("captured_at") or previous.get("started_at")
    if not started:
        runtime.log("capture session-end: auto_approve left inbox; session has no earlier capture")
        return
    if runtime.run(["git", "rev-parse", "--is-inside-work-tree"], cwd) != "true":
        runtime.log("capture session-end: auto_approve left inbox; not a git checkout")
        return
    head = runtime.run(["git", "rev-parse", "HEAD"], repo_path)
    if not head:
        runtime.log("capture session-end: auto_approve left inbox; could not resolve HEAD")
        return
    # No network here: Codex gives SessionEnd about a second. The outbox is
    # checked now; the server is asked by sync, before it sends (unless_settled).
    if delivery.waiting_settled(repo.git_remote_repo_id(repo_path), [head]):
        runtime.log("capture session-end: commit already waiting in the outbox; inbox left for review")
        return
    if git_history.is_merge_commit(repo_path, head):
        runtime.log("capture session-end: HEAD is a merge commit; inbox left for review")
        return
    ct_s = runtime.run(["git", "log", "-1", "--format=%ct", head], repo_path)
    try:
        ct = int(ct_s) if ct_s else 0
    except ValueError:
        ct = 0
    if not commit_after_session_start(started, ct):
        runtime.log("capture session-end: HEAD is older than this session; inbox left for review")
        return
    remote_id = repo.git_remote_repo_id(repo_path)
    body = runtime.run(["git", "log", "-1", "--format=%B", head], repo_path) or ""
    text = git_history.draft_text_commit_only(body)
    if not text.strip():
        runtime.log("capture session-end: empty commit message; inbox left for review")
        return
    fresh = runtime.read_json(bundle_path)
    group = git_history.single_commit_hook_group(repo_path, head, body)
    fresh["draft"] = {
        "kind": "change",
        "domain": "code",
        "text": text,
        "commit": head,
    }
    fresh["ended_at"] = git_history.occurred_at_for_group(group)
    land_meta = fresh.get("land") if isinstance(fresh.get("land"), dict) else {}
    land_meta["remote_repo"] = remote_id or land_meta.get("remote_repo") or ""
    land_meta["commits"] = [
        {"sha": head, "subject": (body or "").split("\n", 1)[0].strip()}
    ]
    fresh["land"] = land_meta
    runtime.write_json(bundle_path, fresh)
    check = {"repo": remote_id, "shas": [head]} if remote_id else None
    try:
        approval.try_auto_approve_bundle(runtime.read_json(bundle_path), unless_settled=check)
    except (ValueError, OSError, server_client.ConfigError) as error:
        runtime.log(f"capture session-end auto_approve failed, inbox bundle kept: {error}")
        return
    delivery.spawn_sync()


def capture(args):
    try:
        payload = load_payload(args)
    except json.JSONDecodeError as error:
        runtime.log(f"capture ignored invalid json: {error}")
        return 0
    except SystemExit:
        raise
    except Exception as error:
        runtime.log(f"capture failed before a bundle: {error}")
        return 0

    try:
        write_capture(args, payload)
    except Exception as error:
        runtime.log(f"capture failed: {error}")
    return 0


def _session_commit_paths(repo_path, previous_head, current_head, started_at, ended_at):
    """Files touched by commits made during this session, so committing before SessionEnd doesn't lose paths.

    Uses `-c core.quotePath=false` so non-ASCII paths aren't C-quoted, and filters
    by `--no-merges --since <started_at>` so a `git pull` or `git checkout` during
    a read-only session doesn't attribute unrelated files to this session.
    """
    if not repo_path or not current_head:
        return []
    listing = ""
    if previous_head and previous_head != current_head:
        command = ["git", "-c", "core.quotePath=false", "log", "--no-merges", f"{previous_head}..{current_head}"]
        if started_at:
            command.extend(["--since", started_at])
        command.extend(["-n", "50", "--name-only", "--pretty=format:"])
        listing = runtime.run(command, repo_path)
    elif not previous_head and started_at:
        command = ["git", "-c", "core.quotePath=false", "log", "--no-merges", "HEAD", "-n", "20", "--since", started_at]
        if ended_at:
            # Allow a small grace window for microsecond truncation or slightly stale transcripts.
            try:
                end_dt = datetime.fromisoformat(str(ended_at).replace("Z", "+00:00"))
                if end_dt.tzinfo is None:
                    end_dt = end_dt.replace(tzinfo=timezone.utc)
                now_dt = datetime.now(timezone.utc)
                if (now_dt - end_dt).total_seconds() > 60:
                    command.extend(["--until", ended_at])
            except (ValueError, OverflowError):
                command.extend(["--until", ended_at])
        command.extend(["--name-only", "--pretty=format:"])
        listing = runtime.run(command, repo_path)
    return list(dict.fromkeys(line.strip() for line in listing.splitlines() if line.strip()))


def write_capture(args, payload):
    tool = args.tool
    event = args.event or str(payload.get("hook_event_name") or "capture")
    session_id = str(
        payload.get("session_id")
        or payload.get("conversation_id")
        or ""
    ).strip()
    if not session_id or "/" in session_id or session_id in {".", ".."}:
        runtime.log("capture skipped: missing session id")
        return

    cwd = payload.get("cwd")
    if not cwd:
        roots = payload.get("workspace_roots") or []
        cwd = roots[0] if roots else os.getcwd()
    cwd = os.path.expanduser(str(cwd))
    repo_path = repo.git_root(cwd)
    if repo.capture_disabled(repo_path):
        return

    in_work_tree = runtime.run(["git", "rev-parse", "--is-inside-work-tree"], cwd) == "true"
    summary = git_history.git_summary(repo_path) if in_work_tree else {
        "branch": "",
        "head": "",
        "status": "",
        "diff_stat": "",
        "paths": [],
    }
    folder = runtime.session_dir(tool, session_id)
    bundle_path = folder / "bundle.json"
    previous = runtime.read_json(bundle_path) if bundle_path.is_file() else {}
    prev_git = previous.get("git") if isinstance(previous.get("git"), dict) else {}
    prev_paths = [p for p in (prev_git.get("paths") or []) if isinstance(p, str) and p]
    prev_head = str(prev_git.get("head") or "")
    transcript = resolve_transcript(payload, repo_path, session_id)
    copy_name = previous.get("transcript_copy")
    if transcript is not None:
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / "transcript"
        same = target.is_file() and target.stat().st_size == transcript.stat().st_size
        quiet = not summary["status"] and not summary["diff_stat"] and same and summary["head"] == prev_head
        if quiet and event.lower() not in runtime.END_EVENTS:
            return
        if not same:
            shutil.copyfile(transcript, target)
            copy_name = "transcript"

    message = payload.get("last_assistant_message") or previous.get("last_assistant_message") or ""
    # The session's own times, so an old transcript captured late keeps its dates.
    source = transcript
    if source is None and copy_name and (folder / copy_name).is_file():
        source = folder / copy_name
    first_at, last_at = transcript_times(source) if source is not None else (None, None)
    started_at, ended_at = session_times(first_at, last_at, previous)
    commit_paths = (
        _session_commit_paths(repo_path, prev_head, summary["head"], started_at, ended_at) if in_work_tree else []
    )
    summary["paths"] = list(dict.fromkeys([*prev_paths, *summary["paths"], *commit_paths]))
    bundle = {
        "tool": tool,
        "session_id": session_id,
        "repo": repo_path,
        "started_at": started_at,
        # The first capture of this session id. A resumed or forked transcript can
        # start days earlier, so auto-approve keeps to this time, not started_at.
        "captured_at": previous.get("captured_at") or previous.get("started_at") or runtime.now(),
        "ended_at": ended_at,
        "event": event,
        "closed": previous.get("closed", False) or event.lower() in runtime.END_EVENTS,
        "transcript_copy": copy_name,
        "last_assistant_message": message,
        "git": summary,
        "pinned": previous.get("pinned", False),
    }
    runtime.write_json(bundle_path, bundle)

    if event.lower() in runtime.END_EVENTS:
        maybe_auto_approve_session(repo_path, cwd, bundle_path, previous)

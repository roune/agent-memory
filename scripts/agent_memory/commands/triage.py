"""CLI handlers for `agent-memory inbox` and `agent-memory prune`.

Layer 4 of the agent_memory package: orchestrates inbox inspection and batched
backlog triage via delivery.reject_bundles.
"""

import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from agent_memory import delivery, inbox, runtime

PREVIEW_LIMIT = 10


def _format_age(when, now):
    if when is None:
        return "?"
    seconds = max(0, int((now - when).total_seconds()))
    if seconds < 3600:
        return f"{max(1, seconds // 60)}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _repo_label(bundle, remotes=None):
    remote = inbox.bundle_remote_id(bundle, remotes=remotes)
    if remote:
        return remote.split("/", 1)[1] if "/" in remote else remote
    local = str(bundle.get("repo") or "").strip()
    return Path(local).name if local else "(no repo)"


def _snippet(bundle, limit=60):
    draft = bundle.get("draft") if isinstance(bundle.get("draft"), dict) else {}
    land_meta = bundle.get("land") if isinstance(bundle.get("land"), dict) else {}
    commits = land_meta.get("commits") if isinstance(land_meta.get("commits"), list) else []
    first_subject = str(commits[0].get("subject") or "") if commits and isinstance(commits[0], dict) else ""
    source = draft.get("text") or first_subject or bundle.get("last_assistant_message") or ""
    line = next((part.strip() for part in str(source).splitlines() if part.strip()), "")
    if not line:
        return ""
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _parse_older_than(value):
    if not value:
        return None
    try:
        return inbox.parse_duration(value)
    except ValueError as error:
        raise SystemExit(f"--older-than: {error}") from None


def _row_text(bundle, now, remotes=None):
    state = "hidden" if bundle.get("hidden") else "queue"
    age = _format_age(inbox.bundle_time(bundle), now)
    tool = bundle.get("tool") or "?"
    repo_name = _repo_label(bundle, remotes=remotes)
    sid = bundle.get("session_id") or ""
    text = _snippet(bundle)
    tail = f"  {text}" if text else ""
    return f"  [{state:6}] {age:>4}  {tool:<11}  {repo_name}  {sid}{tail}"


def inbox_cmd(args):
    """List local inbox bundles with queue/hidden counts and optional filters."""
    older_than = _parse_older_than(getattr(args, "older_than", ""))
    now = datetime.now(timezone.utc)
    remotes = {}
    counts = {}
    items = inbox.offered(True, counts)
    matched = inbox.filter_bundles(
        items,
        older_than=older_than,
        repo_filter=getattr(args, "repo", "") or None,
        tool=getattr(args, "tool", None),
        unlanded_only=bool(getattr(args, "unlanded", False)),
        now=now,
        remotes=remotes,
    )
    if getattr(args, "json_out", False):
        payload = {
            "counts": {
                "queue": counts.get("queue", 0),
                "hidden": counts.get("all", 0) - counts.get("queue", 0),
                "total": counts.get("all", 0),
            },
            "matched": len(matched),
            "bundles": [
                {
                    "session_id": item.get("session_id") or "",
                    "tool": item.get("tool") or "",
                    "status": "hidden" if item.get("hidden") else "queue",
                    "hidden_label": (item.get("hidden") or {}).get("label", ""),
                    "repo": item.get("repo") or "",
                    "remote_repo": inbox.bundle_remote_id(item, remotes=remotes),
                    "ended_at": item.get("ended_at") or "",
                    "snippet": _snippet(item, limit=120),
                }
                for item in matched
            ],
        }
        print(json.dumps(payload, indent=2))
        return 0

    hidden_total = counts.get("all", 0) - counts.get("queue", 0)
    print(f"Queue: {counts.get('queue', 0)} | Hidden: {hidden_total} | Total: {counts.get('all', 0)}")
    if not matched:
        if counts.get("all", 0):
            print("No bundles match those filters.")
        else:
            print("The inbox is empty.")
        return 0

    by_repo = Counter(_repo_label(item, remotes=remotes) for item in matched)
    if len(by_repo) > 1:
        summary = ", ".join(f"{name} ({count})" for name, count in by_repo.most_common())
        print(f"Repos: {summary}")
    if len(matched) != counts.get("all", 0):
        print(f"Showing {len(matched)} matching bundle(s):")
    for item in matched:
        print(_row_text(item, now, remotes=remotes))
    return 0


def prune_cmd(args):
    """Bulk-reject matching inbox bundles, batching git commit rejections on the server."""
    older_than = _parse_older_than(getattr(args, "older_than", ""))
    repo_filter = getattr(args, "repo", "") or None
    tool = getattr(args, "tool", None)
    unlanded_only = bool(getattr(args, "unlanded", False))
    prune_all = bool(getattr(args, "all_bundles", False))

    if not any((older_than, repo_filter, tool, unlanded_only, prune_all)):
        raise SystemExit(
            "prune needs at least one filter (--older-than, --repo, --tool, --unlanded) or --all"
        )

    now = datetime.now(timezone.utc)
    remotes = {}
    items = inbox.offered(True)
    matched = inbox.filter_bundles(
        items,
        older_than=older_than,
        repo_filter=repo_filter,
        tool=tool,
        unlanded_only=unlanded_only,
        now=now,
        remotes=remotes,
    )
    if not matched:
        print("prune: no matching bundles")
        return 0

    in_queue = sum(1 for item in matched if not item.get("hidden"))
    hidden = len(matched) - in_queue
    git_count = sum(1 for item in matched if item.get("tool") == "git")
    session_count = len(matched) - git_count
    print(
        f"Matched {len(matched)} bundle(s): {in_queue} in Queue, {hidden} hidden "
        f"({git_count} git, {session_count} session/note)."
    )
    for item in matched[:PREVIEW_LIMIT]:
        print(_row_text(item, now, remotes=remotes))
    if len(matched) > PREVIEW_LIMIT:
        print(f"  … and {len(matched) - PREVIEW_LIMIT} more")

    if getattr(args, "dry_run", False):
        print("Dry run: nothing was rejected.")
        return 0

    if not getattr(args, "yes", False):
        if not sys.stdin.isatty():
            raise SystemExit("re-run in a terminal, or pass --yes (or --dry-run to preview)")
        try:
            answer = input(f"Reject {len(matched)} bundle(s)? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in {"y", "yes"}:
            print("Nothing was rejected.")
            return 0

    result = delivery.reject_bundles(matched)
    rejected = result["rejected"]
    queued = result["queued"]
    failed = result["failed"]

    if rejected:
        note = (
            f" ({queued} git rejection(s) queued: agent-memory sync sends them)"
            if queued
            else ""
        )
        print(f"Rejected {rejected} bundle(s){note}.")
    for bundle, reason in failed:
        print(f"failed {bundle.get('tool')}:{bundle.get('session_id')}: {reason}", file=sys.stderr)
    return 1 if failed else 0

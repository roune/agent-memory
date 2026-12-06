"""Local inbox bundle discovery, default-branch detection, and queue filtering.

Layer 2 of the agent_memory package: depends only on stdlib and Layer 1
(runtime, repo).
"""

import fnmatch
import json
import re
import shlex
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_memory import repo, runtime

_DURATION_RE = re.compile(r"^(\d+)([hd])$", re.IGNORECASE)


def bundles():
    root = runtime.inbox_root()
    if not root.is_dir():
        return []
    found = []
    for path in root.glob("*/*/bundle.json"):
        try:
            found.append(runtime.read_json(path))
        except json.JSONDecodeError:
            continue
    return found


def find_bundle(session_id, tool=None):
    matches = [item for item in bundles() if item.get("session_id") == session_id]
    if tool is not None:
        matches = [item for item in matches if item.get("tool") == tool]
    if not matches:
        raise SystemExit(f"no inbox bundle for {session_id}")
    if len(matches) > 1:
        tools = ", ".join(sorted(item.get("tool") or "" for item in matches))
        raise SystemExit(f"{session_id} matches more than one tool: {tools}. Pass --tool.")
    return matches[0]


def default_branch(repo_path):
    ref = runtime.run(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], repo_path)
    if ref:
        return ref
    for name in ("main", "master"):
        if runtime.ok(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{name}"], repo_path):
            return name
    return "main"


def local_default_branch(repo_path, fall_back_to_head=True):
    """Local branch `land` should read, and the only one the git hook files from.

    `origin/HEAD` only supplies the name (`main` or `master`). Logging the
    remote-tracking ref skips commits that are on the local branch and not
    pushed, and files commits that are not on the local branch.

    With neither, land reads the checked-out branch. The hook passes
    fall_back_to_head=False and gets "" instead, so it never takes a feature
    branch for the default one.
    """
    ref = runtime.run(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], repo_path)
    if ref:
        name = ref.split("/", 1)[1] if "/" in ref else ref
        if runtime.ok(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{name}"], repo_path):
            return name
    for name in ("main", "master"):
        if runtime.ok(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{name}"], repo_path):
            return name
    if not fall_back_to_head:
        return ""
    head = runtime.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo_path)
    if head and head != "HEAD":
        return head
    return ref or "main"


def candidate_commits(bundle):
    """Commits the session can explain. The diff itself stays in git."""
    repo_path = bundle.get("repo") or ""
    if not repo_path or not Path(repo_path).is_dir():
        return []
    since = bundle.get("started_at") or ""
    paths = (bundle.get("git") or {}).get("paths") or []
    command = ["git", "log", "--all", "-n", "20", "--pretty=format:%H%x1f%s%x1f%B%x1e"]
    if since:
        command.extend(["--since", since])
    if paths:
        command.append("--")
        command.extend(paths)
    listing = runtime.run(command, repo_path)
    commits = []
    seen = set()
    for record in listing.split("\x1e"):
        record = record.strip("\n\r")
        if "\x1f" not in record:
            continue
        parts = record.split("\x1f", 2)
        if len(parts) < 2:
            continue
        sha = parts[0].strip()
        subject = parts[1].strip()
        body = parts[2].strip() if len(parts) > 2 else subject
        if not sha or sha in seen:
            continue
        seen.add(sha)
        commits.append({"sha": sha, "subject": subject, "body": body})
    return commits


def landed(bundle, branches=None):
    """Commits on the repo's default branch since the session started, touching its paths.

    Sessions that never modified any file (paths == []) stay out of the default
    queue unless pinned, so read-only Q&A sessions aren't promoted by later
    unrelated commits.

    `git log <branch>` lists only commits reachable from the branch, so each one
    is on it; no per-commit ancestry check is needed. branches caches
    default_branch per repo for one page build.
    """
    repo_path = bundle.get("repo") or ""
    if not repo_path or not Path(repo_path).is_dir():
        return []
    paths = (bundle.get("git") or {}).get("paths") or []
    if not paths:
        return []
    if branches is None:
        branches = {}
    if repo_path not in branches:
        branches[repo_path] = default_branch(repo_path)
    branch = branches[repo_path]
    since = bundle.get("started_at") or ""
    command = ["git", "log", branch, "--since", since, "--pretty=format:%H\t%s", "--", *paths]
    listing = runtime.run(command, repo_path)
    commits = []
    for line in listing.splitlines():
        if "\t" not in line:
            continue
        sha, subject = line.split("\t", 1)
        commits.append({"sha": sha, "subject": subject, "branch": branch})
    return commits


def offered(include_all, counts=None):
    """The bundles the review page shows. git runs only for a bundle the default queue may hide:
    one that isn't pinned (land, the git hooks, note and keep pin theirs) shows when it has landed.

    All inbox runs the same check, to say why the queue hides a bundle. counts, when given, gets
    how many bundles each tab holds: {"queue": n, "all": n}.
    """
    items = []
    branches = {}
    total = in_queue = 0
    for bundle in bundles():
        total += 1
        queued = bool(bundle.get("pinned")) or bool(landed(bundle, branches))
        in_queue += queued
        if queued:
            items.append(dict(bundle))
        elif include_all:
            items.append(dict(bundle, hidden=hidden_reason(bundle, branches)))
    items.sort(key=lambda item: item.get("ended_at") or "", reverse=True)
    if counts is not None:
        counts.update(queue=in_queue, all=total)
    return items


def hidden_reason(bundle, branches):
    """Why the default queue hides a bundle, for its badge on All inbox, and the command that pins it there."""
    repo = bundle.get("repo") or ""
    tool = bundle.get("tool") or ""
    keep_command = f"agent-memory keep {shlex.quote(bundle.get('session_id') or '')}" + (f" --tool {tool}" if tool else "")
    keep = {"keep_hint": "The queue hides it. To pin it there:", "keep": keep_command}
    if not repo or not Path(repo).is_dir():
        return dict(
            keep,
            label="Repo folder missing",
            why=f"{repo or 'Its repo'} isn't on this machine, so the queue can't see whether its work landed.",
        )
    paths = (bundle.get("git") or {}).get("paths") or []
    if not paths:
        return dict(
            keep,
            label="No files touched",
            why="This session didn't modify any files, so the queue hides it.",
        )
    # default_branch names the remote-tracking ref, origin/main: the badge says main.
    branch = branches.get(repo) or default_branch(repo)
    if branch.startswith("origin/"):
        branch = branch[len("origin/") :]
    return dict(
        keep,
        label=f"Not on {branch} yet",
        why=f"Nothing on {branch} since this session started touches its files, so the queue hides it.",
    )


def keep(args):
    bundle = find_bundle(args.session_id, args.tool)
    path = runtime.session_dir(bundle["tool"], bundle["session_id"]) / "bundle.json"
    bundle["pinned"] = True
    runtime.write_json(path, bundle)
    print(f"pinned {args.session_id}")


def drop(args):
    bundle = find_bundle(args.session_id, args.tool)
    folder = runtime.session_dir(bundle["tool"], bundle["session_id"])
    shutil.rmtree(folder)
    print(f"dropped {args.session_id}")


def parse_duration(spec):
    """Parse a positive duration like '7d' or '24h' into a timedelta, or raise ValueError."""
    text = str(spec or "").strip()
    match = _DURATION_RE.match(text)
    if not match:
        raise ValueError(f"duration must look like 7d or 24h, not {spec!r}")
    amount = int(match.group(1))
    if amount <= 0:
        raise ValueError(f"duration must be greater than zero, not {spec!r}")
    unit = match.group(2).lower()
    try:
        return timedelta(days=amount) if unit == "d" else timedelta(hours=amount)
    except OverflowError:
        raise ValueError(f"duration is too large: {spec!r}") from None


def bundle_time(bundle):
    """Best-effort UTC timestamp of a bundle (ended_at, else started_at), or None."""
    raw = bundle.get("ended_at") or bundle.get("started_at") or ""
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def bundle_remote_id(bundle, remotes=None):
    """Normalized remote repo id for a bundle, from land metadata or local origin (cached per repo_path)."""
    land_meta = bundle.get("land") if isinstance(bundle.get("land"), dict) else {}
    remote = (land_meta.get("remote_repo") or "").strip()
    if remote:
        return remote
    repo_path = str(bundle.get("repo") or "").strip()
    if not repo_path:
        return ""
    if remotes is not None and repo_path in remotes:
        return remotes[repo_path]
    found = repo.git_remote_repo_id(repo_path) if Path(repo_path).is_dir() else ""
    if remotes is not None:
        remotes[repo_path] = found
    return found


def _repo_matches(bundle, pattern, remotes=None):
    """Match pattern against normalized remote id (exact/glob/owner-name) or local repo path/name."""
    needle = str(pattern or "").strip().lower()
    if not needle:
        return True
    remote = bundle_remote_id(bundle, remotes=remotes).lower()
    local = str(bundle.get("repo") or "").strip().lower()
    short_remote = remote.split("/", 1)[1] if "/" in remote else remote
    local_name = Path(local).name if local else ""
    candidates = [value for value in (remote, short_remote, local, local_name) if value]
    if any(ch in needle for ch in "*?["):
        return any(fnmatch.fnmatchcase(value, needle) for value in candidates)
    return needle in candidates


def filter_bundles(items, *, older_than=None, repo_filter=None, tool=None, unlanded_only=False, now=None, remotes=None):
    """Filter offered bundles by age, repo, tool, and hidden/unlanded state."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    cache = {} if remotes is None else remotes
    kept = []
    for item in items:
        if unlanded_only and not item.get("hidden"):
            continue
        if tool and (item.get("tool") or "") != tool:
            continue
        if older_than is not None:
            when = bundle_time(item)
            if when is None or (moment - when) < older_than:
                continue
        if repo_filter and not _repo_matches(item, repo_filter, remotes=cache):
            continue
        kept.append(item)
    return kept

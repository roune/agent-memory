"""Git commit parsing, message cleaning, GitHub PR grouping, and bundle construction.

Layer 3 of the agent_memory package: depends only on stdlib and Layers 1-2
(runtime, repo). Pure domain logic without approval or CLI I/O.
"""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

from agent_memory import repo, runtime

# A trailer token has a hyphen (Co-Authored-By, Signed-off-by, Claude-Session).
# One-word lines such as "Note: ..." are prose and stay.
_TRAILER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+:\s*\S")
_GENERATED_RE = re.compile(r"^\s*\W*\s*Generated with \[?Claude Code", re.IGNORECASE)
_BARE_URL_RE = re.compile(r"^\s*<?https?://\S+>?\s*$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_SQUASH_SUFFIX_RE = re.compile(r"\s*\(#\d+\)\s*$")
# A paragraph that is only a rule, like the "---------" GitHub puts before squash trailers.
_RULE_RE = re.compile(r"^(?:[-=*_]{3,}\s*)+$")

_GITHUB_MERGE_RE = re.compile(r"^Merge pull request #(\d+)", re.IGNORECASE)
_SQUASH_PR_RE = re.compile(r"\(#(\d+)\)\s*$")

# One gh call answers land's whole window; past this many PRs it asks per commit.
GH_PR_LIMIT = 1000

# Unit separator between fields, record separator after each commit.
# A commit message cannot end up holding either one.
_LOG_FORMAT = "--pretty=format:%H%x1f%ct%x1f%B%x1e"


def _paragraphs(text):
    text = (text or "").replace("\x00", "").replace("\r\n", "\n")
    return [part.strip() for part in re.split(r"\n\s*\n", text.strip()) if part.strip()]


def _drop_generated_footer(paragraphs):
    """Remove a "Generated with Claude Code" line and a bare link right after it."""
    kept = []
    skip_url = False
    for part in paragraphs:
        lines = []
        for line in part.splitlines():
            if _GENERATED_RE.match(line):
                skip_url = True
                continue
            if skip_url and _BARE_URL_RE.match(line):
                skip_url = False
                continue
            skip_url = skip_url and not line.strip()
            lines.append(line)
        if any(line.strip() for line in lines):
            kept.append("\n".join(lines).strip())
    return kept


def clean_message(message):
    """A commit message without NUL, trailers, rule lines, or a generated-with footer."""
    paragraphs = [p for p in _drop_generated_footer(_paragraphs(message)) if not _RULE_RE.match(p)]
    if len(paragraphs) > 1 and all(_TRAILER_RE.match(line) for line in paragraphs[-1].splitlines()):
        paragraphs = paragraphs[:-1]
    return "\n\n".join(paragraphs)


def clean_pr_body(body):
    """A PR description without template comments or a generated-with footer."""
    return "\n\n".join(_drop_generated_footer(_paragraphs(_HTML_COMMENT_RE.sub("", body or ""))))


def draft_text_commit_only(commit_message):
    """Draft for git hook: the commit message only. The sha and repo are columns."""
    return clean_message(commit_message)


def single_commit_hook_group(repo_path, sha, message):
    ct_s = runtime.run(["git", "log", "-1", "--format=%ct", sha], repo_path)
    try:
        ct = int(ct_s) if ct_s else 0
    except ValueError:
        ct = 0
    return {
        "pr": None,
        "commits": [{"sha": sha, "committer_date": ct, "message": message or ""}],
    }


def no_pr_description(repo_path, pr_number):
    """The hook's describe: no gh call, so the hook never waits on GitHub."""
    return "", ""


def no_pr_for_sha(sha):
    return None


def draft_choice(bundle):
    """kind, domain, text and commit an auto-approve takes from a bundle's draft."""
    draft = bundle.get("draft") or {}
    kind = draft.get("kind") if draft.get("kind") in runtime.KINDS else "change"
    domain = draft.get("domain") if draft.get("domain") in runtime.DOMAINS else "code"
    return kind, domain, (draft.get("text") or "").strip(), (draft.get("commit") or "").strip()


def is_merge_commit(repo_path, sha):
    parents = runtime.run(["git", "rev-parse", f"{sha}^@"], repo_path).split()
    return len(parents) > 1


def _rev_list(repo_path, spec):
    listing = runtime.run(["git", "rev-list", "--reverse", spec], repo_path)
    return [line.strip() for line in listing.splitlines() if line.strip()]


def hook_commit_shas(repo_path, event, head):
    """Commits this hook invocation brought onto the branch, oldest first, merge commits included.

    post-merge: every commit reachable from HEAD but not from ORIG_HEAD, so a
    fast-forward or merge does not keep only the tip. After `git merge --squash`
    git runs post-merge with ORIG_HEAD at HEAD: nothing is new, and the squash
    commit comes later, through post-commit.

    post-commit: the new HEAD. When HEAD is a merge (a conflicted merge that
    `git commit` concluded, which runs no post-merge), the commits it merged.

    The caller groups them as land does: a merge commit's own message is never
    filed, it only names the pull request of the commits it brought in.
    """
    if event == "post-merge":
        orig = runtime.run(["git", "rev-parse", "--verify", "--quiet", "ORIG_HEAD"], repo_path)
        if orig == head:
            return []
        if orig:
            return _rev_list(repo_path, f"{orig}..{head}")
    if is_merge_commit(repo_path, head):
        return _rev_list(repo_path, f"{head}^1..{head}")
    return [head]


def pr_from_commit_message(message):
    if not message:
        return None
    first = message.strip().split("\n", 1)[0].strip()
    match = _GITHUB_MERGE_RE.match(first)
    if match:
        return int(match.group(1))
    match_sq = _SQUASH_PR_RE.search(first)
    if match_sq:
        return int(match_sq.group(1))
    return None


def gh_pr_description(repo_path, pr_number):
    out = runtime.run(
        [
            "gh",
            "pr",
            "view",
            str(pr_number),
            "--json",
            "title,body",
        ],
        repo_path,
    )
    if not out:
        return "", ""
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return "", ""
    title = (data.get("title") or "").strip()
    body = (data.get("body") or "").strip()
    return title, body


def gh_pr_for_sha(repo_path, sha):
    out = runtime.run(
        [
            "gh",
            "pr",
            "list",
            "--search",
            sha,
            "--state",
            "merged",
            "--json",
            "number,mergeCommit",
            "--limit",
            "20",
        ],
        repo_path,
    )
    if not out:
        return None
    try:
        rows = json.loads(out)
    except json.JSONDecodeError:
        return None
    for row in rows:
        mc = (row.get("mergeCommit") or {}).get("oid") or ""
        if mc == sha:
            num = row.get("number")
            return int(num) if num is not None else None
    return None


class GhMergedPrs:
    """The PRs merged since a date, from one `gh pr list` call, for land.

    land used to ask gh once per commit without a PR marker and once per PR for
    its description, which took about 20 s over a long history. This asks once,
    lazily, and answers both questions from that list. When the list fails, or
    is cut at GH_PR_LIMIT, what it doesn't hold is asked for alone, as before.
    """

    def __init__(self, repo_path, since_iso):
        self.repo = repo_path
        self.since_iso = since_iso
        self._prs = None
        self._loaded = False
        self.complete = False

    def _load(self):
        if self._loaded:
            return self._prs
        self._loaded = True
        try:
            since = datetime.fromisoformat(str(self.since_iso).replace("Z", "+00:00"))
            day = (since - timedelta(days=1)).date().isoformat()
        except ValueError:
            day = ""
        command = ["gh", "pr", "list", "--state", "merged", "--json", "number,title,body,mergeCommit"]
        command += ["--limit", str(GH_PR_LIMIT)]
        if day:
            command += ["--search", f"merged:>={day}"]
        out = runtime.run(command, self.repo)
        try:
            rows = json.loads(out) if out else None
        except json.JSONDecodeError:
            rows = None
        if not isinstance(rows, list):
            return None
        prs = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("number"), int):
                continue
            prs[row["number"]] = {
                "title": (row.get("title") or "").strip(),
                "body": (row.get("body") or "").strip(),
                "merge_commit": ((row.get("mergeCommit") or {}).get("oid") or "").lower(),
            }
        self._prs = prs
        self.complete = len(rows) < GH_PR_LIMIT
        self._by_merge_commit = {pr["merge_commit"]: n for n, pr in prs.items() if pr["merge_commit"]}
        return prs

    def pr_for_sha(self, sha):
        prs = self._load()
        if prs is None:
            return gh_pr_for_sha(self.repo, sha)
        found = self._by_merge_commit.get(sha.lower())
        if found is not None or self.complete:
            return found
        return gh_pr_for_sha(self.repo, sha)

    def describe(self, repo_path, pr_number):
        prs = self._load()
        if prs is not None and pr_number in prs:
            return prs[pr_number]["title"], prs[pr_number]["body"]
        return gh_pr_description(repo_path, pr_number)


def land_session_id(repo_key, group_key, pr_number, shas):
    raw = f"{repo_key}|{group_key}|{pr_number or ''}|" + ",".join(sorted(shas))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"land-{digest}"


def land_bundle_path(tool, session_id):
    return runtime.session_dir(tool, session_id) / "bundle.json"


def git_group_session_id(repo_key, group):
    """The session id land and the hook both give a group, so one group files one bundle."""
    shas = [m["sha"] for m in group["commits"]]
    prn = group.get("pr")
    return land_session_id(repo_key, f"pr-{prn}" if prn is not None else shas[0], prn, shas)


def _log_records(listing):
    commits = []
    for block in listing.split("\x1e"):
        block = block.strip("\n")
        if not block.strip():
            continue
        # An empty message leaves "sha\x1fct", once runtime.run() strips the output's end.
        parts = block.split("\x1f", 2)
        if len(parts) == 2:
            parts.append("")
        if len(parts) < 3:
            continue
        sha, ct_s, message = parts[0], parts[1], parts[2]
        try:
            ct = int(ct_s)
        except ValueError:
            ct = 0
        commits.append({"sha": sha, "committer_date": ct, "message": message.strip()})
    return commits


def commits_on_branch_since(repo_path, branch, since_iso):
    return _log_records(runtime.run(["git", "log", branch, f"--since={since_iso}", "--reverse", _LOG_FORMAT], repo_path))


def commit_records(repo_path, shas):
    """{sha, committer_date, message} for each sha, in the order given."""
    records = []
    # In batches, so a pull of many thousands of commits stays under ARG_MAX.
    for start in range(0, len(shas), 500):
        batch = shas[start : start + 500]
        records.extend(_log_records(runtime.run(["git", "log", "--no-walk=unsorted", _LOG_FORMAT, *batch], repo_path)))
    return records


def pr_numbers_from_merges(repo_path, merges):
    """Map each commit a "Merge pull request #N" commit brought in to N.

    The PR number is only on the merge commit, which land skips. The commits it
    merged are the ones reachable from its second parent and not from its first.
    """
    found = {}
    for item in merges:
        prn = pr_from_commit_message(item["message"])
        if prn is None:
            continue
        sha = item["sha"]
        listing = runtime.run(["git", "rev-list", f"{sha}^1..{sha}^2"], repo_path)
        for line in listing.splitlines():
            member = line.strip()
            if member:
                found.setdefault(member, prn)
    return found


def merge_titles(merges):
    """PR number -> the title GitHub writes under "Merge pull request #N from …"."""
    titles = {}
    for item in merges:
        prn = pr_from_commit_message(item["message"])
        if prn is None:
            continue
        _, _, rest = (item["message"] or "").strip().partition("\n")
        # Skip the "# Conflicts:" block git leaves when `git commit --no-edit` concludes a merge.
        lines = [line.strip() for line in clean_message(rest).splitlines()]
        title = next((line for line in lines if line and not line.startswith("#")), "")
        if title:
            titles.setdefault(prn, title)
    return titles


def build_land_groups(repo_path, commits, pr_for_sha=None):
    """Split off merge commits; group the rest by PR number when present.

    A root commit has no parent. It is filed like any single-parent commit.
    pr_for_sha(sha) is the last way to tell a commit's PR (gh_pr_for_sha by
    default); the git hook passes one that never calls gh.
    """
    pr_for_sha = pr_for_sha or (lambda sha: gh_pr_for_sha(repo_path, sha))
    merges = []
    singles = []
    for item in commits:
        parents = runtime.run(["git", "rev-parse", f"{item['sha']}^@"], repo_path).split()
        if len(parents) > 1:
            merges.append(item)
            continue
        singles.append(item)

    merged_by_pr = pr_numbers_from_merges(repo_path, merges)

    groups = []
    by_pr = {}
    orphan_singles = []

    for item in singles:
        prn = merged_by_pr.get(item["sha"])
        if prn is None:
            prn = pr_from_commit_message(item["message"])
        if prn is None:
            prn = pr_for_sha(item["sha"])
        if prn is not None:
            by_pr.setdefault(prn, []).append(item)
        else:
            orphan_singles.append(item)

    titles = merge_titles(merges)
    for prn, members in sorted(by_pr.items()):
        group = {"pr": prn, "commits": sorted(members, key=lambda x: x["committer_date"])}
        if prn in titles:
            group["merge_title"] = titles[prn]
        groups.append(group)

    for item in orphan_singles:
        groups.append({"pr": None, "commits": [item]})

    merge_notes = []
    for item in merges:
        prn = pr_from_commit_message(item["message"])
        if prn is not None:
            merge_notes.append(f"Merge commit {item['sha'][:10]} for PR #{prn} (PR group uses its squashed or direct commits).")
        else:
            merge_notes.append(
                f"Skipped merge commit {item['sha'][:10]}: {item['message'].splitlines()[0] if item['message'] else ''}".strip()
            )

    return groups, merge_notes


def draft_text_for_group(repo_path, group, describe=None):
    """PR title and description, then each commit message, each said once.

    The PR number, shas, and repo id are stored beside the text, so
    they are not repeated in what gets embedded. describe(repo, n) gives the
    PR's title and body (gh_pr_description by default). Without one, the title
    is the one a "Merge pull request" commit carries, if any.
    """
    describe = describe or gh_pr_description
    parts = []
    title = ""
    pr_number = group.get("pr")
    if pr_number is not None:
        title, body = describe(repo_path, pr_number)
        title = title or group.get("merge_title") or ""
        if title:
            parts.append(title)
        body = clean_pr_body(body)
        if body:
            parts.append(body)
    for member in group["commits"]:
        message = clean_message(member["message"])
        subject, _, rest = message.partition("\n")
        if title and _SQUASH_SUFFIX_RE.sub("", subject).strip() == title:
            message = rest.strip()
        if message:
            parts.append(message)
    return "\n\n".join(parts)


def git_paths_for_group(repo_path, shas):
    paths = []
    for sha in shas:
        paths.extend(repo.commit_files(repo_path, sha))
    out = []
    seen = set()
    for p in paths:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def started_at_for_group(group):
    """The group's oldest commit date: when the work it explains was committed."""
    times = [m["committer_date"] for m in group["commits"] if m.get("committer_date")]
    if not times:
        return runtime.now()
    return datetime.fromtimestamp(min(times), tz=timezone.utc).replace(microsecond=0).isoformat()


def occurred_at_for_group(group):
    times = [m["committer_date"] for m in group["commits"] if m.get("committer_date")]
    if not times:
        return runtime.now()
    latest = max(times)
    return datetime.fromtimestamp(latest, tz=timezone.utc).replace(microsecond=0).isoformat()


def git_bundle(repo_path, session_id, group, event, branch, tip, remote_id, draft_text):
    """An inbox bundle for one group of default-branch commits, from land or the git hook."""
    members = group["commits"]
    shas = [m["sha"] for m in members]
    return {
        "tool": "git",
        "session_id": session_id,
        "repo": repo_path,
        "started_at": started_at_for_group(group),
        "ended_at": occurred_at_for_group(group),
        "event": event,
        "closed": True,
        "transcript_copy": None,
        "last_assistant_message": "",
        "git": {
            "branch": branch,
            "head": tip,
            "status": "",
            "diff_stat": "",
            "paths": git_paths_for_group(repo_path, shas),
        },
        "pinned": True,
        "draft": {
            "kind": "change",
            "domain": "code",
            "text": draft_text,
            "commit": shas[-1],
        },
        "land": {
            "remote_repo": remote_id,
            "pull_request": group.get("pr"),
            "commits": [
                {"sha": m["sha"], "subject": (m["message"] or "").split("\n", 1)[0].strip()}
                for m in members
            ],
        },
    }


def git_summary(repo_path):
    status = runtime.run(["git", "status", "--porcelain"], repo_path)
    paths = []
    for line in status.splitlines():
        entry = line[3:] if len(line) > 3 else line
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1]
        entry = entry.strip().strip('"')
        if entry:
            paths.append(entry)
    return {
        "branch": runtime.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo_path),
        "head": runtime.run(["git", "rev-parse", "HEAD"], repo_path),
        "status": status,
        "diff_stat": runtime.run(["git", "diff", "--stat"], repo_path),
        "paths": paths,
    }

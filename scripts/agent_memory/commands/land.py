"""CLI handlers for `agent-memory git-hook` and `agent-memory land`.

Layer 4 of the agent_memory package: orchestrates git_history, inbox, approve,
delivery, repo, and runtime.
"""

import os
import shutil
from pathlib import Path

import outbox
import server_client

from agent_memory import approval, delivery, git_history, inbox, repo, runtime


def file_hook_group(repo_s, group, event, branch, tip, remote_id, auto_approve):
    """File one group of commits locally: an approved document in the outbox, or a bundle in the inbox.

    Returns the path written, or None when a bundle for this group already
    waits in the inbox (land filed it, or an earlier hook did).
    """
    session_id = git_history.git_group_session_id(remote_id or repo_s, group)
    bundle_path = git_history.land_bundle_path("git", session_id)
    if bundle_path.is_file():
        return None
    draft_text = git_history.draft_text_for_group(repo_s, group, describe=git_history.no_pr_description)
    bundle = git_history.git_bundle(
        repo_s, session_id, group, "git-" + event.replace("_", "-"), branch, tip, remote_id, draft_text
    )
    if auto_approve:
        try:
            kind, domain, text, commit = git_history.draft_choice(bundle)
            url, body = approval.approved_request(bundle, kind, domain, text, commit=commit)
            # The hook's own status call may time out, so sync asks again before
            # it sends: a commit someone else already explained gets no second memory.
            shas = [m["sha"] for m in group["commits"]]
            # A PR is dropped only when all its commits are settled: a duplicate
            # costs one Reject, a missed memory is lost.
            check = {"repo": remote_id, "shas": shas} if remote_id else None
            if check and len(shas) > 1:
                check["all"] = True
            return outbox.add(runtime.store_root(), url, "memory", body, unless_settled=check)
        except (ValueError, OSError, server_client.ConfigError) as error:
            runtime.log(f"git-hook: auto_approve failed, inbox bundle kept for review: {error}")
    runtime.write_json(bundle_path, bundle)
    return bundle_path


def _unfile(path):
    if path.name == "bundle.json":
        shutil.rmtree(path.parent, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def git_hook(args):
    """File the new default-branch commits locally first, check them with one short call, then start a detached sync.

    Only commits on the repo's default branch are filed, the branch land reads:
    a commit on a feature branch is filed when it reaches that branch. Commits
    are grouped by pull request the way land groups them, from the messages
    alone. The hook makes no other network call (no gh), so it returns within
    about two seconds even when the server doesn't answer.
    """
    repo_path = Path(args.repo or os.getcwd()).resolve()
    if runtime.run(["git", "rev-parse", "--is-inside-work-tree"], str(repo_path)) != "true":
        runtime.log("git-hook skipped: not a git repository")
        return 0
    repo_s = str(repo_path)
    if repo.capture_disabled(repo_s):
        runtime.log("git-hook skipped: capture disabled for repo")
        return 0
    cfg = repo.read_repo_config(repo_s)
    if not cfg.get("git_hooks"):
        return 0

    event = (args.event or "post-commit").lower()
    branch = runtime.run(["git", "symbolic-ref", "--quiet", "--short", "HEAD"], repo_s)
    default = inbox.local_default_branch(repo_s, fall_back_to_head=False)
    if not default:
        runtime.log(
            "git-hook skipped: no local default branch (origin/HEAD's branch, main or master); "
            "set origin/HEAD with git remote set-head origin --auto, or check out that branch once"
        )
        return 0
    if branch != default:
        runtime.log(f"git-hook skipped: {branch or 'detached HEAD'} is not the default branch {default}")
        return 0
    head = runtime.run(["git", "rev-parse", "HEAD"], repo_s)
    if not head:
        runtime.log("git-hook skipped: could not resolve HEAD")
        return 0
    shas = git_history.hook_commit_shas(repo_s, event, head)
    if not shas:
        return 0
    groups, _ = git_history.build_land_groups(
        repo_s, git_history.commit_records(repo_s, shas), pr_for_sha=git_history.no_pr_for_sha
    )
    remote_id = repo.git_remote_repo_id(repo_s)
    waiting = delivery.waiting_settled(remote_id, [m["sha"] for group in groups for m in group["commits"]])
    auto_approve = bool(cfg.get("auto_approve"))

    def file_group(group):
        return file_hook_group(repo_s, group, event, branch, head, remote_id, auto_approve)

    written = []
    for group in groups:
        members = [m for m in group["commits"] if m["sha"] not in waiting]
        if not members:
            continue
        group = dict(group, commits=members)
        path = file_group(group)
        if path is not None:
            written.append((path, group))
    # Commits pulled in by a merge may be settled already, by someone else or
    # by another laptop. Such a group is filed again with only the rest, so no
    # commit gets a second memory. On any failure the files stay.
    settled = delivery.server_settled(
        remote_id, [m["sha"] for _, group in written for m in group["commits"]], timeout=delivery.HOOK_STATUS_TIMEOUT
    )
    for path, group in written:
        rest = [m for m in group["commits"] if m["sha"] not in settled]
        if len(rest) == len(group["commits"]):
            continue
        _unfile(path)
        if rest:
            file_group(dict(group, commits=rest))
    delivery.spawn_sync()
    return 0


def land(args):
    repo_path = Path(args.repo).resolve()
    if not repo_path.is_dir():
        raise SystemExit(f"not a directory: {repo_path}")
    if runtime.run(["git", "rev-parse", "--is-inside-work-tree"], str(repo_path)) != "true":
        raise SystemExit(f"not a git repository: {repo_path}")
    if repo.capture_disabled(str(repo_path)):
        runtime.log("land skipped: capture disabled for repo")
        return 0
    delivery.warn_legacy()
    delivery.sync_first(quiet=False)

    since = repo.parse_since(args.since, args.since_hours)
    branch = inbox.local_default_branch(str(repo_path))
    tip = runtime.run(["git", "rev-parse", branch], str(repo_path))
    remote_id = repo.git_remote_repo_id(str(repo_path))
    commits = git_history.commits_on_branch_since(str(repo_path), branch, since)
    gh_prs = git_history.GhMergedPrs(str(repo_path), since)
    groups, merge_notes = git_history.build_land_groups(str(repo_path), commits, pr_for_sha=gh_prs.pr_for_sha)

    tool = "git"
    wrote = 0
    # One commits/status call for the whole window, plus what waits in the outbox.
    settled = delivery.settled_commits(remote_id, [m["sha"] for group in groups for m in group["commits"]])
    for group in groups:
        # Approve stores every commit of a group, so a commit already kept is
        # explained, and Reject remembers its commits. A PR that grew past an
        # earlier window files only the rest, under a new session id, so the
        # kept memory is not overwritten.
        members = [m for m in group["commits"] if m["sha"] not in settled]
        if not members:
            continue
        group = dict(group, commits=members)
        session_id = git_history.git_group_session_id(remote_id or str(repo_path), group)
        bundle_path = git_history.land_bundle_path(tool, session_id)
        if bundle_path.is_file():
            continue
        draft_text = git_history.draft_text_for_group(str(repo_path), group, describe=gh_prs.describe)
        runtime.write_json(
            bundle_path,
            git_history.git_bundle(str(repo_path), session_id, group, "land", branch, tip, remote_id, draft_text),
        )
        wrote += 1

    for merge_note in merge_notes:
        runtime.log(f"land: {merge_note}")
    if wrote:
        print(f"land: wrote {wrote} bundle(s) under {runtime.inbox_root() / tool}")
    else:
        print("land: no new bundles (nothing to file or all commits already kept or rejected)")
    return 0

"""Approval validation, server routing for writes, commit rechecks, and manual notes.

Layer 3 of the agent_memory package: depends on Layers 0-2 (memory_rules,
server_client, runtime, repo, delivery) and git_history.draft_choice.
"""

import json
import os
import shutil
import sys

import memory_rules
import server_client

from agent_memory import delivery, git_history, repo, runtime

# The tool a note is filed under: no harness wrote it.
NOTE_TOOL = runtime.NOTE_TOOL


class AlreadySettled(ValueError):
    """Approve found the git bundle's commits already kept or rejected. Nothing was stored."""

    def __init__(self, message, dropped):
        super().__init__(message)
        self.dropped = dropped


def note(args):
    text = (args.text or "").strip()
    if not text and not sys.stdin.isatty():
        text = sys.stdin.read().strip()
    if not text:
        raise SystemExit("pass --text, or pipe the memory text")
    session_id = args.session_id.strip()
    if not session_id or "/" in session_id or session_id in {".", ".."}:
        raise SystemExit("session id must be a single path segment")
    repo_path = repo.git_root(os.getcwd())
    rr = repo.git_remote_repo_id(repo_path)
    if not rr:
        raise SystemExit(
            f"note needs a remote repo id, and {repo_path} has none. Run it inside the git repo the memory is "
            "about, with an origin URL such as https://github.com/owner/name or git@host:owner/name, "
            "or set repo= in its .agent-memory.toml."
        )
    folder = runtime.session_dir(NOTE_TOOL, session_id)
    bundle_path = folder / "bundle.json"
    previous = runtime.read_json(bundle_path) if bundle_path.is_file() else {}
    # Before v0.1.0 a note was filed as a cursor bundle. Pinning the same id again
    # replaces that one, so the id doesn't match two tools in keep and drop.
    legacy = runtime.session_dir("cursor", session_id)
    legacy_path = legacy / "bundle.json"
    replaces_legacy = False
    if legacy_path.is_file():
        # Read it directly: read_json exits on bad JSON, and an unreadable
        # cursor bundle is not a note to replace.
        try:
            old = json.loads(legacy_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = {}
        if not isinstance(old, dict):
            old = {}
        if old.get("event") == "note":
            previous = previous or old
            replaces_legacy = True
    bundle = {
        "tool": NOTE_TOOL,
        "session_id": session_id,
        "repo": repo_path,
        "started_at": previous.get("started_at") or runtime.now(),
        "ended_at": runtime.now(),
        "event": "note",
        "closed": True,
        "transcript_copy": None,
        "last_assistant_message": "",
        "git": {"branch": "", "head": "", "status": "", "diff_stat": "", "paths": []},
        "pinned": True,
        "land": {"remote_repo": rr},
        "draft": {"kind": args.kind, "domain": args.domain, "text": text},
    }
    runtime.write_json(bundle_path, bundle)
    if replaces_legacy:
        shutil.rmtree(legacy)
    print(f"pinned {session_id}")
    print("Open it with: agent-memory review")


def commits_for_change(bundle, commit):
    """Commits and PR number a change stores: the pointer a later reader follows.

    A land or git-hook bundle lists its commits. When the chosen commit is one of
    them, the change explains all of them and the bundle's pull request. A
    session bundle, or a commit picked from outside that list, stores just it.
    """
    land_meta = bundle.get("land") if isinstance(bundle.get("land"), dict) else {}
    listed = [
        str(item.get("sha") or "").strip()
        for item in land_meta.get("commits") or []
        if isinstance(item, dict) and str(item.get("sha") or "").strip()
    ]
    chosen = commit.lower()
    if any(sha.lower() == chosen for sha in listed):
        pull_request = land_meta.get("pull_request")
        numbered = isinstance(pull_request, int) and not isinstance(pull_request, bool) and pull_request > 0
        return listed, pull_request if numbered else None
    return [commit], None


def chosen_server(remote_repo, name, home_url, home_token):
    """(url, token) of the server a Send to choice names: one of the repo's route's servers, or ValueError."""
    routing = server_client.read_routing()
    route = server_client.route_for(remote_repo, routing)
    if name == route.home:
        return home_url, home_token
    if name not in route.reads():
        raise ValueError(f"{name} isn't one of {remote_repo}'s servers ({', '.join(route.reads())}), so the memory can't go there")
    url = routing.servers[name]
    return url, server_client.token_for(url)


def check_supersedes(url, token, supersedes, name):
    """A memory can supersede only one its own server holds: the server marks the old one only then.

    Refuses with ValueError when the server answers that it doesn't hold it. When
    the server doesn't answer, Approve queues as usual and nothing is checked."""
    if not supersedes:
        return
    try:
        found = server_client.Client(url, token, delivery.PAGE_TIMEOUT).get_memory(supersedes)
    except (server_client.ServerError, server_client.ServerUnreachable):
        return
    if found is None:
        raise ValueError(
            f"{name or url} holds no memory {supersedes}, so this one can't supersede it there. Send it to the "
            "server that holds it, or leave Supersedes blank."
        )


def approved_request(
    bundle,
    kind,
    domain,
    text,
    commit="",
    org="",
    team="",
    person="",
    occurred_at="",
    remote_repo="",
    record="",
    subject="",
    alarm="",
    look_at="",
    supersedes="",
    superseded_by="",
    updates="",
    server="",
):
    """(server url, POST /v1/memories body) for an approved bundle. Raises ValueError or ConfigError.

    server names one of the route's servers for a session or note bundle (the
    review page's "send to"); blank means the route's home. A git bundle, a
    memory that stores a commit, goes to home only: commit dedupe asks home.

    The body is checked with the same rules the server uses. It has no id: the
    server builds it. With a token (auth on) the server takes person from the
    token, so the body leaves it out, and org and team stay out unless the form
    named them. With auth off they come from the form or the identity file.
    """
    text = memory_rules.clean_text(text)
    memory_rules.check_shape(kind, domain, text)
    repo_path = str(bundle.get("repo") or "").strip()
    tool = str(bundle.get("tool") or "").strip()
    session_id = str(bundle.get("session_id") or "").strip()
    if not repo_path or not tool or not session_id:
        raise ValueError("repo, tool, and session id are required")

    land_meta = bundle.get("land") or {}
    remote_repo = (remote_repo or land_meta.get("remote_repo") or "").strip()
    if not remote_repo:
        remote_repo = repo.git_remote_repo_id(repo_path)
    if not remote_repo:
        raise ValueError("remote repo id is required (origin URL or .agent-memory.toml repo=)")
    url, token = delivery.server_for(remote_repo)
    home_url = url
    server = (server or "").strip()
    if server:
        url, token = chosen_server(remote_repo, server, url, token)
    pinned = bool(token)

    org = (org or "").strip()
    team = (team or "").strip()
    if pinned:
        # Placeholders only for the checks below; they are not sent.
        check_org, check_team, person = org or "-", team or "-", "-"
    else:
        iden = repo.read_identity()
        org = org or (iden.get("org") or "").strip()
        team = team or (iden.get("team") or "").strip()
        person = ((person or "").strip() or (iden.get("person") or "").strip())
        memory_rules.check_identity(org, team, person)
        check_org, check_team = org, team

    occurred_at = (occurred_at or bundle.get("ended_at") or "").strip()
    if not occurred_at:
        occurred_at = runtime.now()
    memory_rules.check_record(record)

    commits = []
    pull_request = None
    if kind == "change":
        commit = memory_rules.check_commit(commit)
        commits, pull_request = commits_for_change(bundle, commit)

    document = memory_rules.build_document(
        kind=kind,
        domain=domain,
        text=text,
        repo=remote_repo,
        tool=tool,
        session_id=session_id,
        org=check_org,
        team=check_team,
        person=person,
        occurred_at=occurred_at,
        commit=commit,
        commits=commits,
        pull_request=pull_request,
        record=record,
        subject=subject,
        alarm=alarm,
        look_at=look_at,
        supersedes=supersedes,
        superseded_by=superseded_by,
        updates=updates,
    )
    body = {key: value for key, value in document.items() if key != "id"}
    if url != home_url and (tool == "git" or body.get("commit") or body.get("commits")):
        raise ValueError(
            f"a memory that stores a commit goes to {remote_repo}'s home server, where land and the git hooks "
            "look for kept commits; choose it in Send to"
        )
    if pinned:
        del body["person"]
        for field, chosen in (("org", org), ("team", team)):
            if not chosen:
                del body[field]
    return url, body


def recheck_git_bundle(bundle, check, kind, domain, text):
    """Ask again, at Approve, whether a git bundle's commits are settled. Raises AlreadySettled.

    A land bundle can wait in review while the git hook auto-approves the same
    commit, or another laptop keeps it. Approving it then would store a second
    memory for that commit. /v1/commits/status is asked, with the page's short
    timeout, and the outbox is read. If the server can't be reached, only the
    outbox is known. A queued approve carries no unless_settled: sync would
    drop the reviewed text if one commit were rejected meanwhile.

    Only what the server reports kept or rejected changes the bundle. When that
    is every commit it lists, it is dropped; when it is some, they are taken
    off it, and the text as edited is kept for the next try. A commit that only
    an outbox item covers (queued, or in failed/) is refused with the bundle
    kept, since that item may never reach the server.
    """
    on_server = delivery.server_settled(check["repo"], check["shas"], timeout=delivery.PAGE_TIMEOUT)
    waiting = delivery.waiting_settled(check["repo"], [sha for sha in check["shas"] if sha not in on_server])
    if not on_server and not waiting:
        return
    folder = runtime.session_dir(bundle["tool"], bundle["session_id"])
    land_meta = bundle.get("land") if isinstance(bundle.get("land"), dict) else {}
    listed = [c for c in land_meta.get("commits") or [] if isinstance(c, dict)]
    rest = [c for c in listed if str(c.get("sha") or "") not in on_server]

    def names(found):
        return ", ".join(sha[:10] for sha in check["shas"] if sha in found)

    said = []
    if on_server:
        said.append(f"{names(on_server)}: already kept or rejected on the server")
    if waiting:
        said.append(f"{names(waiting)}: waiting in the outbox (run agent-memory sync, or see its failed items)")
    said = "Not approved, so no commit gets a second memory. " + "; ".join(said) + "."
    if listed and not rest:
        shutil.rmtree(folder, ignore_errors=True)
        raise AlreadySettled(f"{said} Every commit of this bundle is settled, so the bundle was dropped.", True)
    draft = dict(bundle.get("draft") or {}, kind=kind, domain=domain, text=text)
    if rest and str(draft.get("commit") or "") in on_server:
        draft["commit"] = str(rest[-1].get("sha") or "")
    runtime.write_json(folder / "bundle.json", dict(bundle, draft=draft, land=dict(land_meta, commits=rest)))
    if 0 < len(rest) < len(listed):
        raise AlreadySettled(f"{said} Those were taken off this bundle. Check the text, then approve it again.", False)
    raise AlreadySettled(f"{said} The bundle is kept, with your text.", False)


def approve(
    bundle,
    kind,
    domain,
    text,
    commit="",
    org="",
    team="",
    person="",
    occurred_at="",
    remote_repo="",
    record="",
    subject="",
    alarm="",
    look_at="",
    supersedes="",
    superseded_by="",
    updates="",
    queue_only=False,
    unless_settled=None,
    server="",
):
    """Send the approved document to the server, or queue it, then delete the bundle.

    Returns {"status": "sent" or "queued", "id", "reason"}. A refusal (a 4xx)
    raises Refused and keeps the bundle; so does any other ValueError.
    queue_only and unless_settled are for the hooks: see outbox.add.
    """
    url, body = approved_request(
        bundle,
        kind,
        domain,
        text,
        commit=commit,
        org=org,
        team=team,
        person=person,
        occurred_at=occurred_at,
        remote_repo=remote_repo,
        record=record,
        subject=subject,
        alarm=alarm,
        look_at=look_at,
        supersedes=supersedes,
        superseded_by=superseded_by,
        updates=updates,
        server=server,
    )
    if not queue_only:
        check_supersedes(url, server_client.token_for(url), body.get("supersedes"), server or "its home server")
    if bundle.get("tool") == "git" and body.get("commits") and not queue_only:
        recheck_git_bundle(bundle, {"repo": body["repo"], "shas": list(body["commits"])}, kind, domain, text)
    status, answer = delivery.deliver(url, "memory", body, queue_only=queue_only, unless_settled=unless_settled)
    shutil.rmtree(runtime.session_dir(bundle["tool"], bundle["session_id"]))
    if status == "sent":
        found = {"status": "sent", "id": (answer or {}).get("id"), "reason": None}
    else:
        found = {"status": "queued", "id": None, "reason": answer}
    if server:
        found["server"] = server
    return found


def try_auto_approve_bundle(bundle, unless_settled=None):
    """Queue the bundle's draft as approved, and delete the bundle. Raises ValueError or ConfigError.

    Hooks never wait on the network: the document goes to the outbox, and a
    detached sync sends it.
    """
    kind, domain, text, commit = git_history.draft_choice(bundle)
    return approve(bundle, kind, domain, text, commit=commit, queue_only=True, unless_settled=unless_settled)

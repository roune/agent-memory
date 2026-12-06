"""agent-memory CLI package: capture, review, hook install, routing, and sync.

Standard library only (plus local repo modules and agent_memory_assets).
See docs/cli-refactor-plan.md for the package layout and enforced layer rules.

Modules:
  runtime      paths (store_root, home), JSON/log I/O, subprocess runner, version, hook_bin
  repo         git_root, .agent-memory.toml policy, remote id, identity, parse_since
  delivery     server_for/client_for, deliver, outbox sync, commits/status, reject_bundle
  inbox        bundle discovery, default branch, candidate_commits, offered/hidden_reason, keep/drop
  git_history  commit/PR cleaning, GhMergedPrs, land grouping, git_bundle, git_summary
  session_capture  transcript timestamps, bundle writing, session-end auto-approve
  approval     validation, Send to routing, commit rechecks, approve(), note()
  hooks.git    git hook install/remove/repoint and Cursor hooksPath safety
  hooks.editors  HarnessSpec registry (Cursor, Claude Code, Codex, Pi), install/uninstall/config
  review_ui.view  review page server status, whoami cache, Send to choices, identity summary
  review_ui.bundle  pure HTML rendering for each bundle card
  review_ui.render  pure HTML rendering for the review page
  review_ui.server  ReviewHandler on 127.0.0.1 and review.json lifecycle
  commands.doctor  read-only `doctor` diagnostic check
  commands.land  `land` and `git-hook` orchestration
  commands.login  `login`, `logout`, `setup-token`, and OIDC `--sign-in`
  commands.routing  `list`, `flush`, `sync`, `connect`, `server`, `route`
  commands.triage  `inbox` and `prune` backlog triage
  commands.misc  `identity`, `mcp`, `setup`, `migrate`
  cli          argparse setup and main()
"""

import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import editors  # noqa: E402
import server_client  # noqa: E402

from agent_memory import (  # noqa: E402
    approval,
    cli,
    commands,
    delivery,
    git_history,
    hooks,
    inbox,
    repo,
    review_ui,
    runtime,
    session_capture,
)
from agent_memory.approval import (  # noqa: E402
    AlreadySettled,
    NOTE_TOOL,
    approve,
    approved_request,
    check_supersedes,
    chosen_server,
    commits_for_change,
    note,
    recheck_git_bundle,
    try_auto_approve_bundle,
)
from agent_memory.session_capture import (  # noqa: E402
    TRANSCRIPT_TIME_LIMIT,
    TRANSCRIPT_TIME_WINDOW,
    capture,
    claude_slug,
    commit_after_session_start,
    load_payload,
    maybe_auto_approve_session,
    resolve_transcript,
    session_times,
    transcript_times,
    write_capture,
)
from agent_memory.cli import VersionAction, build_parser, main  # noqa: E402
from agent_memory.commands.doctor import doctor_cmd  # noqa: E402
from agent_memory.commands.land import file_hook_group, git_hook, land  # noqa: E402
from agent_memory.commands.misc import identity_cmd, mcp_cmd, migrate_cmd, setup_cmd  # noqa: E402
from agent_memory.commands.triage import inbox_cmd, prune_cmd  # noqa: E402
from agent_memory.commands.routing import (  # noqa: E402
    LIST_FILTERS,
    MCP_LABEL,
    check_server,
    connect_cmd,
    connect_editors,
    connect_found_editors,
    describe_server,
    editable,
    flush_cmd,
    list_from_server,
    list_memories,
    read_token_plan,
    read_token_stdin,
    resolve_failed,
    route_list,
    route_remove,
    route_set,
    route_show,
    routing_or_exit,
    save_read_token_plan,
    save_routing,
    say_followers,
    server_add,
    server_list,
    server_remove,
    setup_folders,
    sync_cmd,
)
from agent_memory.delivery import (  # noqa: E402
    HOOK_STATUS_TIMEOUT,
    NO_SERVER,
    PAGE_TIMEOUT,
    Refused,
    STATUS_BATCH,
    client_for,
    deliver,
    describe_caller,
    reject_bundle,
    reject_bundles,
    reset_legacy_warnings,
    server_config,
    server_for,
    server_settled,
    settled_commits,
    spawn_sync,
    sync_first,
    waiting_settled,
    warn_legacy,
)
from agent_memory.git_history import (  # noqa: E402
    GH_PR_LIMIT,
    GhMergedPrs,
    build_land_groups,
    clean_message,
    clean_pr_body,
    commit_records,
    commits_on_branch_since,
    draft_choice,
    draft_text_commit_only,
    draft_text_for_group,
    gh_pr_description,
    gh_pr_for_sha,
    git_bundle,
    git_group_session_id,
    git_paths_for_group,
    git_summary,
    hook_commit_shas,
    is_merge_commit,
    land_bundle_path,
    land_session_id,
    merge_titles,
    no_pr_description,
    no_pr_for_sha,
    occurred_at_for_group,
    pr_from_commit_message,
    pr_numbers_from_merges,
    single_commit_hook_group,
    started_at_for_group,
)
from agent_memory.hooks import editors as editor_hooks, git as git_hooks  # noqa: E402
from agent_memory.hooks.editors import (  # noqa: E402
    HARNESSES,
    HARNESS_BY_NAME,
    HarnessSpec,
    WRITERS,
    check_writable,
    codex_hooks_in_toml,
    command_entries,
    config_cmd,
    cursor_script,
    cursor_script_path,
    hook_command,
    hooked_clones,
    hooked_commands,
    install,
    ours,
    pi_extension_path,
    present_tools,
    prompt_yes_no,
    refuse_unmarked,
    strip_commands,
    uninstall,
    write_claude,
    write_codex,
    write_cursor,
    write_pi,
)
from agent_memory.hooks.git import (  # noqa: E402
    CURSOR_DISPATCHER,
    CURSOR_ORIGINAL,
    GIT_HOOK_NAMES,
    cursor_managed,
    git_hook_command,
    git_hook_layout,
    git_hooks_dir,
    git_hooks_in_cursor_folder,
    git_hooks_installed,
    git_hooks_record_key,
    git_hooks_record_path,
    git_hooks_still_run,
    read_git_hooks_record,
    remove_git_hooks,
    repoint_git_hooks,
    write_git_hooks,
    write_git_hooks_record,
)
from agent_memory.inbox import (  # noqa: E402
    bundle_remote_id,
    bundle_time,
    bundles,
    candidate_commits,
    default_branch,
    drop,
    filter_bundles,
    find_bundle,
    keep,
    landed,
    local_default_branch,
    offered,
    parse_duration,
)
from agent_memory.repo import (  # noqa: E402
    Identity,
    RepoConfig,
    capture_disabled,
    commit_files,
    format_repo_config_lines,
    git_remote_repo_id,
    git_root,
    identity_path,
    normalize_remote_url,
    parse_repo_config,
    parse_since,
    policy_repo_id,
    read_identity,
    read_repo_config,
    repo_policy_path,
    suggest_identity,
    write_identity,
    write_repo_config,
)
from agent_memory.review_ui import (  # noqa: E402
    bundle as review_bundle,
    render as review_render,
    server as review_server,
    view as review_view,
)
from agent_memory.review_ui.bundle import (  # noqa: E402
    LONG_TEXT_CHARS,
    NOTE_LABELS,
    bundle_anchor,
    home_field,
    identity_fields,
    pointer_block,
    readable_time,
    render_bundle,
    select_options,
)
from agent_memory.review_ui.render import (  # noqa: E402
    DONE,
    PAGE,
    render_failed,
    render_page,
)
from agent_memory.review_ui.server import (  # noqa: E402
    ReviewHandler,
    drop_review_state,
    review,
    review_alive,
    review_state_path,
    stop_on_signals,
    warn_server_version,
)
from agent_memory.review_ui.view import (  # noqa: E402
    page_status,
    send_to_choices,
    server_view,
    server_who,
)
from agent_memory.runtime import (  # noqa: E402
    BIN,
    DIST,
    DOMAINS,
    END_EVENTS,
    GIT_HOOK_MARKER,
    INSTALL_HINT,
    KINDS,
    MARKER,
    PORT_START,
    RECORDS,
    ROOT,
    WINDOWS_MESSAGE,
    cli_version,
    first_word as _first_word,
    git,
    home,
    hook_bin,
    inbox_root,
    lasting_agent_memory,
    lasting_command,
    log,
    move_old_state,
    move_state,
    now,
    ok,
    path_without_own_env,
    read_json,
    run,
    session_dir,
    sh_quote,
    store_root,
    write_json,
)

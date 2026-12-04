"""Git hook installation, Cursor hooksPath safety, removal, and repointing.

Layer 3 of the agent_memory package: depends on Layers 0-1 (server_client,
runtime, repo).
"""

import os
from pathlib import Path

import server_client

from agent_memory import repo, runtime

GIT_HOOK_NAMES = ("post-commit", "post-merge")
# Cursor points core.hooksPath at ~/.cursor/agent-hooks/<id>/ and owns that
# folder: hook names there link to its .dispatcher, which runs the hooks path
# the repo had before (named in .cursor-original-hooks-path) and then Cursor's
# own <hook>.cursor* files.
CURSOR_DISPATCHER = ".dispatcher"
CURSOR_ORIGINAL = ".cursor-original-hooks-path"


def git_hooks_dir(repo_path):
    """Directory git actually runs hooks from.

    `core.hooksPath` wins. Otherwise this is `git rev-parse --git-path hooks`,
    which follows the common git dir (linked worktrees do not have their own).
    """
    repo_path = str(Path(repo_path).resolve())
    custom = runtime.run(["git", "config", "--get", "core.hooksPath"], repo_path).strip()
    if custom:
        path = Path(os.path.expanduser(custom))
        if not path.is_absolute():
            # git runs hooks from the work tree root, whichever subfolder names the repo.
            path = Path(repo.git_root(repo_path)) / path
        return path
    found = runtime.run(["git", "rev-parse", "--git-path", "hooks"], repo_path).strip()
    if not found:
        return None
    path = Path(found)
    if not path.is_absolute():
        path = Path(repo_path) / path
    return path


def cursor_managed(hooks_dir):
    """True for a hooks folder Cursor manages: it has Cursor's dispatcher, or the file naming the path it replaced."""
    if hooks_dir is None:
        return False
    if (hooks_dir / CURSOR_ORIGINAL).is_file():
        return True
    try:
        return "@cursor-managed" in (hooks_dir / CURSOR_DISPATCHER).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def git_hook_layout(repo_path):
    """(scripts_dir, cursor_dir): where our hook scripts go, and Cursor's folder in front of it, or None.

    Without Cursor both are what git runs: git_hooks_dir() and None. In a
    Cursor-managed folder the scripts go to the hooks path Cursor recorded,
    which its dispatcher runs. scripts_dir is None when Cursor recorded none.
    """
    active = git_hooks_dir(repo_path)
    if not cursor_managed(active):
        return active, None
    try:
        text = (active / CURSOR_ORIGINAL).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        text = ""
    if not text:
        return None, active
    original = Path(text)
    if not original.is_absolute():
        # The dispatcher uses it as written, from the directory git runs hooks in.
        original = Path(repo.git_root(str(Path(repo_path).resolve()))) / original
    return original, active


def _dispatches(path, cursor_dir):
    """True if path is a link to Cursor's dispatcher in cursor_dir."""
    return path.is_symlink() and os.path.realpath(path) == os.path.realpath(cursor_dir / CURSOR_DISPATCHER)


def git_hook_command(path):
    """The executable an agent-memory git hook at path runs, or None when the file is not one."""
    try:
        txt = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if runtime.GIT_HOOK_MARKER not in txt:
        return None
    for line in txt.splitlines():
        if " git-hook" not in line:
            continue
        part = line.split("&&")[-1].strip()
        if part.startswith("exec "):
            part = part[len("exec "):]
        word = runtime.first_word(part)
        if word:
            return Path(word)
    return None


def git_hooks_installed(repo_path):
    """True if post-commit and post-merge are ours and git reaches them."""
    scripts_dir, cursor_dir = git_hook_layout(repo_path)
    for name in GIT_HOOK_NAMES:
        if cursor_dir is not None:
            entry = cursor_dir / name
            if not entry.is_symlink() and git_hook_command(entry) is not None:
                continue  # written into Cursor's folder by an older install
            if not _dispatches(entry, cursor_dir):
                return False
        if scripts_dir is None or git_hook_command(scripts_dir / name) is None:
            return False
    return True


def git_hooks_record_path():
    return server_client.config_dir() / "git-hooks"


def read_git_hooks_record():
    """{repo: {"dirs": [...], "links": [...]}}: where write_git_hooks put scripts and links to Cursor's dispatcher."""
    path = git_hooks_record_path()
    if not path.is_file():
        return {}
    data = runtime.read_json(path)
    return data if isinstance(data, dict) else {}


def git_hooks_record_key(repo_path):
    """One key per repository: the main worktree's root, whichever subfolder or linked worktree names it."""
    resolved = Path(repo_path).resolve()
    common = runtime.run(["git", "rev-parse", "--git-common-dir"], str(resolved)) if resolved.is_dir() else ""
    if not common:
        return str(resolved)
    common_dir = Path(os.path.realpath(resolved / common))
    if common_dir.name == ".git":
        return str(common_dir.parent)
    # A submodule or --separate-git-dir: the work tree, so git commands still run there.
    return runtime.run(["git", "rev-parse", "--show-toplevel"], str(resolved)) or str(common_dir)


def write_git_hooks_record(record):
    path = git_hooks_record_path()
    record = {repo_key: entry for repo_key, entry in record.items() if entry.get("dirs") or entry.get("links")}
    if not record:
        if path.exists():
            path.unlink()
        return
    runtime.write_json(path, record)


def _check_cursor_dir(scripts_dir, cursor_dir):
    """Refuse, before anything is written, a Cursor folder we can't hook into without touching Cursor's files."""
    dispatcher = cursor_dir / CURSOR_DISPATCHER
    if scripts_dir is None:
        raise SystemExit(
            f"core.hooksPath is {cursor_dir}, which Cursor manages, and its {CURSOR_ORIGINAL} names no hooks "
            "folder for its dispatcher to run. agent-memory doesn't write its hooks into Cursor's folder. "
            "Set core.hooksPath to a folder you manage, or unset it, and run this again."
        )
    if os.path.realpath(scripts_dir) == os.path.realpath(cursor_dir):
        raise SystemExit(f"{cursor_dir / CURSOR_ORIGINAL} names Cursor's own folder; left the hooks unchanged")
    if not dispatcher.is_file() or not os.access(dispatcher, os.X_OK):
        raise SystemExit(
            f"core.hooksPath is {cursor_dir}, which Cursor manages, but its {CURSOR_DISPATCHER} is missing. "
            "Open the repo in Cursor so it rebuilds the folder, or unset core.hooksPath, and run this again."
        )
    for name in GIT_HOOK_NAMES:
        path = cursor_dir / name
        moved = cursor_dir / f"{name}.agent-memory-user"
        # A link to the dispatcher there is Cursor's, renamed by an older install: write_git_hooks puts it back.
        if not _dispatches(moved, cursor_dir) and (moved.exists() or moved.is_symlink()):
            raise SystemExit(
                f"an older agent-memory install moved a hook aside to {moved}. Move it to {scripts_dir / name} "
                "or delete it, then run this again."
            )
        if _dispatches(path, cursor_dir) or not (path.exists() or path.is_symlink()):
            continue
        if not path.is_symlink() and git_hook_command(path) is not None:
            continue  # ours, from an older install: it moves to scripts_dir
        raise SystemExit(
            f"{path} is in Cursor's hooks folder but is neither agent-memory's nor a link to Cursor's "
            f"{CURSOR_DISPATCHER}. Left the hooks unchanged."
        )


def _default_hooks_dir(repo_path):
    common = runtime.run(["git", "rev-parse", "--git-common-dir"], repo_path)
    return Path(os.path.realpath(Path(repo_path) / common / "hooks")) if common else None


def _write_hook_scripts(hooks_dir, command):
    if hooks_dir.exists() and not hooks_dir.is_dir():
        raise SystemExit(f"git hooks path is not a directory: {hooks_dir}")
    for name in GIT_HOOK_NAMES:
        path = hooks_dir / name
        user_path = hooks_dir / f"{name}.agent-memory-user"
        if path.is_file():
            try:
                txt = path.read_text(encoding="utf-8")
            except OSError as error:
                raise SystemExit(f"could not read {path}: {error}") from error
            if runtime.GIT_HOOK_MARKER not in txt and user_path.exists():
                raise SystemExit(f"{path} is not an agent-memory hook and {user_path.name} already exists")
    try:
        hooks_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise SystemExit(f"could not create the git hooks directory {hooks_dir}: {error}") from error
    bin_quoted = runtime.sh_quote(command)
    for name in GIT_HOOK_NAMES:
        path = hooks_dir / name
        user_path = hooks_dir / f"{name}.agent-memory-user"
        if path.is_file() and runtime.GIT_HOOK_MARKER not in path.read_text(encoding="utf-8"):
            path.rename(user_path)
        user_quoted = runtime.sh_quote(user_path)
        # Do not forward "$@" to git-hook. post-merge is invoked with a squash
        # flag, and git-hook has no positional arguments.
        body = f"""#!/bin/sh
# {runtime.GIT_HOOK_MARKER}
cd "$(git rev-parse --show-toplevel)" && {bin_quoted} git-hook --event {name}
_am_status=$?
if [ -f {user_quoted} ]; then
  if [ -x {user_quoted} ]; then
    {user_quoted} "$@"
  else
    sh {user_quoted} "$@"
  fi
  _user_status=$?
  if [ "$_user_status" -ne 0 ]; then
    exit "$_user_status"
  fi
fi
exit "$_am_status"
"""
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)


def write_git_hooks(repo_path, command=None):
    """Install post-commit and post-merge hooks where git will run them.

    A hook we did not write is moved aside and called after ours. Reinstall
    rewrites only our script and leaves that saved hook in place. The hooks run
    command, by default the agent-memory running now (runtime.hook_bin()).

    When core.hooksPath is a folder Cursor manages, the scripts go to the hooks
    path Cursor's dispatcher runs (its .cursor-original-hooks-path), and the
    hook names in Cursor's folder link to the dispatcher, as Cursor's own do.
    Nothing of Cursor's is changed. Every script folder and link is recorded,
    so remove_git_hooks takes away exactly those.
    """
    command = command or runtime.hook_bin()
    repo_path = str(Path(repo_path).resolve())
    scripts_dir, cursor_dir = git_hook_layout(repo_path)
    if cursor_dir is not None:
        _check_cursor_dir(scripts_dir, cursor_dir)
    elif scripts_dir is None:
        raise SystemExit(f"could not locate the git hooks directory for {repo_path}")
    _write_hook_scripts(scripts_dir, command)

    key = git_hooks_record_key(repo_path)
    record = read_git_hooks_record()
    entry = record.get(key) or {}
    dirs = [d for d in entry.get("dirs", []) if os.path.realpath(d) != os.path.realpath(scripts_dir)]
    dirs.append(str(scripts_dir))
    links = [link for link in entry.get("links", []) if Path(link).is_symlink()]
    record[key] = {"dirs": dirs, "links": links}
    if cursor_dir is not None:
        try:
            for name in GIT_HOOK_NAMES:
                path = cursor_dir / name
                moved = cursor_dir / f"{name}.agent-memory-user"
                if _dispatches(moved, cursor_dir):
                    # An older install renamed Cursor's own link: give it back, unrecorded.
                    if not path.is_symlink() and git_hook_command(path) is not None:
                        path.unlink()
                    moved.rename(path)
                    continue
                if _dispatches(path, cursor_dir):
                    continue  # Cursor's link, or ours from before (already recorded)
                if path.is_file():
                    path.unlink()  # ours, from an older install that wrote into Cursor's folder
                os.symlink(CURSOR_DISPATCHER, path)
                links.append(str(path))
        except OSError as error:
            raise SystemExit(f"could not link {path} to Cursor's {CURSOR_DISPATCHER}: {error}") from error
        finally:
            write_git_hooks_record(record)
        print(
            f"core.hooksPath is {cursor_dir}, which Cursor manages. The hooks are in {scripts_dir}, "
            f"and {', '.join(GIT_HOOK_NAMES)} there link to Cursor's {CURSOR_DISPATCHER}, which runs them."
        )
    else:
        default = _default_hooks_dir(repo_path)
        if default is not None and os.path.realpath(scripts_dir) != os.path.realpath(default):
            print(
                f"core.hooksPath is {scripts_dir}, not {default}. If another tool manages that folder, it can "
                f"remove these hooks; `agent-memory config {repo_path}` shows whether they are installed."
            )
    write_git_hooks_record(record)
    return scripts_dir


def _remove_hook_scripts(base):
    for name in GIT_HOOK_NAMES:
        path = base / name
        user_path = base / f"{name}.agent-memory-user"
        if path.is_file() and not path.is_symlink() and git_hook_command(path) is not None:
            path.unlink()
        if not (path.exists() or path.is_symlink()) and user_path.is_file():
            user_path.rename(path)


def remove_git_hooks(repo_path):
    """Remove only what write_git_hooks wrote: its scripts and its links to Cursor's dispatcher.

    A hook that was moved aside is restored to its original name.
    """
    repo_path = str(Path(repo_path).resolve())
    record = read_git_hooks_record()
    entry = record.pop(git_hooks_record_key(repo_path), None) or {}
    for link in entry.get("links", []):
        path = Path(link)
        if _dispatches(path, path.parent):
            path.unlink()
    dirs = [Path(d) for d in entry.get("dirs", [])]
    if Path(repo_path).is_dir():
        dirs += [d for d in git_hook_layout(repo_path) if d is not None]
    seen = set()
    for base in dirs:
        if os.path.realpath(base) not in seen:
            seen.add(os.path.realpath(base))
            _remove_hook_scripts(base)
    write_git_hooks_record(record)


def git_hooks_in_cursor_folder(repo_path):
    """Cursor's folder, when our hooks are plain files in it (an older install), else None."""
    _, cursor_dir = git_hook_layout(repo_path)
    if cursor_dir is None:
        return None
    for name in GIT_HOOK_NAMES:
        path = cursor_dir / name
        if not path.is_symlink() and git_hook_command(path) is not None:
            return cursor_dir
    return None


def git_hooks_still_run(repo_path, command):
    """{hooks file: executable} for our git hooks that git runs in repo and that run something other than command."""
    found = {}
    for base in git_hook_layout(repo_path):
        if base is None:
            continue
        for name in GIT_HOOK_NAMES:
            runs = git_hook_command(base / name)
            if runs is not None and str(runs) != str(command):
                found[str(base / name)] = runs
    return found


def repoint_git_hooks(command, repos, rewrite=True):
    """Point our git hooks in repos at command. Returns {repo: {hook file: executable}} that still run another one."""
    left = {}
    seen = set()
    for repo_path in repos:
        repo_path = str(Path(repo_path).resolve())
        if repo_path in seen or not Path(repo_path).is_dir():
            continue
        seen.add(repo_path)
        # Outside a repo, git config would still answer with a global core.hooksPath.
        if runtime.run(["git", "rev-parse", "--is-inside-work-tree"], repo_path) != "true":
            continue
        if not git_hooks_still_run(repo_path, command) and not (rewrite and git_hooks_in_cursor_folder(repo_path)):
            continue
        if rewrite:
            try:
                write_git_hooks(repo_path, command)
                print(f"pointed the git hooks in {repo_path} at {command}")
            except SystemExit as error:
                print(f"left the git hooks in {repo_path} unchanged: {error}")
        stale = git_hooks_still_run(repo_path, command)
        if stale:
            left[repo_path] = stale
    return left

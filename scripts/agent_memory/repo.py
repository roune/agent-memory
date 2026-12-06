"""Repository policy (.agent-memory.toml), remote id normalization, identity, and time parsing.

Layer 1 of the agent_memory package: depends only on stdlib and runtime.
"""

import getpass
import os
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import memory_rules

from agent_memory import runtime

_CONFIG_BOOL_KEYS = frozenset({"capture", "git_hooks", "auto_approve"})


@dataclass(frozen=True)
class RepoConfig:
    """Typed view of a repository's .agent-memory.toml policy."""

    capture: bool = True
    repo: str = ""
    git_hooks: bool = False
    auto_approve: bool = False

    def to_dict(self):
        return {
            "capture": self.capture,
            "repo": self.repo,
            "git_hooks": self.git_hooks,
            "auto_approve": self.auto_approve,
        }


@dataclass(frozen=True)
class Identity:
    """Typed view of ~/.config/agent-memory/identity."""

    org: str = ""
    team: str = ""
    person: str = ""

    @property
    def complete(self):
        return bool(self.org and self.team and self.person)

    def to_dict(self):
        return {"org": self.org, "team": self.team, "person": self.person}


def git_root(cwd):
    found = runtime.run(["git", "rev-parse", "--show-toplevel"], cwd)
    return found or cwd


def repo_policy_path(repo):
    return Path(repo) / ".agent-memory.toml"


def parse_repo_config(text):
    """Parse minimal key = value lines from .agent-memory.toml (TOML-like)."""
    cfg = {
        "capture": True,
        "repo": "",
        "git_hooks": False,
        "auto_approve": False,
    }
    if not text or not str(text).strip():
        return cfg
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or "=" not in line:
            continue
        key, _, rest = line.partition("=")
        key = key.strip().lower().replace("-", "_")
        val = rest.strip()
        if val.startswith('"') and val.endswith('"') and len(val) >= 2:
            val = val[1:-1]
        elif val.startswith("'") and val.endswith("'") and len(val) >= 2:
            val = val[1:-1]
        if key == "repo":
            cfg["repo"] = val
        elif key in _CONFIG_BOOL_KEYS:
            low = val.lower()
            if low in {"true", "1", "yes"}:
                cfg[key] = True
            elif low in {"false", "0", "no"}:
                cfg[key] = False
    return cfg


def read_repo_config(repo):
    path = repo_policy_path(repo)
    if not path.is_file():
        return parse_repo_config("")
    return parse_repo_config(path.read_text(encoding="utf-8"))


def format_repo_config_lines(cfg):
    """Build TOML lines for known policy keys."""
    chunks = []
    repo_val = (cfg.get("repo") or "").strip()
    if repo_val:
        esc = str(repo_val).replace("\\", "\\\\").replace('"', '\\"')
        chunks.append(f'repo = "{esc}"\n')
    for bk in ("capture", "git_hooks", "auto_approve"):
        if bk in cfg:
            chunks.append(f"{bk} = {'true' if cfg[bk] else 'false'}\n")
    return chunks


def write_repo_config(repo, updates):
    """Merge updates into .agent-memory.toml, keeping unrecognized lines."""
    path = repo_policy_path(repo)
    merged = dict(read_repo_config(repo))
    merged.update(updates)
    preserved = []
    if path.is_file():
        for raw in path.read_text(encoding="utf-8").splitlines():
            stripped = raw.split("#", 1)[0].strip()
            if not stripped or "=" not in stripped:
                preserved.append(raw)
                continue
            key = stripped.partition("=")[0].strip().lower().replace("-", "_")
            if key in {"repo", "capture", "git_hooks", "auto_approve"}:
                continue
            preserved.append(raw)
    while preserved and not preserved[-1].strip():
        preserved.pop()
    out = []
    out.extend(preserved)
    if preserved:
        out.append("")
    out.extend(format_repo_config_lines(merged))
    text = "\n".join(out)
    if text and not text.endswith("\n"):
        text += "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def capture_disabled(repo):
    cfg = read_repo_config(repo)
    if not cfg.get("capture", True):
        return True
    ignore = runtime.home() / ".config" / "agent-memory" / "ignore"
    if ignore.is_file():
        repo_path = str(Path(repo).resolve())
        for line in ignore.read_text(encoding="utf-8").splitlines():
            item = line.strip()
            if item and (repo_path == item or repo_path.startswith(item.rstrip("/") + "/")):
                return True
    return False


def identity_path():
    return runtime.home() / ".config" / "agent-memory" / "identity"


def read_identity():
    path = identity_path()
    if not path.is_file():
        return {"org": "", "team": "", "person": ""}
    org = team = person = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("org"):
            org = line.split("=", 1)[1].strip() if "=" in line else ""
        elif line.startswith("team"):
            team = line.split("=", 1)[1].strip() if "=" in line else ""
        elif line.startswith("person"):
            person = line.split("=", 1)[1].strip() if "=" in line else ""
    return {"org": org, "team": team, "person": person}


def _slugify_person(raw):
    text = unicodedata.normalize("NFKD", str(raw or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def suggest_identity():
    """Suggested solo-laptop defaults for ~/.config/agent-memory/identity. Never writes."""
    candidates = [runtime.run(["git", "config", "--global", "user.name"]) or "", os.environ.get("USER") or ""]
    try:
        candidates.append(getpass.getuser())
    except Exception:
        pass
    person = next((slug for raw in candidates if (slug := _slugify_person(raw))), "me")
    return {"org": "personal", "team": "solo", "person": person}


def write_identity(org, team, person):
    """Validate and atomically write ~/.config/agent-memory/identity (mode 0600)."""
    org = str(org or "").strip()
    team = str(team or "").strip()
    person = str(person or "").strip()
    for name, value in (("org", org), ("team", team), ("person", person)):
        if "\n" in value or "\r" in value:
            raise ValueError(f"{name} must be a single line")
    memory_rules.check_identity(org, team, person)
    path = identity_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    content = f"org = {org}\nteam = {team}\nperson = {person}\n".encode("utf-8")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(content)
    os.chmod(temp, 0o600)
    os.replace(temp, path)
    return path


def policy_repo_id(repo):
    return (read_repo_config(repo).get("repo") or "").strip()


def normalize_remote_url(raw):
    if not raw or not str(raw).strip():
        return ""
    s = str(raw).strip()
    if s.startswith("git@"):
        rest = s[4:]
        if ":" in rest:
            host, path = rest.split(":", 1)
            host = host.strip().lower()
            path = path.strip().rstrip("/")
            if path.endswith(".git"):
                path = path[:-4]
            return f"{host}/{path}"
        return ""
    try:
        parsed = urlparse(s)
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        path = (parsed.path or "").strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        return f"{host}/{path}" if path else ""
    except Exception:
        return ""


def git_remote_repo_id(repo):
    policy = policy_repo_id(repo)
    if policy:
        return policy
    url = runtime.run(["git", "remote", "get-url", "origin"], repo)
    return normalize_remote_url(url)


def parse_since(value, default_hours):
    if not value or not str(value).strip():
        when = datetime.now(timezone.utc) - timedelta(hours=default_hours)
        return when.replace(microsecond=0).isoformat()
    s = str(value).strip()
    if re.match(r"^-?\d+$", s):
        when = datetime.now(timezone.utc) - timedelta(hours=int(s))
        return when.replace(microsecond=0).isoformat()
    try:
        parsed = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.replace(microsecond=0).isoformat()
    except ValueError:
        raise SystemExit(
            f"--since expects ISO-8601 datetime or hours as integer (got {value!r})"
        ) from None


def commit_files(repo, sha):
    listing = runtime.run(["git", "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", sha], repo)
    return [line.strip() for line in listing.splitlines() if line.strip()]

"""Bearer tokens: who is calling, what they may do, and whose name they write under. Standard library only.

A token is a random secret, `am_…`, shown once when it is minted. The server
keeps only its sha256. Each token has scopes:

  read   GET /v1/memories, GET /v1/repos, POST /v1/search, POST /v1/commits/status, and /mcp
  write  POST /v1/memories, /v1/rejections
  admin  POST /v1/admin/import
  POST /v1/tokens needs read and write, since the child it mints reads.
  GET /v1/whoami takes any valid token.

Scopes don't imply each other. A laptop's token is read,write. Give admin to
a separate token for `migrate` (PR 4) and revoke it afterwards: import keeps
each row's own person, so admin can write as anyone.

A write may supersede a memory in any org. The stamp only links the old row
to the new one; its text never changes, and both stay readable. That is a
decision (2026-11-22): each person answers for what they write, and controls
can come later.

With auth on, a token pins `person`, and `org` and `team` default to the
token's own and may only be overridden with values the token allows. With
auth off (local compose only), every caller has every scope and the identity
comes from the request body, as it does on the laptop today.

A token may also have:

  expires_at  after it, every route answers 401 with code "expired". A child
              ends when its parent does, whichever comes first.
  resource    a path such as /mcp: the token works there and below it, on a
              path-segment boundary, and nowhere else (401). None works
              everywhere, as every hand-made token does.
  source      where it came from: manual (token create), signin (agent-memory
              login), setup (setup-token), child (POST /v1/tokens) or oauth
              (an MCP client). docs/sso-plan.md adds signin, setup and oauth.
"""

import hashlib
import json
import re
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

SCOPES = ("read", "write", "admin")
SOURCES = ("manual", "signin", "setup", "child", "oauth", "panel")
PREFIX = "am_"
LOCAL = "local"
MAX_LABEL = 64
# A lifetime has no maximum by decision (docs/sso-plan.md); this bound only
# keeps the date inside what datetime can hold. Pass never for no end.
MAX_LIFETIME = timedelta(days=36500)
# last_used_at is written at most this often per token, so a read is rarely a write.
TOUCH_EVERY = timedelta(hours=1)
_LIFETIME = re.compile(r"(\d+)([hd])")


class AuthError(Exception):
    """A request the token can't make: 401 (no or bad token) or 403 (not allowed).

    code "identity" marks a 403 about one body's person, org or team, not about
    the token itself: a client can set that one request aside and send the rest.
    """

    def __init__(self, status, message, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def new_secret():
    return PREFIX + secrets.token_urlsafe(32)


def new_token_id():
    return "t_" + secrets.token_hex(6)


def hash_secret(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def parse_scopes(value):
    """'read,write' or a list -> ('read', 'write') in SCOPES order. Unknown or none -> ValueError."""
    items = value.split(",") if isinstance(value, str) else list(value)
    found = {item.strip().lower() for item in items if str(item).strip()}
    unknown = sorted(found - set(SCOPES))
    if unknown:
        raise ValueError(f"unknown scope: {', '.join(unknown)} (scopes: {', '.join(SCOPES)})")
    if not found:
        raise ValueError("a token needs at least one scope")
    return tuple(scope for scope in SCOPES if scope in found)


def clean_label(value, required=False):
    """A token label: trimmed, at most MAX_LABEL characters, no control characters.

    `token list` prints one token per line, so a newline or tab in a label
    would break it. Empty is allowed unless required.
    """
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError("label must be text")
    label = value.strip()
    if required and not label:
        raise ValueError(f"label must be 1 to {MAX_LABEL} characters")
    if len(label) > MAX_LABEL:
        raise ValueError(f"label must be at most {MAX_LABEL} characters")
    if any(unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") for char in label):
        raise ValueError("label can't contain control characters or line breaks")
    return label


def parse_lifetime(value):
    """'12h', '90d' or 'never' -> a timedelta, or None for never. Anything else -> ValueError."""
    text = str(value).strip().lower()
    if text == "never":
        return None
    match = _LIFETIME.fullmatch(text)
    if match is None or int(match.group(1)) < 1:
        raise ValueError(f"a lifetime is <n>h, <n>d or never, with n at least 1, not {value!r}")
    amount = int(match.group(1))
    # Checked before timedelta, which overflows on a huge amount.
    if amount > MAX_LIFETIME.days * (24 if match.group(2) == "h" else 1):
        raise ValueError(f"a lifetime is at most {MAX_LIFETIME.days}d; pass never for no end")
    return timedelta(hours=amount) if match.group(2) == "h" else timedelta(days=amount)


def parse_time(value):
    """An ISO 8601 time from the store, or None."""
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def stamp(moment):
    """A time as the store writes it: UTC, whole seconds, ISO 8601."""
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def expires_after(lifetime, now=None):
    """The expires_at for a lifetime from parse_lifetime, or None for never."""
    if lifetime is None:
        return None
    return stamp((now or datetime.now(timezone.utc)) + lifetime)


def clean_resource(value):
    """A token's resource: None, or an absolute path with no query, fragment, dot segment or trailing slash."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.startswith("/") or any(char in value for char in "?#\\ "):
        raise ValueError(f"a resource is a path such as /mcp, not {value!r}")
    path = value.rstrip("/") or "/"
    if any(part in (".", "..") for part in path.split("/")):
        raise ValueError(f"a resource can't contain . or .. segments: {value!r}")
    return path


def resource_allows(resource, path):
    """Whether a token bound to resource may be used on path. /mcp allows /mcp and /mcp/x, not /mcpx."""
    if resource is None or resource == "/":
        return True
    return path == resource or path.startswith(resource + "/")


def ends_at(row):
    """When a token row stops working: its own expires_at or its parent's, whichever is sooner."""
    ends = [parse_time(row.get(name)) for name in ("expires_at", "parent_expires_at")]
    ends = [moment for moment in ends if moment is not None]
    return min(ends) if ends else None


# What to do about an expired token, by where it (or its parent) came from.
_RENEW = {
    "signin": "sign in again with agent-memory login",
    "setup": "make a new one with agent-memory setup-token",
    "oauth": "sign in again from your MCP client",
}


def is_expired(row, now=None):
    """Whether the token, or its parent, has expired."""
    end = ends_at(row)
    return end is not None and end <= (now or datetime.now(timezone.utc))


def check_live(row, now=None):
    """Raise a 401 with code expired once the token, or its parent, has expired."""
    if is_expired(row, now):
        source = row.get("source")
        if source == "child":
            source = row.get("parent_source")
        advice = _RENEW.get(source, "ask whoever gave it to you for a new one")
        raise AuthError(401, f"this token expired at {stamp(ends_at(row))}; {advice}", code="expired")


def check_resource(row, path):
    """Raise a 401 when a token bound to a resource is used outside it."""
    resource = row.get("resource")
    if not resource_allows(resource, path):
        raise AuthError(401, f"this token is only for {resource}", code="resource")


def needs_touch(last_used_at, now=None):
    """Whether last_used_at is old enough to write again."""
    last = parse_time(last_used_at)
    return last is None or (now or datetime.now(timezone.utc)) - last >= TOUCH_EVERY


def bearer(header):
    """The secret in `Authorization: Bearer am_…`, or None."""
    if not header:
        return None
    kind, _, value = header.strip().partition(" ")
    if kind.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


@dataclass(frozen=True)
class Caller:
    token_id: str
    person: str | None
    org: str | None
    team: str | None
    allowed_orgs: tuple = ()
    allowed_teams: tuple = ()
    scopes: tuple = SCOPES
    label: str = ""
    auth: bool = True
    expires_at: str | None = None
    resource: str | None = None
    source: str = "manual"

    @classmethod
    def local(cls):
        """Auth off: every scope, identity from the request body."""
        return cls(token_id=LOCAL, person=None, org=None, team=None, auth=False)

    @classmethod
    def from_row(cls, row):
        return cls(
            token_id=row["id"],
            person=row["person"],
            org=row["org"],
            team=row["team"],
            allowed_orgs=tuple(json.loads(row["allowed_orgs"])),
            allowed_teams=tuple(json.loads(row["allowed_teams"])),
            scopes=tuple(json.loads(row["scopes"])),
            label=row["label"],
            expires_at=stamp(ends_at(row)) if ends_at(row) else None,
            resource=row.get("resource"),
            source=row.get("source") or "manual",
        )

    def require(self, scope):
        if scope not in self.scopes:
            raise AuthError(403, f"this token lacks the {scope} scope (it has {', '.join(self.scopes)})")
        return self

    def describe(self):
        return {
            "auth": "on" if self.auth else "off",
            "token": self.token_id if self.auth else None,
            "label": self.label or None,
            "person": self.person,
            "org": self.org,
            "team": self.team,
            "allowed_orgs": [self.org, *self.allowed_orgs] if self.auth else [],
            "allowed_teams": [self.team, *self.allowed_teams] if self.auth else [],
            "scopes": list(self.scopes),
            "identity": "from the token" if self.auth else "from the request body",
            "expires_at": self.expires_at,
            "resource": self.resource,
            "source": self.source if self.auth else None,
        }


def pin_identity(caller, body):
    """Fill person, org and team from the token, or refuse a body that names someone else.

    person must be the token's (or absent). org and team default to the
    token's, and may be any value the token allows. With auth off, the body is
    returned as it is.
    """
    if not caller.auth or not isinstance(body, dict):
        return body
    person = body.get("person")
    if person not in (None, "") and person != caller.person:
        raise AuthError(403, f"this token writes as {caller.person}, not {person!r}", code="identity")
    chosen = {}
    for field, own, allowed in (
        ("org", caller.org, caller.allowed_orgs),
        ("team", caller.team, caller.allowed_teams),
    ):
        value = body.get(field)
        if value in (None, ""):
            value = own
        if value != own and value not in allowed:
            listed = ", ".join([own, *allowed])
            raise AuthError(403, f"this token can't write {field} {value!r} (allowed: {listed})", code="identity")
        chosen[field] = value
    return {**body, "person": caller.person, **chosen}

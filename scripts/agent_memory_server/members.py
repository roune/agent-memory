"""Members, roles and the sign-in rules (docs/sso-plan.md, S2a). Standard library only.

A person who signs in with the organization's provider becomes a member: a
person name, an email, a role, a team, and the other teams they may write as.
The provider's (iss, sub) is bound to the member at their first sign-in, so a
later sign-in with the same sub is the same person even after an email change.

Roles and what they may do with memories:

  reader  read
  member  read, write
  admin   read, write   (and, from A1, the panel's members, tokens and clients)
  owner   read, write   (and every page of the panel)

No role gives the admin scope: a token from sign-in never carries it. The
first owner, added on the host with `owner add`, can be demoted or removed
only on the host, and is exempt from group mappings.

The sign-in settings live in signin_setting, one row per name, with the
defaults in DEFAULTS. Until an owner changes them, nobody but the invited
owners gets in.

Tokens from sign-in (source signin, setup or oauth, and their children) take
the member's current role and team at every request (live_caller), so a
demotion or a team change reaches tokens already issued.
"""

import json
import re
from dataclasses import dataclass, replace
from datetime import timedelta

from store_core import utc_now

from agent_memory_server import auth, browser_session

ROLES = ("reader", "member", "admin", "owner")
ROLE_SCOPES = {
    "reader": ("read",),
    "member": ("read", "write"),
    "admin": ("read", "write"),
    "owner": ("read", "write"),
}
ROLE_RANK = {role: rank for rank, role in enumerate(ROLES)}
# Tokens bound to a membership: they follow the member's role and team, and
# stop when the member is removed. panel: one an admin made for a member.
SIGNIN_SOURCES = ("signin", "setup", "oauth", "panel")
STATUSES = ("invited", "active", "removed")
GOOGLE_ISSUER = "https://accounts.google.com"
DOMAIN = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}")
# The audit log keeps a year.
AUDIT_FOR = timedelta(days=365)
# A person name made from a claim: one path segment, short, no spaces.
_NAME = re.compile(r"[A-Za-z0-9._@+-]{1,64}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS member (
  person TEXT PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,
  role TEXT NOT NULL,
  team TEXT NOT NULL,
  other_teams TEXT NOT NULL DEFAULT '[]',
  first_owner INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,
  provisioning TEXT NOT NULL,
  created_at TEXT NOT NULL,
  last_signin_at TEXT
);
CREATE TABLE IF NOT EXISTS signin_identity (
  iss TEXT NOT NULL,
  sub TEXT NOT NULL,
  person TEXT NOT NULL,
  bound_at TEXT NOT NULL,
  retired_at TEXT,
  PRIMARY KEY (iss, sub)
);
CREATE UNIQUE INDEX IF NOT EXISTS signin_identity_person ON signin_identity (person) WHERE retired_at IS NULL;
CREATE TABLE IF NOT EXISTS signin_setting (
  name TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  target TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS audit_at ON audit (at);
"""

DEFAULTS = {
    "org": "",
    "provisioning": "invite",
    "domains": [],
    "default_role": "member",
    "default_team": "",
    "groups_claim": "",
    "group_mappings": [],
    "person_name": "email-local",
    "default_lifetime": "30d",
    "mcp_clients": "any",
    "registration": "off",
}


class Refused(Exception):
    """A sign-in the rules don't let in. reason is a short code for the audit log."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class Member:
    person: str
    email: str
    role: str
    team: str
    other_teams: tuple = ()
    first_owner: bool = False
    status: str = "invited"
    provisioning: str = "invited"
    created_at: str = ""
    last_signin_at: str | None = None

    @property
    def scopes(self):
        return ROLE_SCOPES[self.role]

    @classmethod
    def from_row(cls, row):
        return cls(
            person=row["person"],
            email=row["email"],
            role=row["role"],
            team=row["team"],
            other_teams=tuple(json.loads(row["other_teams"])),
            first_owner=bool(row["first_owner"]),
            status=row["status"],
            provisioning=row["provisioning"],
            created_at=row["created_at"],
            last_signin_at=row["last_signin_at"],
        )


def clean_email(value):
    email = (value or "").strip().lower() if isinstance(value, str) else ""
    if email.count("@") != 1 or not email.split("@")[0] or "." not in email.split("@")[1]:
        raise ValueError(f"not an email address: {value!r}")
    return email


def check_person(value):
    """A person name for a member: one path segment, at most 64 of A-Z a-z 0-9 . _ @ + -."""
    if not isinstance(value, str) or not _NAME.fullmatch(value) or value in (".", ".."):
        raise ValueError(f"a person name is 1 to 64 of A-Z a-z 0-9 . _ @ + -, not {value!r}")
    return value


def check_role(value):
    if value not in ROLES:
        raise ValueError(f"a role is one of {', '.join(ROLES)}, not {value!r}")
    return value


def _check_team(value):
    if not isinstance(value, str) or not value.strip() or "," in value:
        raise ValueError(f"a team is one non-empty name, not {value!r}")
    return value.strip()


def verified(value):
    """email_verified as providers send it: true, or the string "true"."""
    return value is True or (isinstance(value, str) and value.lower() == "true")


# Storage. Each function takes the ServerStore; writes go through its transactions.


def _member(connection, where, value):
    row = connection.execute(f"SELECT * FROM member WHERE {where} = ?", (value,)).fetchone()
    return None if row is None else Member.from_row(row)


def _save(connection, member):
    connection.execute(
        """
        INSERT INTO member (person, email, role, team, other_teams, first_owner, status, provisioning,
                            created_at, last_signin_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(person) DO UPDATE SET
          email=excluded.email, role=excluded.role, team=excluded.team, other_teams=excluded.other_teams,
          first_owner=excluded.first_owner, status=excluded.status, provisioning=excluded.provisioning,
          last_signin_at=excluded.last_signin_at
        """,
        (
            member.person,
            member.email,
            member.role,
            member.team,
            json.dumps(list(member.other_teams)),
            int(member.first_owner),
            member.status,
            member.provisioning,
            member.created_at,
            member.last_signin_at,
        ),
    )


def _settings(connection):
    found = dict(DEFAULTS)
    for row in connection.execute("SELECT name, value FROM signin_setting"):
        if row["name"] in DEFAULTS:
            found[row["name"]] = json.loads(row["value"])
    return found


def _set(connection, name, value):
    connection.execute(
        "INSERT INTO signin_setting (name, value) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
        (name, json.dumps(value)),
    )


def add_audit(connection, actor, action, target="", detail=None):
    now = utc_now()
    connection.execute("DELETE FROM audit WHERE at < ?", (auth.stamp(auth.parse_time(now) - AUDIT_FOR),))
    connection.execute(
        "INSERT INTO audit (at, actor, action, target, detail) VALUES (?, ?, ?, ?, ?)",
        (now, actor or "", action, target or "", json.dumps(detail or {}, sort_keys=True)),
    )


def _read(store, work, empty):
    connection = store._open_existing()
    if connection is None:
        return empty
    try:
        return work(connection)
    finally:
        connection.close()


def settings(store):
    """Every sign-in setting, with the defaults filled in."""
    return _read(store, _settings, dict(DEFAULTS))


def set_setting(store, name, value, actor="host"):
    """Change one sign-in setting, after checking it. Recorded in the audit log."""
    value = check_setting(name, value)

    def work(connection):
        before = _settings(connection)[name]
        _set(connection, name, value)
        add_audit(connection, actor, "setting_changed", name, {"from": before, "to": value})

    store._transaction(work, "could not change the setting")
    return value


def check_setting(name, value):
    """A setting's value, checked; ValueError names what's wrong."""
    if name not in DEFAULTS:
        raise ValueError(f"unknown sign-in setting {name!r}")
    if name == "provisioning" and value not in ("invite", "automatic"):
        raise ValueError("provisioning is invite or automatic")
    if name == "domains":
        if not isinstance(value, list) or not all(isinstance(item, str) and DOMAIN.fullmatch(item.strip().lower()) for item in value):
            raise ValueError("domains is a list of domain names, such as acme.com")
        return sorted({item.strip().lower() for item in value})
    if name == "default_role":
        check_role(value)
    if name == "default_team" and value:
        _check_team(value)
    if name == "group_mappings":
        if not isinstance(value, list):
            raise ValueError("group_mappings is a list of {group, role, team}")
        for mapping in value:
            if not isinstance(mapping, dict) or not isinstance(mapping.get("group"), str) or not mapping["group"]:
                raise ValueError("each group mapping names a group")
            if set(mapping) - {"group", "role", "team"}:
                raise ValueError("a group mapping has only group, role and team")
            if mapping.get("role") is not None:
                check_role(mapping["role"])
            if mapping.get("team") is not None:
                _check_team(mapping["team"])
    if name == "person_name" and value not in ("email-local", "email") and not (
        isinstance(value, str) and value.startswith("claim:") and len(value) > len("claim:")
    ):
        raise ValueError("person_name is email-local, email, or claim:<name>")
    if name == "default_lifetime":
        auth.parse_lifetime(value)
    if name == "mcp_clients" and value not in ("any", "allowed"):
        raise ValueError("mcp_clients is any or allowed")
    if name == "registration" and value not in ("off", "on"):
        raise ValueError("registration is off or on")
    if name in ("org", "groups_claim") and not isinstance(value, str):
        raise ValueError(f"{name} is text")
    return value


def member_by_person(store, person):
    return _read(store, lambda connection: _member(connection, "person", person), None)


def member_by_identity(store, issuer, sub):
    """(Member or None, why) for the provider account a sign-in bound; why is "unbound", "retired" or ""."""

    def work(connection):
        bound = connection.execute(
            "SELECT person, retired_at FROM signin_identity WHERE iss = ? AND sub = ?", (issuer, sub)
        ).fetchone()
        if bound is None:
            return None, "unbound"
        if bound["retired_at"] is not None:
            return None, "retired"
        return _member(connection, "person", bound["person"]), ""

    return _read(store, work, (None, "unbound"))


def member_by_email(store, email):
    return _read(store, lambda connection: _member(connection, "email", clean_email(email)), None)


def list_members(store):
    return _read(
        store,
        lambda connection: [
            Member.from_row(row) for row in connection.execute("SELECT * FROM member ORDER BY person")
        ],
        [],
    )


def audit_log(store, limit=200, action=None, actor=None, target=None):
    """The newest audit entries first; action, actor and target filter on an exact value."""
    where, values = [], []
    for column, value in (("action", action), ("actor", actor), ("target", target)):
        if value:
            where.append(f"{column} = ?")
            values.append(value)
    sql = "SELECT * FROM audit" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return _read(
        store,
        lambda connection: [{**dict(row), "detail": json.loads(row["detail"])} for row in connection.execute(sql, values)],
        [],
    )


def token_counts(store):
    """{person: how many active, unexpired tokens they hold}."""
    return _read(
        store,
        lambda connection: {
            row["person"]: row["n"]
            for row in connection.execute(
                """
                SELECT person, count(*) AS n FROM token
                WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?) GROUP BY person
                """,
                (utc_now(),),
            )
        },
        {},
    )


def record(store, actor, action, target="", detail=None):
    """Add one entry to the audit log."""
    store._transaction(lambda connection: add_audit(connection, actor, action, target, detail), "could not write the audit log")


def _has_manual_tokens(connection, person):
    return (
        connection.execute(
            "SELECT 1 FROM token WHERE lower(person) = lower(?) AND source = 'manual' AND revoked_at IS NULL LIMIT 1",
            (person,),
        ).fetchone()
        is not None
    )


def invite(store, email, person, role, team, actor="host", provisioning="invited"):
    """Put an email on the members list under a person name, role and team. Returns the Member.

    The name may already have hand-made tokens: inviting an email under that
    name is how an admin links them. A name or email that belongs to another
    member is refused, but for the email of a removed member: an email that
    passed to someone else. That member keeps their name, with the email
    <name>@removed.invalid. The first owner's role is changed only on the host.
    """
    email = clean_email(email)
    if email.endswith(".invalid"):
        raise ValueError(f"{email} can't be invited: .invalid addresses are kept for removed members")
    person = check_person(person)
    role = check_role(role)
    team = _check_team(team)

    def work(connection):
        by_email = _member(connection, "email", email)
        by_person = _member(connection, "person", person)
        if by_person is not None and by_person.email != email:
            raise ValueError(f"the name {person} already belongs to {by_person.email}")
        if by_person is not None and by_person.first_owner and role != by_person.role:
            raise ValueError("only the host demotes the first owner: agent-memory-server owner remove")
        if by_email is not None and by_email.person != person:
            if by_email.status != "removed":
                raise ValueError(f"{email} is already the member {by_email.person}")
            released = f"{by_email.person}@removed.invalid"
            _save(connection, replace(by_email, email=released))
            add_audit(connection, actor, "member_email_released", by_email.person, {"email": email, "to": person})
        existing = by_person
        member = Member(
            person=person,
            email=email,
            role=role,
            team=team,
            other_teams=existing.other_teams if existing else (),
            first_owner=existing.first_owner if existing else False,
            status="invited" if existing is None or existing.status == "removed" else existing.status,
            provisioning=existing.provisioning if existing else provisioning,
            created_at=existing.created_at if existing else utc_now(),
            last_signin_at=existing.last_signin_at if existing else None,
        )
        _save(connection, member)
        add_audit(connection, actor, "member_invited", person, {"email": email, "role": role, "team": team})
        return member

    return store._transaction(work, "could not invite the member")


def add_owner(store, email, person, org, team, actor="host"):
    """`owner add`: invite this person as an owner. The first owner the server has becomes the first owner.

    The first call sets the server's org, and the default team when none is
    set. A later call must name the same org.
    """
    email = clean_email(email)
    person = check_person(person)
    team = _check_team(team)
    if not isinstance(org, str) or not org.strip() or "," in org:
        raise ValueError("--org needs one name")
    org = org.strip()

    def work(connection):
        current = _settings(connection)
        if current["org"] and current["org"] != org:
            raise ValueError(f"this server's org is {current['org']}, not {org}")
        if not current["org"]:
            _set(connection, "org", org)
        if not current["default_team"]:
            _set(connection, "default_team", team)
        by_email = _member(connection, "email", email)
        by_person = _member(connection, "person", person)
        if by_email is not None and by_email.person != person:
            raise ValueError(f"{email} is already the member {by_email.person}")
        if by_person is not None and by_person.email != email:
            raise ValueError(f"the name {person} already belongs to {by_person.email}")
        has_first = connection.execute("SELECT 1 FROM member WHERE first_owner = 1").fetchone() is not None
        existing = by_person
        member = Member(
            person=person,
            email=email,
            role="owner",
            team=team,
            other_teams=existing.other_teams if existing else (),
            first_owner=(existing.first_owner if existing else False) or not has_first,
            status="invited" if existing is None or existing.status == "removed" else existing.status,
            provisioning=existing.provisioning if existing else "host",
            created_at=existing.created_at if existing else utc_now(),
            last_signin_at=existing.last_signin_at if existing else None,
        )
        _save(connection, member)
        add_audit(connection, actor, "owner_added", person, {"email": email, "first_owner": member.first_owner})
        return member

    return store._transaction(work, "could not add the owner")


def remove_owner(store, email, actor="host"):
    """`owner remove`: make an owner a member. The first owner stops being the first owner. Returns the Member or None."""
    email = clean_email(email)

    def work(connection):
        member = _member(connection, "email", email)
        if member is None or member.role != "owner":
            return None
        demoted = replace(member, role="member", first_owner=False)
        _save(connection, demoted)
        add_audit(connection, actor, "owner_removed", member.person, {"email": email})
        return demoted

    return store._transaction(work, "could not remove the owner")


def rebind(store, email, actor="host"):
    """Retire a member's provider binding, so their next verified sign-in with this email binds the new sub.

    For the same person only: a provider account deleted and created again
    has a new sub. The retired sub is refused from then on, unless
    undo_rebind brings it back. Returns (Member, how many bindings were
    retired), or (None, 0) when no member has this email.
    """
    email = clean_email(email)

    def work(connection):
        member = _member(connection, "email", email)
        if member is None:
            return None, 0
        dropped = connection.execute(
            "UPDATE signin_identity SET retired_at = ? WHERE person = ? AND retired_at IS NULL", (utc_now(), member.person)
        ).rowcount
        add_audit(connection, actor, "member_rebound", member.person, {"email": email, "dropped": dropped})
        return member, dropped

    return store._transaction(work, "could not rebind the member")


def undo_rebind(store, email, actor="host"):
    """Bring back a member's most recently retired binding, after a rebind by mistake. Returns the Member.

    Only while no new account has bound: once one has, rebind again instead.
    ValueError says why it can't.
    """
    email = clean_email(email)

    def work(connection):
        member = _member(connection, "email", email)
        if member is None:
            raise ValueError(f"no member has the email {email}")
        live = "SELECT 1 FROM signin_identity WHERE person = ? AND retired_at IS NULL"
        if connection.execute(live, (member.person,)).fetchone():
            raise ValueError(f"{member.person} is bound to a live account; there is no rebind to undo")
        last = connection.execute(
            "SELECT iss, sub FROM signin_identity WHERE person = ? AND retired_at IS NOT NULL ORDER BY retired_at DESC LIMIT 1",
            (member.person,),
        ).fetchone()
        if last is None:
            raise ValueError(f"{member.person} has no retired binding")
        connection.execute("UPDATE signin_identity SET retired_at = NULL WHERE iss = ? AND sub = ?", (last["iss"], last["sub"]))
        add_audit(connection, actor, "member_rebind_undone", member.person, {"email": email})
        return member

    return store._transaction(work, "could not undo the rebind")


def change(store, person, role=None, team=None, actor="host"):
    """Change a member's role, team, or both. Returns the Member. Audited when something changed."""
    role = check_role(role) if role else None
    team = _check_team(team) if team else None

    def work(connection):
        member = _member(connection, "person", person)
        if member is None:
            raise ValueError(f"no member is called {person}")
        if member.first_owner and role and role != member.role:
            raise ValueError("only the host demotes the first owner: agent-memory-server owner remove")
        updated = replace(member, role=role or member.role, team=team or member.team)
        updated = replace(updated, other_teams=tuple(t for t in updated.other_teams if t != updated.team))
        if updated == member:
            return member
        _save(connection, updated)
        add_audit(
            connection,
            actor,
            "member_changed",
            person,
            {"from": {"role": member.role, "team": member.team}, "to": {"role": updated.role, "team": updated.team}},
        )
        return updated

    return store._transaction(work, "could not change the member")


def _sign_out(store, connection, person):
    from agent_memory_server import grants  # grants records its audit through this module

    # A code not yet exchanged would otherwise give a token after the sign-out.
    connection.execute("DELETE FROM oauth_code WHERE person = ? AND used_at IS NULL", (person,))
    ids = [
        row["id"]
        for row in connection.execute("SELECT id FROM token WHERE person = ? AND revoked_at IS NULL", (person,))
    ]
    grants.end_refresh_of_person(connection, person)
    return store._revoke_ids(connection, ids, utc_now()), browser_session.end_person(connection, person)


def sign_out_everywhere(store, person, actor="host"):
    """Revoke every token and end every browser session of a member, who stays a member. Returns (tokens, sessions)."""

    def work(connection):
        if _member(connection, "person", person) is None:
            raise ValueError(f"no member is called {person}")
        tokens, sessions = _sign_out(store, connection, person)
        add_audit(connection, actor, "signed_out_everywhere", person, {"tokens": tokens, "sessions": sessions})
        return tokens, sessions

    return store._transaction(work, "could not sign the member out")


def remove(store, person, actor="host"):
    """Remove a member: revoke their tokens, end their sessions, withdraw their MCP client grants,
    and refuse their sign-in until invited again."""
    from agent_memory_server import grants  # grants records its audit through this module

    def work(connection):
        member = _member(connection, "person", person)
        if member is None:
            raise ValueError(f"no member is called {person}")
        tokens, sessions = _sign_out(store, connection, person)
        withdrawn = grants.withdraw_person(connection, person, actor)
        _save(connection, replace(member, status="removed"))
        add_audit(
            connection, actor, "member_removed", person, {"tokens": tokens, "sessions": sessions, "grants": withdrawn}
        )
        return replace(member, status="removed")

    return store._transaction(work, "could not remove the member")


def _person_name(claims, rule, email):
    if rule == "email":
        value = email
    elif rule.startswith("claim:"):
        value = claims.get(rule[len("claim:"):])
    else:
        value = email.split("@")[0]
    try:
        return check_person(value)
    except ValueError:
        raise Refused("bad_name", f"the person name {value!r} can't be used; an admin can invite you under another name") from None


def _domain_ok(claims, email, issuer, domains):
    if not domains:
        return True
    if issuer == GOOGLE_ISSUER:
        # An email suffix alone doesn't prove a Workspace account: hd does.
        return isinstance(claims.get("hd"), str) and claims["hd"].lower() in domains
    return email.split("@")[1] in domains


def _groups(claims, claim):
    value = claims.get(claim)
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []


def _mapped(claims, current, member):
    """(role, team, other_teams) from the group mappings, or None when mappings are off."""
    claim, mappings = current["groups_claim"], current["group_mappings"]
    if not claim or not mappings:
        return None
    groups = set(_groups(claims, claim))
    matched = [mapping for mapping in mappings if mapping["group"] in groups]
    if not matched:
        if member is not None and member.first_owner:
            return member.role, member.team, member.other_teams
        raise Refused("no_group", "none of your groups is mapped to this server; ask an admin")
    roles = [mapping["role"] for mapping in matched if mapping.get("role")]
    # No group names a role: keep the one they have, as for the team below.
    # A newcomer's is the default role.
    role = max(roles, key=ROLE_RANK.get) if roles else (member.role if member is not None else current["default_role"])
    teams = []
    for mapping in matched:
        if mapping.get("team") and mapping["team"] not in teams:
            teams.append(mapping["team"])
    if member is not None and member.first_owner:
        role = member.role
    if not teams:
        # No group names a team: keep the one they have. The teams they may
        # also write as come from groups, so none.
        return role, member.team if member is not None else current["default_team"], ()
    return role, teams[0], tuple(teams[1:])


def admit(store, claims, issuer):
    """Let a verified sign-in in, as a Member, or raise Refused. Every outcome goes to the audit log.

    claims come from an ID token oidc.Provider already checked: signature,
    issuer, audience, times and nonce. This applies the rest of the plan's
    "At every sign-in" list: email_verified, the domain, membership, the
    person name, and the role.
    """
    email = ""
    try:
        if not verified(claims.get("email_verified")):
            raise Refused("unverified", "your provider hasn't verified your email address")
        try:
            email = clean_email(claims.get("email"))
        except ValueError:
            raise Refused("no_email", "your provider sent no email address") from None
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub:
            raise Refused("no_sub", "your provider sent no subject (sub)")
        member = store._transaction(lambda connection: _admit(connection, claims, issuer, email, sub), "could not sign in")
    except Refused as refused:
        record(store, email or str(claims.get("sub") or ""), "signin_refused", refused.reason, {"message": str(refused)})
        raise
    return member


def _admit(connection, claims, issuer, email, sub):
    current = _settings(connection)
    bound = connection.execute(
        "SELECT person, retired_at FROM signin_identity WHERE iss = ? AND sub = ?", (issuer, sub)
    ).fetchone()
    if bound is not None and bound["retired_at"] is not None:
        raise Refused("retired", "this provider account was replaced by another; sign in with the new one")
    new_binding = bound is None
    if bound is not None:
        member = _member(connection, "person", bound["person"])
        if member is None:
            raise Refused("unknown", "this account is bound to no member; ask an admin")
    else:
        member = _member(connection, "email", email)
        if member is not None and member.status == "removed":
            raise Refused("removed", "you were removed from this server; an admin can invite you again")
        if member is not None:
            other = connection.execute(
                "SELECT 1 FROM signin_identity WHERE person = ? AND retired_at IS NULL", (member.person,)
            ).fetchone()
            if other is not None:
                raise Refused(
                    "rebind",
                    f"{email} is bound to another account at your provider; an admin must rebind it "
                    "(agent-memory-server member rebind --email)",
                )
    if member is not None and member.status == "removed":
        raise Refused("removed", "you were removed from this server; an admin can invite you again")
    # The first owner is exempt, so a change of domains can't lock every owner out.
    if not (member is not None and member.first_owner) and not _domain_ok(claims, email, issuer, current["domains"]):
        raise Refused("domain", "your account's domain isn't allowed on this server")
    if member is None:
        if current["provisioning"] != "automatic":
            raise Refused("not_invited", f"{email} isn't invited to this server; ask an admin")
        if not current["domains"]:
            raise Refused("no_domains", "automatic sign-in needs a list of domains; ask an owner")
        if not current["org"]:
            raise Refused("no_org", "this server has no owner yet; run agent-memory-server owner add")
        person = _person_name(claims, current["person_name"], email)
        if connection.execute("SELECT 1 FROM member WHERE lower(person) = lower(?)", (person,)).fetchone():
            raise Refused(
                "name_taken", f"the name {person} belongs to another member; an admin can invite you under another name"
            )
        if _has_manual_tokens(connection, person):
            raise Refused(
                "name_has_tokens",
                f"the name {person} already has hand-made tokens; an admin must invite {email} under that name",
            )
        member = Member(
            person=person,
            email=email,
            role=current["default_role"],
            team=current["default_team"],
            status="invited",
            provisioning="joined",
            created_at=utc_now(),
        )
        if not member.team:
            raise Refused("no_team", "this server has no default team; ask an owner")
    mapped = _mapped(claims, current, member)
    if mapped is not None:
        role, team, other_teams = mapped
        member = replace(member, role=role, team=team, other_teams=tuple(t for t in other_teams if t != team))
    if member.email != email:
        holder = _member(connection, "email", email)
        if holder is None:
            member = replace(member, email=email)
    member = replace(member, status="active", last_signin_at=utc_now())
    _save(connection, member)
    if new_binding:
        connection.execute(
            "INSERT INTO signin_identity (iss, sub, person, bound_at) VALUES (?, ?, ?, ?)",
            (issuer, sub, member.person, utc_now()),
        )
    add_audit(connection, email, "signin", member.person, {"role": member.role, "team": member.team, "bound": new_binding})
    return member


def signin_bound(row):
    """Whether a token row came from sign-in, directly or as a child of such a token."""
    source = row.get("source")
    return source in SIGNIN_SOURCES or (source == "child" and row.get("parent_source") in SIGNIN_SOURCES)


def live_caller(caller, row):
    """A sign-in token's Caller with its member's current role and team. Others are returned as they are.

    Scopes are the token's own, narrowed to what the member's role allows
    now; a member who is no longer active gets 401.
    """
    if not signin_bound(row):
        return caller
    if row.get("member_status") != "active" or row.get("member_role") not in ROLE_SCOPES:
        raise auth.AuthError(401, "this person is not an active member of this server", code="removed")
    allowed = ROLE_SCOPES[row["member_role"]]
    return replace(
        caller,
        scopes=tuple(scope for scope in caller.scopes if scope in allowed),
        team=row["member_team"],
        allowed_orgs=(),
        allowed_teams=tuple(json.loads(row["member_other_teams"] or "[]")),
    )

"""agent-memory-server owner | member: the host's commands for sign-in (docs/sso-plan.md, S2a).

  owner add --email E --person P --org O --team T
                  make E an owner, under the person name P. The first owner
                  a server has is its first owner, and sets its org (every
                  member writes as it) and its default team. That person's
                  first sign-in completes it.
  owner list      the owners
  owner remove --email E
                  make an owner a member; this is how a first owner is demoted
  member list     every member, with role, team and status
  member rebind --email E
                  for a member whose account at the provider was deleted and
                  created again: retire the old binding, so the next verified
                  sign-in with E binds the new account to the same person,
                  role, team and tokens. For the same person only.
  member rebind --undo --email E
                  bring the retired binding back, after a rebind by mistake,
                  while no new account has bound
  signin show     the sign-in settings, as the panel's Sign-in page has them
  signin set NAME VALUE
                  change one, as an owner does on that page: the way back in
                  when a setting keeps everyone out, such as a groups claim the
                  provider won't send. domains takes names separated by commas,
                  group_mappings JSON such as [{"group": "g", "team": "t"}];
                  an empty VALUE clears either.

They work without the provider, so a server whose sign-in is broken can still
be fixed. Run them next to the server:
docker compose exec server agent-memory-server owner add ...
"""

import json
import sys

from store_core import StoreError

from agent_memory_server import members


# The panel's settings, which an owner changes; org is set by the first owner.
SETTINGS = tuple(name for name in members.DEFAULTS if name != "org")


def _setting_value(name, text):
    """A setting's value from the command line."""
    if name == "domains":
        return text.replace(",", " ").split()
    if name == "group_mappings":
        if not text.strip():
            return []
        try:
            value = json.loads(text)
        except ValueError:
            raise ValueError('group_mappings is JSON, such as [{"group": "agent-memory-admins", "role": "admin"}]') from None
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise ValueError("group_mappings is a JSON list of objects with group, role and team")
        return value
    return text


def add_parsers(commands):
    owner = commands.add_parser("owner", help="add, list and remove the owners of a server with sign-in")
    actions = owner.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add", help="make this email an owner; the first one is the first owner")
    add.add_argument("--email", required=True)
    add.add_argument("--person", required=True, help="the name they write under")
    add.add_argument("--org", required=True, help="the server's org; every member writes as it")
    add.add_argument("--team", required=True)
    actions.add_parser("list", help="the owners")
    remove = actions.add_parser("remove", help="make an owner a member")
    remove.add_argument("--email", required=True)
    member = commands.add_parser("member", help="list members, and rebind a recreated provider account")
    actions = member.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="every member")
    rebind = actions.add_parser("rebind", help="let the next sign-in with this email bind a new provider account")
    rebind.add_argument("--email", required=True)
    rebind.add_argument("--undo", action="store_true", help="bring back the binding a rebind retired by mistake")
    signin = commands.add_parser("signin", help="show and change the sign-in settings, without the panel")
    actions = signin.add_subparsers(dest="action", required=True)
    actions.add_parser("show", help="every sign-in setting")
    change = actions.add_parser("set", help="change one sign-in setting")
    change.add_argument("name", choices=SETTINGS)
    change.add_argument("value")


def _line(member):
    teams = ",".join((member.team, *member.other_teams))
    flags = " first owner" if member.first_owner else ""
    last = f"signed in {member.last_signin_at}" if member.last_signin_at else "never signed in"
    return f"{member.person}  {member.email}  {member.role}{flags}  {teams}  {member.status}  {last}"


def run(store, args, out=print, err=sys.stderr):
    try:
        if args.command == "signin":
            if args.action == "set":
                value = members.set_setting(store, args.name, _setting_value(args.name, args.value))
                out(f"{args.name}: {json.dumps(value)}")
                return 0
            current = members.settings(store)
            for name in SETTINGS:
                out(f"{name}: {json.dumps(current[name])}")
            return 0
        if args.command == "owner" and args.action == "add":
            member = members.add_owner(store, args.email, args.person.strip(), args.org, args.team)
            first = ", the first owner" if member.first_owner else ""
            out(f"{member.email} is an owner, as {member.person}{first}; their first sign-in completes it")
            return 0
        if args.command == "owner" and args.action == "remove":
            member = members.remove_owner(store, args.email)
            if member is None:
                print(f"agent-memory-server: {args.email} is not an owner", file=err)
                return 1
            out(f"{member.email} ({member.person}) is a member now")
            return 0
        if args.action == "rebind" and args.undo:
            member = members.undo_rebind(store, args.email)
            out(f"{member.email} ({member.person}): bound again to the account the rebind retired")
            return 0
        if args.action == "rebind":
            member, retired = members.rebind(store, args.email)
            if member is None:
                print(f"agent-memory-server: no member has the email {args.email}", file=err)
                return 1
            old = "; the old one is refused from now on" if retired else ""
            out(f"{member.email} ({member.person}): the next verified sign-in with this email binds the new account{old}")
            return 0
        found = members.list_members(store)
        if args.command == "owner":
            found = [member for member in found if member.role == "owner"]
        if not found:
            out("no owners" if args.command == "owner" else "no members")
        for member in found:
            out(_line(member))
        return 0
    except (ValueError, StoreError) as error:
        print(f"agent-memory-server: {error}", file=err)
        return 1

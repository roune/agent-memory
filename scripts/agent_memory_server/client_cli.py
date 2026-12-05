"""agent-memory-server client: the host's commands for MCP clients (docs/sso-plan.md, S3b).

  client add --name N --redirect-uri U [--redirect-uri U2 ...] [--confidential] [--client-id ID]
                  register a client an editor connects with by a pre-set
                  client ID. --confidential gives it a secret, shown once.
                  It is allowed from the start.
  client list     every client: registered, registered by itself, or named
                  by a metadata document; its status and how many approved it
  client allow --client-id ID
                  let a client ask for consent when the sign-in setting
                  mcp_clients is "allowed" (a metadata document's address
                  may be allowed before it first asks)
  client block --client-id ID
                  refuse a client, and withdraw every grant it has, which
                  revokes its tokens and refresh tokens
  client remove --client-id ID
                  remove a registered client, withdrawing its grants

Run them next to the server:
docker compose exec server agent-memory-server client add ...
"""

import sys
from urllib.parse import urlsplit

from store_core import StoreError

from agent_memory_server import clients


def add_parsers(commands):
    client = commands.add_parser("client", help="register, list, allow, block and remove MCP clients")
    actions = client.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add", help="register a client with a pre-set client ID")
    add.add_argument("--name", required=True, help="the name people see on the consent page")
    add.add_argument("--redirect-uri", action="append", required=True, help="a redirect URI; repeat for more")
    add.add_argument("--confidential", action="store_true", help="give it a secret, shown once")
    add.add_argument("--client-id", help="the client ID the editor uses (default: a new amc_ ID)")
    actions.add_parser("list", help="every client")
    for name, words in (
        ("allow", "let this client ask for consent"),
        ("block", "refuse this client and revoke its tokens"),
        ("remove", "remove a registered client"),
    ):
        action = actions.add_parser(name, help=words)
        action.add_argument("--client-id", required=True)


def _line(row):
    status = row["status"] or "neither allowed nor blocked"
    secret = ", confidential" if row["secret_hash"] else ""
    used = f"used {row['last_used_at']}" if row["last_used_at"] else "never used"
    uris = " ".join(row["redirect_uris"])
    return f"{row['client_id']}  {row['kind']}{secret}  {row['name']!r}  {status}  {row['approvals']} approved  {used}  {uris}"


def run(store, args, out=print, err=sys.stderr, public_url=""):
    """public_url: the server's, so a redirect URI on it is refused."""
    try:
        if args.action == "add":
            own_host = urlsplit(public_url or "").hostname
            client_id, secret = clients.register(
                store, args.name, args.redirect_uri, args.confidential, args.client_id, own_host=own_host
            )
            out(f"registered {client_id}")
            if secret:
                out(f"its secret, shown once: {secret}")
            return 0
        if args.action == "allow":
            clients.set_status(store, args.client_id, "allowed")
            out(f"{args.client_id} is allowed")
            return 0
        if args.action == "block":
            withdrawn = clients.set_status(store, args.client_id, "blocked")
            out(f"{args.client_id} is blocked; {withdrawn} grant(s) withdrawn, and their tokens revoked")
            return 0
        if args.action == "remove":
            withdrawn = clients.remove(store, args.client_id)
            out(f"removed {args.client_id}; {withdrawn} grant(s) withdrawn, and their tokens revoked")
            return 0
        found = clients.list_clients(store)
        if not found:
            out("no clients")
        for row in found:
            out(_line(row))
        return 0
    except (ValueError, StoreError, clients.ClientError) as error:
        print(f"agent-memory-server: {error}", file=err)
        return 1

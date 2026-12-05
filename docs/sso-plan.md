# Sign-in plan (SSO)

Status: drafted on 4 December 2026 from Miguel's answers the same day. Changed after his review, and again after the independent review of this PR. Miguel approved it on 5 December 2026. This PR is the plan; the work is the PRs below. The plan (#55) and its eleven PRs (#60 to #66 and #72 to #75) are merged (5 December 2026), and v0.4.0 ships them.

Today an admin mints each person's token on the server host and sends it to them by a private channel ([deploy.md](deploy.md#tokens)). Tokens never expire. Every MCP client that isn't `agent-memory mcp` needs a token pasted into its config. Nobody can see who holds a token except on the host, with `token list`.

This plan covers four things:

- **Sign-in with the organization's own identity provider.** Google Workspace, Okta, or another OpenID Connect (OIDC) provider. A person signs in in the browser, and the server gives them their own token. Nobody hands tokens around.
- **An admin panel on the team server.** Members, roles, sign-in settings, tokens, MCP clients and an audit log, in the browser. Every person also gets an account page for their own tokens and apps.
- **Standard MCP authorization on `/mcp`.** Any MCP client (Claude Code, Cursor, VS Code, claude.ai, and others) can connect straight to a team server and sign in in the browser. `agent-memory mcp` keeps working as it does.
- **Okta's zero-touch flow** (Enterprise-Managed Authorization), as the last PR.

The model is Claude's own sign-in and admin settings. That means:

- browser sign-in from the CLI, with a code to paste when no browser can open;
- a long-lived token for CI;
- roles, and groups mapped to them;
- invite-only or automatic provisioning;
- a members page.

[What we take from Claude](#what-we-take-from-claude-and-what-we-dont) lists what carries over and what doesn't.

It ends in an ordered list of PRs, in the style of [multi-server-plan.md](multi-server-plan.md). Each PR can be reviewed on its own, and `python3 -m unittest discover -s scripts -p 'test_*.py'` and `scripts/test-server` pass at every commit.

This plan replaces one line of [server-plan.md](server-plan.md#out-of-this-plan): "OIDC or JWT auth" is no longer out.

## What stays locked

These come from [context.md](context.md) and the "Do not" list in `AGENTS.md`. This plan doesn't reopen them:

- **No write tool on MCP.** A token issued to an MCP client has the `read` scope only, whatever it asks for. Writes still go only through `/v1`, from Approve, `sync`, the git hooks and `migrate`.
- **No runtime dependencies for the CLI.** The package keeps `dependencies = []`. The CLI's sign-in uses `urllib`, `http.server`, `secrets`, `hashlib` and `webbrowser`. The CLI never checks a signature; only the server does.
- **No automatic retrieval.** Queries stay on demand.
- **Auth off on a laptop stays as it is.** Sign-in and the panel are for a server with auth on.
- **Qdrant and the default model.** Unchanged.
- **One PR per piece,** each with an independent review.

Three more, decided here:

- **Bring your own provider.** The code and the published image ship no client ID, no client secret, no default provider, and no hosted service of ours. Each deployment registers its own app with its own provider. The client secret is read from a file on the server host. It never reaches a laptop, a compose file, an environment variable or the panel.
- **The server issues the tokens.** The provider only proves who the person is. The server then issues its own `am_` token. Google can't do more than that: its access tokens are opaque and made out to Google's own APIs, so our server can't check them and they aren't for it. Issuing our own token works the same for every provider, and keeps scopes, read-only children and revoke as they are.
- **No token carries admin rights from sign-in.** Admins and owners act in the panel, through a browser session. A token from `login`, `setup-token` or an MCP client never has the `admin` scope, so a leaked one can't change members or settings. `migrate` keeps its hand-made admin token.

## Decisions

From Miguel's answers on 4 December 2026:

| Question | Decision |
| --- | --- |
| Model | **Like Claude's sign-in and admin settings.** See [What we take from Claude](#what-we-take-from-claude-and-what-we-dont). |
| Admin panel | **Yes,** on the team server, at `/admin`. Every signed-in person also gets `/account`. |
| Token lifetime | **Each person chooses, with no maximum.** `agent-memory login --lifetime 30d`, `setup-token` and the consent page offer the choice, `never` included. An owner sets only the default. |
| Hand-made tokens | **They stay.** `token create` keeps working next to sign-in, for `migrate`, CI and servers without a provider, and gains an optional `--expires`. An owner or admin can also create one in the panel. |
| MCP authorization on `/mcp` | **Yes, the full MCP 2026-07-28 shape:** protected resource metadata, client ID metadata documents, pre-registered clients, PKCE, resource indicators, and `iss` in the authorization response. People can use any MCP client they like. |
| Dynamic client registration | **Off by default.** An owner turns it on in the panel, for clients that have neither a metadata document nor a pre-registered client ID. |
| Consent | **Once per client.** A person approves an MCP client the first time it asks in a browser. Later requests from the same client, to the same redirect URI, in that browser, go through without the page. The person can withdraw it on their account page. |
| One path or two | **One.** The server is an OAuth 2.1 authorization server for itself. The CLI is one of its clients, built in; MCP clients are the others. |
| Providers | **Any OIDC provider with discovery that sends `email_verified`.** Google and Okta get step-by-step deploy docs. CI tests against a fake provider. |
| PR order | **MCP sign-in for the editors before the CLI's `login`.** |
| Okta zero-touch | **The last PR.** The MCP SDK implements the grant, for confidential pre-registered clients. |

## What was checked

Four read-only checks ran on 4 December 2026: the server's auth code, the pinned MCP SDK, the spec and the providers, and Claude's own sign-in and admin docs. Line numbers are on `main` at `7597cb7`.

### The server

- **One place checks every token.** `caller()` (`agent_memory_server/app.py:134`) runs for every `/v1` route but `/v1/health`, and for `/mcp`. A new kind of token is a change there.
- **Tokens never expire.** The `token` table (`store_core.py:113`) has `revoked_at` but no expiry. `token_for_secret` (`agent_memory_server/store.py:415`) treats a token as active while it and its parent aren't revoked. Children are one level deep, so that check is enough.
- **A person gets one top-level token,** unless `--same-person` says otherwise (`create_token`, `agent_memory_server/store.py:351`).
- **The `admin` scope is used once:** `POST /v1/admin/import`, which `migrate` calls (`app.py:282`).
- **Teams limit writes, not reads.** `allowed_teams` only limits which team a write is stamped with (`pin_identity`, `auth.py:171`). Every read token reads every memory on the server.
- **The browser rules block an OAuth token endpoint.** They refuse any `Origin` that isn't listed and any POST that isn't JSON (`BrowserRules`, `app.py:81`). OAuth's token and revoke endpoints take form-encoded POSTs (RFC 6749, RFC 7009), sometimes from browser-based clients. A consent page and the panel post forms from the server's own origin.
- **A 401 says only `WWW-Authenticate: Bearer`** (`app.py:324`). The MCP spec wants `resource_metadata=` on it.
- **`person` must be one path segment** (`memory_rules.py:60`) and becomes part of every document id, `<person>-<kind>-<session_id>`.
- **The schema is at version 3** (`store_core.py:135`). New columns need version 4. New tables don't: `SCHEMA` creates them.
- **The server has no HTML pages and no template engine.** `jinja2` isn't in `uv.lock`. The panel's pages are built in Python with every value escaped, so nothing new goes into the image.
- **The CLI writes its token files at mode 0600** (`_write_private`, `server_client.py:509`).

### The MCP SDK

The pinned `mcp==2.3.0` brings most of what the server needs, and the server replaces the parts that don't fit.

- **`pyjwt[crypto]`** is one of its dependencies (`uv.lock` holds 2.15.1). It checks RS256 and ES256 signatures against a provider's JWKS.
- **`mcp.server.auth`** has handlers for the authorization server metadata, authorize, token, dynamic registration and revoke, and the protected resource metadata route. Public clients (`token_endpoint_auth_method: none`) are supported. The token handler checks PKCE, S256 only.
- **What doesn't fit, and what the server does instead:**
  - **Redirect URIs match exactly.** A client registered on `127.0.0.1:5000` is refused on port 6000. The server overrides the check, so a loopback redirect may use any port.
  - **`resource`.** The token handler parses the token request's `resource`, then drops it for the code and refresh grants. Only the authorize request's resource, kept with the code, reaches the server's provider. So the server checks the token request's `resource` itself.
  - **Revoke.** The SDK's revoke request requires a `client_secret` field, which a public client doesn't send. The server has its own revoke handler.
  - **Client secrets.** The SDK compares a client's stored secret as is. The server stores secrets hashed and checks them with its own client authenticator.
  - **No client ID metadata documents.** It doesn't fetch them or advertise them. The server's provider fetches a document in `get_client` when a client ID is an https URL.
  - **No `iss` support flag.** Its metadata builder doesn't set `authorization_response_iss_parameter_supported`, and its error redirects leave `iss` out. The server builds its own metadata, and adds `iss` to every redirect, errors included.
- **The ID-JAG grant** (Enterprise-Managed Authorization) is in the token handler, behind `identity_assertion_enabled` and the provider's `exchange_identity_assertion`. It accepts only a confidential client, one with a stored secret. Its registration handler refuses the grant to a client that registers itself. So only a pre-registered, confidential client can use it.

### The spec and the providers

- **MCP authorization, 2026-07-28:**
  - Optional. HTTP transports SHOULD follow it. Stdio SHOULD NOT, and takes credentials from the environment, as `agent-memory mcp` already does from `read-tokens.json`.
  - The server MUST serve RFC 9728 protected resource metadata naming its authorization servers, MUST check that a token was issued for it, and MUST NOT accept a token issued for anything else.
  - Clients register in this order: pre-registered, client ID metadata document, dynamic registration (deprecated in this revision, kept at least twelve months), or ask the person.
  - Clients send the RFC 8707 `resource` in both the authorize and the token request.
  - New: RFC 9207 `iss` in the authorization response. The server SHOULD include it and, when it does, advertise it.
  - Enterprise-Managed Authorization is a stable extension at the same revision. It also allows metadata-document clients that authenticate with `private_key_jwt`, which the SDK doesn't support.
- **[The MCP security best practices](https://modelcontextprotocol.io/docs/2026-07-28/tutorials/security/security_best_practices.md)** cover a server like this one: it uses one client ID at a third-party provider for every MCP client.
  - It MUST keep a per-user registry of approved client IDs, and check it before starting the provider's sign-in.
  - The consent page MUST name the client and show the scopes and the redirect URI. It MUST protect against cross-site request forgery and framing.
  - `state` is set only after consent, just before the redirect to the provider. It is checked against a cookie or a cookie-based session, used once, and kept at most about ten minutes.
- **Google:** OIDC discovery; ID tokens are RS256 JWTs with `email_verified`, and `hd` for a Workspace domain. Access tokens are opaque, with no `resource`. No dynamic registration or metadata documents. No groups in tokens.
- **Okta:** OIDC discovery; a groups claim can go in the ID token. Cross App Access is Okta's name for the ID-JAG flow. Sources in late 2026 describe it as early access, so whether an organization's Okta has it must be checked there.
- **Keycloak and Auth0:** standard OIDC, with `email_verified` and a groups or roles claim. Nothing in the code is specific to a provider.
- **Entra ID** doesn't send `email_verified` by default, as far as the review of this plan found. Microsoft offers another claim, and advises against authorizing on email claims. Entra ID needs a rule of its own, so it is [out of this plan](#out-of-this-plan).
- **Editors:**
  - Claude Code signs in to an HTTP MCP server in the browser, and takes `--client-id` and `--callback-port`. With a pre-registered client, the client ID comes from the panel.
  - Two Claude Code issues report a pre-set client ID being ignored (anthropics/claude-code#68853) and a metadata-document redirect mismatch (anthropics/claude-code#37747). Neither was checked here.
  - Cursor, VS Code and Codex weren't checked.
  - With dynamic registration off by default, a client with neither a metadata document nor a pre-set client ID can't connect until an owner turns it on. PR E records which clients need it.

### Claude's sign-in and admin settings

From [Claude Code's authentication page](https://code.claude.com/docs/en/authentication), [role-based permissions](https://support.claude.com/en/articles/13930458-set-up-role-based-permissions-on-enterprise-plans) and [JIT or SCIM provisioning](https://support.claude.com/en/articles/13133195-set-up-jit-or-scim-provisioning):

- **Signing in from the CLI.** Claude Code opens a browser to sign in. If the browser doesn't open, the person copies the URL; if the browser shows a code instead of going back to the terminal, they paste it at the terminal's prompt. `/logout` signs out.
- **A sign-in has an end date.** `claude auth status` shows it, using Claude Code doesn't extend it, and a warning at start-up says a few days ahead that it's ending. After the end, requests fail and the message says to log in again.
- **A long-lived token for CI.** `claude setup-token` signs in in the browser and prints a one-year token, which it doesn't save. CI sets it as an environment variable.
- **Where it's kept.** The macOS Keychain, or a file at mode 0600.
- **Roles.** Primary Owner, Owner, Admin and User, plus custom roles on Enterprise. Owners have full access. A custom role's admin rights are set per area (identity and access, user management, and others), each as no access, view or manage.
- **Groups.** IdP groups can map to roles.
- **Provisioning:**
  - Invite only, the default: people are added and removed by hand.
  - JIT: anyone the provider lets in joins at first sign-in, with the User role. JIT never removes anyone; someone unassigned in the provider can't sign in but stays a member until an admin removes them.
  - SCIM, on Enterprise: the provider adds and removes people.
  - Under JIT, someone removed only in Claude comes back at their next sign-in.
- **Members page.** Filters by role and group, CSV export, and a role change for several people at once.

## What we take from Claude, and what we don't

| From Claude | Here |
| --- | --- |
| Browser sign-in from the CLI, a code to paste when there's no browser | `agent-memory login`, and `login --no-browser` for the code |
| A page in the browser to approve the CLI | A confirmation page at every `login` and `setup-token` |
| An end date on a sign-in, a warning a few days before | The same, in `review`, `sync` and `server list`. The person picks the length; Claude fixes it |
| `claude setup-token` for CI | `agent-memory setup-token`, which prints a one-year token by default and saves nothing |
| `/logout` | `agent-memory logout` |
| Primary Owner, Owner, Admin, User | First owner, Owner, Admin, Member, plus Reader, for people who may only read |
| Invite only by default, or JIT | The same two |
| IdP groups mapped to roles | Groups mapped to a role and a team |
| Members page | Members page in `/admin` |
| Removing someone under JIT lets them back at the next sign-in | **Different:** removing someone revokes every token and session at once, and they stay out until invited again |
| Domain verification by DNS | **Not needed.** A self-hosted server trusts its owner's domain list. |
| SSO through a broker (WorkOS) | **Not taken.** Each server talks to its own provider. |
| SCIM | **Not in this plan.** See [Out of this plan](#out-of-this-plan). |
| Custom roles | **Not in this plan.** Fixed roles cover read, write and the panel. |
| The macOS Keychain | **Not in this plan.** The CLI keeps its 0600 files. |

## Target shape

### Where tokens come from

| Source | Who starts it | Scopes | Lifetime | Accepted on |
| --- | --- | --- | --- | --- |
| `token create` on the host | an admin, on the host | any | none, or `--expires` | `/v1` and `/mcp` |
| Create token in the panel | an owner for anyone; an admin for Members and Readers | within that person's role | none, or a chosen end | `/v1` and `/mcp` |
| `agent-memory login` | the person, after sign-in | from their role, now | the person's choice, else the panel's default | `/v1` and `/mcp` |
| `agent-memory setup-token` | the person, after sign-in | `read`, and `write` with `--write` when their role has it | the person's choice, one year by default | `/v1` and `/mcp` |
| A read-only child (`connect --editor`) | the CLI, from its own token | `read` | until its parent ends | `/v1` and `/mcp` |
| An MCP client | the person, after sign-in and, the first time, consent | `read` | an access token of one hour, refreshed until the lifetime chosen at consent | `/mcp` only |
| Okta zero-touch | Okta's policy | `read` | one hour, no refresh | `/mcp` only |

"From their role, now": for every token that came from sign-in, `caller()` reads the member's current role and team. A demotion or a team change applies to tokens already issued, at their next request.

Sign-in tokens skip the one-top-level-token guard in `create_token`. The `(iss, sub)` binding already proves the person, and one person can hold a CLI token, setup tokens and MCP client tokens at once.

### Signing in from the CLI

```mermaid
sequenceDiagram
  autonumber
  participant C as agent-memory login
  participant B as Browser
  participant S as agent-memory server
  participant P as Google or Okta
  C->>C: PKCE verifier, state, listener on 127.0.0.1:<random port>
  C->>B: open /oauth/authorize?client_id=agent-memory-cli&resource=…&lifetime=30d
  B->>S: GET /oauth/authorize
  S->>B: the confirmation page
  B->>S: POST /oauth/consent (Continue)
  alt no provider sign-in in this browser in the last hour
    S->>B: set __Host-am_signin, redirect to the provider (the server's own state, nonce and PKCE)
    B->>P: the person signs in (MFA and policy are the provider's)
    P->>B: redirect to /oauth/callback?code=…&state=…
    B->>S: GET /oauth/callback, with __Host-am_signin
    S->>P: exchange the code with the client secret
    S->>S: check the ID token, apply the member rules
  end
  S->>B: redirect to 127.0.0.1:<port>/callback?code=…&state=…&iss=…
  B->>C: the code
  C->>C: check state and iss
  C->>S: POST /oauth/token (code, verifier, resource)
  S-->>C: am_… token, its scopes and expires_at
```

- **The token never travels in a URL.** The browser carries only a one-time code. The code is useless without the CLI's verifier, works once, and lasts five minutes.
- **A confirmation page at every login,** like Claude Code's. It says what asks, for which scopes, as whom when the browser has a session, and until when: "agent-memory login on a terminal asks to read and write as miguel, until 3 March 2027." Without it, any web page could send a signed-in person through a login that ends in a code. The page is shown before the provider, as the [MCP consent page](#mcp-authorization-on-mcp) is.
- **No browser, or over SSH:** `login --no-browser` asks for the built-in client's second redirect URI, `/oauth/code` on the server. That page shows the code, says to paste it only into a terminal where you just ran `agent-memory login`, and the CLI asks for it. One request has one redirect URI, so `login` picks one at the start: the loopback listener, or `/oauth/code` when it can't open a browser or with `--no-browser`.
- **The sign-in is tied to the browser that started it.** Just before the redirect to the provider, the server sets `__Host-am_signin`, a ten-minute cookie (`Secure`, `HttpOnly`, `SameSite=Lax`), and keeps its hash with the pending sign-in in SQLite, under its `state`. `/oauth/callback` refuses a request whose cookie doesn't match, and each `state` works once. Without this, an attacker could send someone a callback link from their own sign-in, and that person's browser would be signed in as the attacker.
- **A recent provider sign-in is reused.** When the browser has a [session](#rules-for-the-browser-pages) whose provider sign-in is less than an hour old, the server skips the provider.
- **The provider's response comes back as a query string,** never `form_post`, so the callback is a plain GET navigation.
- **On success** `login` prints the person, org, team, role, scopes and the end date, or "no end date".

### The provider, on the host

The admin sets the provider in `.env`. The panel shows these, but can't change them:

| Variable | Example |
| --- | --- |
| `AGENT_MEMORY_PUBLIC_URL` | `https://memory.acme.internal`, an origin with no path. The issuer and every redirect URI derive from it, and its host and origin join the allowed hosts and origins. Required for sign-in; must be https, except a loopback address in tests. |
| `AGENT_MEMORY_OIDC_ISSUER` | `https://accounts.google.com`, or `https://acme.okta.com` |
| `AGENT_MEMORY_OIDC_CLIENT_ID` | from the app the admin registered |
| `AGENT_MEMORY_OIDC_CLIENT_SECRET_FILE` | `/run/secrets/oidc_client_secret`, a compose secret |

With `AGENT_MEMORY_OIDC_ISSUER` set and `AGENT_MEMORY_AUTH=off`, the server refuses to start.

The first owner is added on the host, before anyone signs in:

```bash
docker compose exec server agent-memory-server owner add --email miguel@acme.com --person miguel --org acme --team platform
```

That person's first sign-in completes it. The org named here is the server's: every member writes as it, as every hand-made token does today.

The host commands keep working when the provider doesn't, so a server whose sign-in is broken can still be fixed: `owner add`, `owner list`, `owner remove`, `member rebind`, `token create` and `token revoke`.

### Members and roles

| Role | Memories | Panel |
| --- | --- | --- |
| Reader | read | none |
| Member | read, write | none |
| Admin | read, write | members other than owners and admins, tokens for Members and Readers, MCP clients, the audit log |
| Owner | read, write | everything, including sign-in settings, roles and other owners |
| First owner | as Owner | as Owner. The panel can't remove or demote them; only the host can. |

Every member has a person name, an email, a role, a team, and the other teams they may write as. Every token reads every memory on the server, whatever the role, as today.

The `signin_identity` table binds the provider's `(iss, sub)` to a member at their first sign-in. A later sign-in with the same `sub` gets the same person, even after an email change.

**A recreated account needs a rebind.** When an organization deletes someone's account at the provider and creates it again, the new account has a new `sub`.
- Its sign-in is refused, even with the same email. The refusal says an admin must rebind the member.
- An admin rebinds them with `agent-memory-server member rebind --email miguel@acme.com` on the host, or Reconnect sign-in on the panel's Members page.
- A rebind drops the old binding and keeps the person, role, team and tokens. The next sign-in with that verified email binds the new `sub`.
- The old `sub` is refused from then on.
- Rebind is for the same person only. When an email has passed to someone else, the admin removes the old member and invites the new person under another name, so they don't write as the old one.
- The first owner is rebound only on the host.

### Sign-in settings, in the panel

Owners set these on the panel's Sign-in page. They live in SQLite and apply at the next sign-in, without a restart. The defaults let nobody in but the owners, until an owner says otherwise.

| Setting | Default | Choices |
| --- | --- | --- |
| Provisioning | Invite only | **Invite only:** the verified email must be on the members list. **Automatic:** anyone who passes the checks below joins at first sign-in. |
| Domains | none | Google: `hd` must be one of them. Other providers: the email's domain. Required for Automatic. |
| Default role and team | Member, the first owner's team | For Automatic sign-ins that no group mapping covers. |
| Groups claim and group mappings | off | For providers that send groups (Okta, for example; not Google): a group maps to a role and a team. The highest role among a person's groups is their role. The first group that names a team is their team; the others are teams they may write as. |
| Person name | the email's local part | the local part, the whole email, or a named claim |
| Default lifetime | 30 days | Any lifetime, `never` included. People may choose another. |
| MCP clients | any client with a metadata document | any client with a metadata document, or only clients an admin allowed |
| Dynamic registration | off | off or on |

At every sign-in the server checks:

- **Discovery:** the discovery document's `issuer` equals `AGENT_MEMORY_OIDC_ISSUER` exactly.
- **The code exchange:** `state` and its `__Host-am_signin` cookie, PKCE S256, the client secret, and `iss` when the provider sends it.
- **The ID token:**
  - its signature, with RS256 or ES256 only (`none` and HS256 refused), against the provider's JWKS (cached, fetched again once for an unknown `kid`);
  - `iss` exactly, the client ID in `aud`, and `azp` whenever it is present;
  - `exp`, and `iat` not in the future, within two minutes;
  - `nonce`.
- **`email_verified` is true.** Emails are compared without regard to case.
- **The domain:** for Google, `hd` must be in the domains; an email suffix alone doesn't prove a Workspace account. For other providers, the email's domain, when domains are set. Okta also decides who may sign in, through the people and groups the app is assigned to.
- **Membership:**
  - Under Invite only, the email must belong to an invited member.
  - Under Automatic, a newcomer joins with the role and team from the group mappings, or else the defaults.
  - With group mappings on, each sign-in sets the person's role and team from their groups, and a person in no mapped group is refused. The first owner is exempt, so a mapping mistake can't lock the server out.
  - A removed member is refused, under both settings, until an admin invites them again.
  - A member's email with a `sub` other than the bound one is refused until an admin [rebinds them](#members-and-roles).
- **The person name:**
  - A name already bound to another `sub`, such as `miguel` for both miguel@acme.com and miguel@acme.co.uk, is refused. The refusal tells an admin to invite this person under another name.
  - A name that already has hand-made tokens is refused until an admin invites that email under that name. That keeps the protection `--same-person` gives today.
  - A name that isn't one path segment is refused.
- **Scopes:** from the role. `admin` never.

Every sign-in and every refusal, with its reason, goes to the audit log.

### Lifetime

- **The person chooses** with `agent-memory login --lifetime 30d` (`h`, `d`, or `never`), `setup-token --lifetime`, or on the consent page for an MCP client.
- **Without a choice,** `login` gets the panel's default lifetime, and `setup-token` gets one year, as Claude's does.
- **There is no maximum.** An owner sets only the default.
- **The CLI remembers the choice** per server in `servers.toml`, so the next `login` reuses it.
- **A remembered MCP consent keeps its lifetime.** A later authorization that skips the consent page gets the lifetime chosen when the person approved.
- **Using a token doesn't extend it,** as with Claude.
- **A few days before the end,** `review`, `sync` and `server list` say: "Your sign-in to team ends in 2 days. Run agent-memory login." The warning never blocks anything.
- **When a token expires,** every route answers 401 with `"code": "expired"`. The outbox keeps its queue, as for any 401. The review banner and `sync` say to run `agent-memory login`.
- **A new sign-in revokes the CLI's earlier sign-in token** for that server, and its read-only child with it. `login` then mints a new child when `read-tokens.json` had one, so the editors keep working.
- **Removing someone in the panel ends every token and session they hold, at once.** That is the way to end access, since a token may have no end date.

### MCP authorization on `/mcp`

```mermaid
sequenceDiagram
  autonumber
  participant M as MCP client
  participant B as Browser
  participant S as agent-memory server
  participant P as Google or Okta
  M->>S: POST /mcp, no token
  S-->>M: 401, WWW-Authenticate with resource_metadata
  M->>S: GET the protected resource and authorization server metadata
  M->>B: open /oauth/authorize?client_id=…&redirect_uri=…&resource=<public URL>/mcp
  B->>S: GET /oauth/authorize
  S->>S: find the client (pre-registered, or fetch its metadata document)
  alt this browser holds no grant for this client and redirect URI
    S->>B: the consent page
    B->>S: POST /oauth/consent (Allow, lifetime)
  end
  opt no provider sign-in in this browser in the last hour
    S->>B: sign in with the provider, as for the CLI
  end
  S->>S: the person who signed in owns the grant, or the page is shown to them now
  S->>B: redirect to the client's redirect URI with code, state and iss
  B->>M: the code
  M->>S: POST /oauth/token (code, verifier, resource)
  S-->>M: a one-hour read token for /mcp and a refresh token
```

- **Discovery.**
  - **Protected resource metadata** at `/.well-known/oauth-protected-resource/mcp`: the resource is `<public URL>/mcp`, the authorization server is the public URL, and the only scope is `read`. A second document at `/.well-known/oauth-protected-resource` covers the whole server, for the CLI.
  - **A 401 on `/mcp`** says `WWW-Authenticate: Bearer resource_metadata="…", scope="read"`.
  - **Authorization server metadata** at `/.well-known/oauth-authorization-server`:
    - `/oauth/authorize`, `/oauth/token`, `/oauth/revoke`, and `/oauth/register` when registration is on;
    - PKCE S256 only;
    - `client_id_metadata_document_supported` and `authorization_response_iss_parameter_supported`.
- **Clients:**
  - **`agent-memory-cli`,** built in: public, a loopback redirect on any port (RFC 8252) or `/oauth/code`, `read` and `write`, and a [confirmation page](#signing-in-from-the-cli) at every sign-in.
  - **Pre-registered:**
    - An owner registers a client on the host (`agent-memory-server client add`) or, from PR A2, on the panel's MCP clients page.
    - It has a name, its redirect URIs, and whether it's public or confidential.
    - A confidential client's secret is shown once and stored hashed.
    - This is how an editor with a pre-set client ID connects, and the only kind of client the Okta zero-touch flow accepts.
  - **A client ID metadata document:** an https client ID the server fetches.
    - The fetch follows no redirects, allows port 443 only, waits at most 5 seconds and reads at most 64 KB. The document is cached for at most a day.
    - The server resolves the host once, checks the address, and connects to that same address. It refuses loopback, private, link-local and cloud metadata addresses (169.254.0.0/16), 100.64.0.0/10, 0.0.0.0, `fc00::/7`, `fe80::/10`, and IPv4-mapped IPv6.
    - The document's `client_id` must equal its URL exactly.
    - Fetches are capped in number at once and rate-limited per client ID. `/oauth/authorize`, `/oauth/token` and `/oauth/revoke` all look a client up, before any authentication.
  - **Dynamic registration:**
    - Off by default.
    - When an owner turns it on, `/oauth/register` takes JSON (RFC 7591), registers public clients only (`token_endpoint_auth_method: none`), and is rate-limited.
    - A registration unused for a week is dropped.
  - **Redirect URIs match exactly.** The one exception is a loopback redirect (`http` to `localhost`, `127.0.0.1` or `[::1]`), whose port may differ.
  - **A blocked client** is refused, and its tokens and grants are revoked.
- **Resources.**
  - `agent-memory-cli` may ask only for the whole server, the public URL. Every other client may ask only for `<public URL>/mcp`. Anything else gets `invalid_target`.
  - A token request's `resource` must equal the one in the authorize request, or `invalid_target`.
  - In `caller()`, a token with a resource is accepted only on its resource and on paths below it, matched on a path-segment boundary. A token for `/mcp` doesn't work on `/mcpx`.
  - Hand-made tokens have no resource and work everywhere, as today.
- **Consent, once per client.**
  - **The page** names:
    - the client and the host of its client ID;
    - its full redirect URI;
    - the person, when the browser has a session;
    - the scope, "read the memories on this server".

    It also offers the lifetime. A loopback-only redirect URI gets a warning that the app runs on this computer.
  - **The grants** are kept per person in SQLite: person, client ID, redirect URI (a loopback port ignored), lifetime.
    - A grant is also remembered in the browser by `__Host-am_consent`, a cookie (`Secure`, `HttpOnly`, `SameSite=Lax`) whose random value SQLite keeps hashed, mapped to that person's grants.
    - So the server can check the registry before the provider's sign-in, as the best practices require.
  - **Approving** records the grant. A later request from the same client, to the same redirect URI, from a browser that holds the grant, skips the page.
  - **The page comes back** when the person signed in turns out not to own the grant. It also comes back after a new redirect URI, a withdrawn grant, or a metadata document whose name or redirect URIs changed.
  - **The code is issued only after consent.** The provider's sign-in starts only after the grant is found or the page is approved.
- **Why consent matters here:** the server uses one provider app for every client. A person already signed in to Google or Okta would otherwise pass through without seeing who asked. The page guards the first use. A grant covers only a client and redirect URI the person already approved.
- **Tokens.**
  - **Access tokens** are `am_` tokens of one hour, `read` only, bound to `/mcp`.
  - **Refresh tokens:**
    - They're kept in a `refresh_token` table, hashed, each with a family. They don't use `parent_id`, so children stay one level deep.
    - Each use rotates the token within its family. A family ends at the lifetime chosen at consent.
    - A rotated refresh token used again revokes its whole family, and the family's access tokens with it.
    - Each refresh checks again that the member is active, the client isn't blocked, and the grant hasn't been withdrawn.
  - **Expired** one-hour access-token rows are deleted after a day.
  - **Revoke.** `/oauth/revoke` is the server's own handler. It takes a token from a public client with no secret.

### The admin panel

At `/admin` on a team server with sign-in on. Pages are plain HTML forms, built on the server. No JavaScript framework and no new dependency.

- **Members.**
  - Each person's role, team, provisioning (invited or joined), last sign-in and active tokens. Filters by role and team, and a CSV export.
  - Invite: an email, a person name, a role and a team. No mail is sent; the person signs in when told to.
  - Change a role or team, for one person or several.
  - Sign out everywhere: revoke their tokens and sessions, and keep them a member.
  - Reconnect sign-in: rebind a member whose provider account was recreated. Owners may rebind anyone but the first owner; admins, Members and Readers.
  - Remove: the same, and block their sign-in until they're invited again.
- **Tokens.**
  - Every active token: person, source, label, scopes, resource, created, ends, last used. Revoke any the person may manage: an owner, anyone's but the first owner's, and those of people who aren't members; an admin, Members' and Readers'; everyone, their own.
  - Create a hand-made token, shown once. An owner may create one for anyone but the first owner, who makes their own. An admin may create one only for Members and Readers, within that person's role, so an admin can't act as an owner. Its source is `panel`, which follows the membership as a sign-in token does: a demotion narrows it, and removal revokes it.
- **MCP clients.**
  - Every client that asked: its name, client ID or metadata URL, redirect hosts, how many people approved it, and last use.
  - Allow or block a client.
  - Register a pre-registered client.
  - With the setting "only clients an admin allowed", a client must be allowed before anyone can approve it.
- **Sign-in** (owners only). The provider from `.env`, read-only, and the [settings](#sign-in-settings-in-the-panel).
- **Audit log.**
  - What it records: every sign-in and refusal, token created or revoked, member invited, changed or removed, setting changed, client allowed, blocked or registered, and consent given or withdrawn.
  - For each: who, what, on what, and when.
  - Filters, and a CSV export. Kept for a year.
- **CSV exports** escape cells that start with `=`, `+`, `-` or `@`. Client names come from documents anyone can publish.

### The account page

At `/account`, for every signed-in person, as Claude's settings show a person their own sessions:

- Their name, role, team and the other teams they may write as.
- Their tokens: CLI sign-ins, setup tokens, read-only children and MCP clients, each with when it ends and when it was last used. Revoke any.
- Connected apps: the MCP clients they approved. Withdraw one, which revokes its tokens; it asks again next time.
- Sign out everywhere.

### Rules for the browser pages

The confirmation and consent pages, `/oauth/code`, the panel and the account page make the server a web app, so they get their own rules:

- **Only where it's safe.** On a team server with sign-in on and an https public URL. A laptop's server has none of these pages.
- **A browser session** for the panel, the account page, and a provider sign-in reused within the hour.
  - Any sign-in in the browser leaves one: for the CLI, an MCP client, the panel or the account page.
  - The cookie is `__Host-am_session`: `Secure`, `HttpOnly`, `SameSite=Lax`. It holds a random value that SQLite keeps hashed, with the time of the provider sign-in.
  - It ends after eight hours, at sign-out, or when the person is signed out everywhere or removed.
  - `/oauth/authorize` skips the provider only within an hour of the provider sign-in.
  - The panel asks for a new sign-in after an hour without use.
- **Every request reads the person's role again** from SQLite, so a demotion or removal applies at the next click.
- **No GET changes anything.**
- **Every POST** must come from the public URL's `Origin`, and carry a value tied to the session (an HMAC of its secret) or to the pending authorization (one-time). These pages are the only ones besides `/oauth/token` and `/oauth/revoke` that take form-encoded POSTs.
- **Headers.**
  - Every page sends `Content-Security-Policy: default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'`, plus `Referrer-Policy: same-origin` and `Cache-Control: no-store`. Not `no-referrer`: with it, a browser sends `Origin: null` on a form's POST, which the `Origin` rule below refuses. Redirects send `no-referrer`.
  - A form whose answer leaves the server, such as Continue to the provider, answers with a page that moves on by meta refresh, not a redirect. Chrome checks `form-action` on every redirect after a form's POST, so a redirect would block a provider that redirects through another origin, and CSP can't name an `[::1]` redirect.
  - No page has inline script. Every value is escaped.
- **Secrets stay hidden.** No page shows a token, a hash, or the provider's client secret. A token or client secret created in the panel is shown once, at creation.
- **Owners keep control.** Only owners can change owners, admins and sign-in settings. Nobody can demote or remove the first owner from the panel.
- **Every change goes to the audit log.**

### The browser rules on the new routes

- **Discovery documents, `/oauth/token`, `/oauth/register` and `/oauth/revoke`** accept any `Origin`. They use no ambient credential, such as a cookie, so another web page gains nothing from calling them, and browser-based MCP clients need them. `/oauth/token` and `/oauth/revoke` take form-encoded POSTs, and `/oauth/register` takes JSON. The `Host` rule still applies.
- **`/oauth/authorize`, `/oauth/callback` and `/oauth/code`** are GET only: navigations, which carry no `Origin`.
- **`/oauth/consent`, `/admin` and `/account`** follow the [rules for the browser pages](#rules-for-the-browser-pages).
- **`/mcp` and every other route** keep today's rules. So a browser-based MCP client can sign in, but `/mcp` still refuses an `Origin` that isn't listed.

### Okta zero-touch (Enterprise-Managed Authorization)

- The authorization server metadata adds the `urn:ietf:params:oauth:grant-profile:id-jag` grant profile, and `/oauth/token` accepts the jwt-bearer grant.
- **Only a confidential, pre-registered client** can present an ID-JAG, as the SDK requires.
- **The trusted issuer.** `AGENT_MEMORY_EMA_ISSUER` must equal `AGENT_MEMORY_OIDC_ISSUER`, so the `(iss, sub)` binding matches. The server refuses to start otherwise.
- **The server checks the ID-JAG:**
  - its signature against that issuer's JWKS;
  - `typ` `oauth-id-jag+jwt`;
  - `iss`, and a `sub` that is present;
  - `aud` equal to the server's issuer, and `resource` equal to `<public URL>/mcp`;
  - `client_id` equal to the client that presents it;
  - a short `exp`, and a `jti` it hasn't seen.
- **The person must have signed in** in the browser at least once. An ID-JAG for a `sub` with no binding is refused, with a message to sign in once. Then the member rules apply as at sign-in. A blocked client is refused.
- **The result** is a one-hour `read` token for `/mcp`, with no refresh token. The client asks Okta for a new ID-JAG instead.
- It needs Cross App Access enabled in the organization's Okta.

### What is not a boundary

- **Removing someone from Google or Okta doesn't end their tokens.** It stops new provider sign-ins. For up to an hour after their last provider sign-in, a live browser session can still mint new tokens. Removing them in the panel ends every token and session at once. With no maximum lifetime, a token someone chose to keep `never` lasts until one of those happens. The Tokens page shows each token's age and last use.
- **A grant plus a live session lets any web page start an authorization that needs no click,** for a client the person already approved. The code still goes only to that client's approved redirect URI. That redirect URI is the boundary.
- **A rebind trusts the provider's verified email once.** Whoever signs in next with that email becomes the member. The admin rebinds only after checking it is the same person.
- **A process that runs as the person can read their token,** as today.
- **The consent page is the only check on a new client.** Anyone can publish a metadata document; only a person who approves it gives it a token. An admin can block a client, or allow only listed ones.
- **An owner can do anything,** including create a token for any person. The audit log records it.

## Review of every PR

For each PR in this plan (0, S1, S2a, S2b, A1, S3a, S3b, A2, C1, E, S4, S5):

- **After the PR is opened, an independent read-only Opus agent reviews it,** in the background. Its brief: the PR URL and branch, that PR's section below, AGENTS.md "Do not", the locked decisions in [context.md](context.md), and what the PR claims. The server PRs' brief adds the OAuth, OIDC and session checks listed in this plan, so it reviews them as security code.
- **It reviews the PR as a whole** (scope, docs, tests, what it leaves out) **and every line of code it adds.**
- **It changes nothing:** no edits, commits, pushes or PR comments.
- **Blocking and should-fix findings are fixed** in a new commit on the same PR. Nits go in that PR's findings file, `sso-<pr>-review-findings.md`, in the shared side-session notes folder, never committed.
- **The next PR is stacked only once those fixes are in.**

## PRs, in order

| PR | Side | Needs |
| --- | --- | --- |
| 0 This plan | – | nothing |
| S1 Token expiry, resources and sources | server | 0 |
| S2a Sign-in checks, members and roles | server | S1 |
| S2b The authorization endpoints for the CLI | server | S2a |
| A1 The admin panel: members, sign-in settings, audit log | server | S2b |
| S3a MCP authorization: discovery, metadata documents, consent | server | A1 |
| S3b MCP authorization: refresh, registration, pre-registered and blocked clients | server | S3a |
| A2 Tokens and MCP clients in the panel, and the account page | server | S3b |
| C1 `agent-memory login`, `logout` and `setup-token` | client | S2b |
| E The editors, by hand | – | S3b |
| S4 The team compose file and the deploy guides | server | A2, C1 |
| S5 Okta zero-touch | server | S3b |
| A release | – | all of them |

They're built in that order. MCP sign-in for the editors (S3a, S3b) comes before the CLI's `login` (C1). C1 needs only S2b, so it could move earlier if the editors stall.

### PR 0: This plan

- **Scope:** `docs/sso-plan.md`, linked from the README's "Where to read next" and from `AGENTS.md`. The "OIDC or JWT auth" line in [server-plan.md](server-plan.md#out-of-this-plan) points here.
- **Tests:** none.

### PR S1: Token expiry, resources and sources

- **Scope:**
  - Schema 4: `token` gets `expires_at`, `resource`, `source` (`manual`, `signin`, `setup`, `child`, `oauth`) and `last_used_at`. Every existing row is `manual` with neither expiry nor resource.
  - `last_used_at` is written at most once an hour per token, so a read doesn't become a write.
  - `token_for_secret` refuses a token, or a child of a token, that has expired. `caller()` refuses a token used outside its resource, matched on a path-segment boundary.
  - A 401 for an expired token carries `"code": "expired"`.
  - `token create --expires 90d`; `token revoke --person <name>` revokes every active token of that person; `token list` shows expiry, source and last use.
  - `/v1/whoami` adds `expires_at` and `source`.
- **Tests:**
  - An expired token and its child get 401 on `/v1` and `/mcp`.
  - A token bound to `/mcp` gets 401 on `/v1/memories` and on `/mcpx`.
  - `last_used_at` moves at most once an hour.
  - The schema 3 to 4 migration keeps every token working.
- **Docs:** [server.md](server.md#auth-and-tokens).
- **Migration:** automatic, at the first start.

### PR S2a: Sign-in checks, members and roles

- **Scope:**
  - The settings in [The provider, on the host](#the-provider-on-the-host). With `AGENT_MEMORY_OIDC_ISSUER` set, the server refuses to start without the public URL, the client ID or a readable secret file, or with auth off, and names what's wrong.
  - The `member`, `signin_identity`, `signin_setting` and `audit` tables, with the defaults in [Sign-in settings](#sign-in-settings-in-the-panel).
  - OIDC discovery and the ID token checks, using `pyjwt`. The `server` extra lists `pyjwt[crypto]` at the version `uv.lock` already holds, since the server now imports it itself.
  - Every check in [Sign-in settings](#sign-in-settings-in-the-panel) after the code exchange, with roles mapped to scopes.
  - `caller()` reads the member's current role and team for every token from sign-in.
  - Sign-in tokens skip the one-top-level-token guard.
  - `agent-memory-server owner add`, `owner list`, `owner remove`, `member list` and `member rebind` on the host.
  - Every sign-in, refusal, and token created or revoked goes to `audit`.
- **Tests:**
  - An in-process fake provider, with discovery, JWKS and a token endpoint, signing with a key generated per test run. The tests call the sign-in checks directly; S2b adds the routes.
  - The start-up refusals: each missing setting, and auth off.
  - Discovery whose `issuer` differs.
  - The ID token:
    - a wrong `iss`, `aud`, `azp` or `nonce`;
    - a bad signature, `alg` `none` or HS256, and an unknown `kid` that a refetch finds;
    - an expired ID token, and an `iat` in the future;
    - an unverified email, an email in another case, and a Google account outside `hd`.
  - Membership:
    - an uninvited email under Invite only, and a newcomer under Automatic;
    - a person in no mapped group, with the first owner exempt;
    - a removed member refused under both settings.
  - Names: a person name bound to another `sub`, a name with hand-made tokens, and a name with `/`.
  - A recreated account: a new `sub` with a member's email is refused. After `member rebind`, it signs in as the same person with the same tokens, and the old `sub` is refused.
  - Roles:
    - A group change between two sign-ins.
    - A Member made a Reader can't write with the token they already hold.
    - `admin` is never on a sign-in token.
  - They need the server extra, so the plain `python3` suite skips them, like the Starlette tests.
- **Docs:** [server.md](server.md), a new "Sign-in" section.
- **Migration:** none. Without `AGENT_MEMORY_OIDC_ISSUER`, nothing changes.

### PR S2b: The authorization endpoints for the CLI

- **Scope:**
  - `/oauth/authorize`, the CLI's confirmation page at `/oauth/consent`, `/oauth/callback`, `/oauth/code`, `/oauth/token` and `/oauth/revoke`, for the built-in `agent-memory-cli` client only. They're built from the SDK's handlers, with the server's own redirect check, resource check, revoke handler and `iss` on every redirect.
  - The `__Host-am_signin` cookie and single-use `state`.
  - The authorization server metadata and the whole-server protected resource document.
  - The [rules for the browser pages](#rules-for-the-browser-pages), but the session, which A1 adds.
  - `/v1/health` says `signin: true` and gives the public URL.
  - The browser-rule exceptions for these routes.
- **Tests:**
  - The flow end to end with the fake provider.
  - A callback with no `__Host-am_signin` cookie or another browser's cookie, a `state` used twice, and an expired `state`.
  - The provider's `iss` wrong.
  - A wrong PKCE verifier, a code used twice, and an expired code.
  - A `redirect_uri` that differs from the authorize request, and a loopback redirect on another port accepted.
  - A `resource` other than the whole server, and a token request whose `resource` differs: `invalid_target`.
  - The confirmation page:
    - It is shown at every sign-in.
    - A POST with no one-time value, the wrong one, or another `Origin` gets 403.
    - It sends the headers.
  - `iss` on an error redirect.
  - `/oauth/authorize` refuses POST.
  - Revoke from a public client with no secret.
- **Docs:** [server.md](server.md), the "Sign-in" section.
- **Migration:** none.

### PR A1: The admin panel: members, sign-in settings, audit log

- **Scope:**
  - The browser session in [Rules for the browser pages](#rules-for-the-browser-pages). Signing in to `/admin` goes through the provider. `/oauth/authorize` reuses a session's provider sign-in for an hour.
  - The Members page, the Sign-in page and the Audit log page in [The admin panel](#the-admin-panel).
  - The pages share one small stylesheet, served from the server.
- **Tests:**
  - With no session, `/admin` sends the person to sign in. A Member or Reader gets 403.
  - An Admin can't change an owner, an admin or a setting. Nobody can demote or remove the first owner from the panel.
  - A POST with no one-time value, the wrong one, or another `Origin` gets 403.
  - Removing a member revokes their tokens and sessions, and refuses their next sign-in.
  - Reconnect sign-in: an Admin can't rebind an owner or an admin, nobody can rebind the first owner from the panel, and every rebind is in the audit log.
  - A demotion applies at the next request, in the panel and to the tokens they hold.
  - Sessions:
    - A session expires after eight hours.
    - The panel asks again after an hour idle.
    - `/oauth/authorize` goes back to the provider when the provider sign-in is over an hour old.
  - Every page sends the headers, and a value with HTML in it comes back escaped.
  - A CSV cell that starts with `=` comes back escaped.
  - Every change shows in the audit log.
- **Docs:** [server.md](server.md), a new "Admin panel" section.
- **Migration:** none.

### PR S3a: MCP authorization: discovery, metadata documents, consent

- **Scope:**
  - Both protected resource documents, and the 401 header on `/mcp`.
  - Client ID metadata documents, with every fetch limit in [MCP authorization on `/mcp`](#mcp-authorization-on-mcp).
  - The consent page, grants and `__Host-am_consent`, checked before the provider sign-in.
  - One-hour `read` access tokens bound to `/mcp`. There are no refresh tokens yet, so a client signs in again after an hour.
  - The consent page's lifetime choice waits for S3b: a lifetime only bounds a refresh family, so before refresh tokens it would mean nothing. S3a's grants record the default lifetime.
- **Tests:**
  - Drive the SDK's own OAuth client (`mcp.client.auth`) against the app, with the fake provider. Start from a 401 and run discovery.
  - Metadata documents:
    - a valid one;
    - a `client_id` that differs from its URL;
    - a redirect, which isn't followed;
    - one over 64 KB, and a timeout;
    - a private, link-local or IPv4-mapped address;
    - a port other than 443;
    - a host that resolves to a public address once and a private one the next time;
    - a changed document, which shows the page again.
  - Consent:
    - The page the first time, and none the second time in the same browser.
    - The page again for a new redirect URI, a withdrawn grant, or another person signing in.
    - A new client after a silent provider sign-in still gets the page.
    - The provider sign-in doesn't start before consent.
    - A consent POST from another `Origin` is refused.
  - A loopback redirect on another port keeps its grant.
  - A `redirect_uri` mismatch.
  - A `resource` other than `/mcp`: `invalid_target`.
  - `write` asked for and not granted.
  - A token for `/mcp` refused on `/v1`.
  - `iss` in the response.
- **Docs:** [server.md](server.md#mcp).
- **Migration:** none.

### PR S3b: MCP authorization: refresh, registration, pre-registered and blocked clients

- **Scope:**
  - Refresh tokens, with their table, families, rotation and reuse detection.
  - The lifetime on the consent page, kept in the grant.
  - The cleanup of expired access-token rows.
  - Dynamic registration behind its setting.
  - Pre-registered clients on the host (`agent-memory-server client add`, `client list`, `client remove`), with hashed secrets and the server's own client authenticator.
  - Blocked clients, and the "only clients an admin allowed" setting on the Sign-in page.
- **Tests:**
  - Refresh:
    - rotation;
    - reuse of a rotated refresh token revokes its family and the family's access tokens;
    - a refresh after the member is removed, after the client is blocked, or after the grant is withdrawn;
    - a family that ends at its lifetime.
  - Registration:
    - refused while it's off, and accepted when it's on;
    - a confidential registration refused;
    - the rate limit.
  - Pre-registered clients:
    - a confidential one with its secret, and a wrong secret;
    - a public one with a pre-set client ID.
  - Blocking: a blocked client is refused and its tokens are revoked.
  - With "only clients an admin allowed", an unknown client gets no consent page.
- **Docs:** [server.md](server.md#mcp).
- **Migration:** none.

### PR A2: Tokens and MCP clients in the panel, and the account page

- **Scope:** the Tokens and MCP clients pages in [The admin panel](#the-admin-panel), and [the account page](#the-account-page).
- **Tests:**
  - Tokens:
    - A token created in the panel is shown once and works.
    - An Admin can't create a token for an owner or an admin, or with more than that person's role.
    - An Admin revokes a token. A person revokes their own, and nobody else's.
  - Clients:
    - A client registered in the panel shows its secret once.
    - Blocking a client from the panel revokes its tokens.
    - Withdrawing a connected app revokes its tokens, and the client asks again.
  - Sign out everywhere ends every token and session.
- **Docs:** [server.md](server.md).
- **Migration:** none.

### PR C1: `agent-memory login`, `logout` and `setup-token`

- **Scope:**
  - `agent-memory login [<server>] [--lifetime <n>h|<n>d|never] [--no-browser]`:
    - It reads the server's authorization server metadata, and refuses an issuer on another origin.
    - It runs the flow in [Signing in from the CLI](#signing-in-from-the-cli), with the loopback redirect, or `/oauth/code` and a pasted code.
    - It saves the token in `tokens`, revokes the earlier sign-in token, and mints a new read-only child when `read-tokens.json` had one.
    - It prints the person, org, team, role, scopes and end date.
  - `agent-memory setup-token [<server>] [--lifetime …] [--write]`: the same sign-in, then it prints a token and saves nothing, for CI.
  - `agent-memory logout [<server>]` revokes the token and its child, and removes both.
  - `connect --url <url> --sign-in` and `server add <name> --url <url> --sign-in` sign in instead of `--token-stdin`. When a server answers 401 and has sign-in, `connect` names the flag.
  - `server list` shows each server's person and end date.
  - The warning a few days before the end, in `review`, `sync` and `server list`. For an expired token, `sync`, the outbox and the banner name `agent-memory login`.
- **Tests:**
  - Against `stub_server.py`, extended with the authorization endpoints.
  - The loopback flow driven by a fake browser, and a pasted code with `--no-browser`.
  - A wrong `state`, a wrong `iss`, and an issuer on another origin.
  - The lifetime remembered per server, and the read child replaced.
  - `setup-token` writes no file.
  - `logout`, and the warning before the end.
- **Docs:** [server.md](server.md#connecting-the-cli), [deploy.md](deploy.md#on-each-laptop).
- **Migration:** none.

### PR E: The editors, by hand

- **Scope:**
  - Connect Claude Code, Cursor, VS Code, Codex and a claude.ai custom connector straight to a test server's `/mcp`, sign in, and call `search`.
  - Record, in [server.md](server.md#mcp), what each did, any flag it needed, and whether it needs a pre-registered client or dynamic registration.
  - Fix what the server got wrong; report the editors' own bugs upstream.
- **Tests:** none beyond the record.
- **Docs:** [server.md](server.md#mcp).
- **Migration:** none.

### PR S4: The team compose file and the deploy guides

- **Scope:**
  - `compose.team.yaml` passes the `AGENT_MEMORY_OIDC_*` variables and `AGENT_MEMORY_PUBLIC_URL`, and mounts the client secret as a compose secret from a file the admin creates.
  - [deploy.md](deploy.md) gets "Sign-in with Google" and "Sign-in with Okta":
    - the app to register, its redirect URI (`<public URL>/oauth/callback`), and the scopes (`openid email profile`, and `groups` for Okta);
    - the first owner on the host, then the panel's Sign-in page;
    - a first `agent-memory login`.
  - Next to the default lifetime, deploy.md says that tokens may never end, and that removing a person in the panel is how access ends.
  - CI's image job runs the fake provider in a container and signs in end to end against the published image.
- **Tests:** the CI end-to-end sign-in.
- **Docs:** [deploy.md](deploy.md).
- **Migration:** none. A team server without the variables keeps hand-made tokens only, and has no panel.

### PR S5: Okta zero-touch

- **Scope:** everything in [Okta zero-touch](#okta-zero-touch-enterprise-managed-authorization), through the SDK's `exchange_identity_assertion`, off unless `AGENT_MEMORY_EMA_ISSUER` is set.
- **Tests:** ID-JAGs signed by the fake provider:
  - a valid one, from a confidential pre-registered client;
  - a wrong `aud`, `resource`, `client_id`, `iss` or `typ`, and a missing `sub`;
  - an expired one, and a replayed `jti`;
  - a `sub` that never signed in;
  - a public client, and a blocked client;
  - an `AGENT_MEMORY_EMA_ISSUER` that differs from the OIDC issuer, refused at start-up.
- **Docs:** [server.md](server.md), and a section in [deploy.md](deploy.md) for Okta's Cross App Access.
- **Migration:** none.

## Out of this plan

- **Accepting the provider's own access tokens.** Google can't issue one for our server, and the server's own tokens cover every client. It could come later in `caller()`, for an Okta custom authorization server or Entra ID, for example for CI.
- **Entra ID, and other providers without `email_verified`.** Each needs its own rule for a verified email, without trusting a bare email claim.
- **SAML.** Okta and Entra ID both offer OIDC for the same people.
- **SCIM, or removing a member the moment the provider does.** Removing them in the panel covers it for now. SCIM would call the same removal.
- **Custom roles.** Fixed roles cover read, write and the panel.
- **Email invitations.** The server sends no mail. Inviting someone puts their email on the list; telling them is up to the admin.
- **The macOS Keychain for the CLI's tokens.** The CLI keeps its 0600 files.
- **Metadata-document clients with `private_key_jwt`.** The SDK doesn't support it, so Okta zero-touch takes pre-registered clients only.
- **Machine clients through the client credentials grant.** `setup-token` and hand-made tokens cover CI.
- **Sign-in on a laptop's own server,** which has auth off.

## Risks to watch

- **The server becomes security code.** Every check in this plan has a test, and every PR gets a review that reads it as one.
- **The pages make it a web app.** Cross-site request forgery, framing and script injection now apply. The [rules for the browser pages](#rules-for-the-browser-pages) answer each one, and the reviews of S2b and A1 check them.
- **The provider is down.** Nobody can sign in or open the panel, but tokens already issued keep working, and the host commands still work.
- **Clocks.** ID tokens, ID-JAGs, sessions and expiry all compare times. The server allows two minutes of skew and logs the difference when a token fails on time alone.
- **Editors implement MCP authorization unevenly,** and some may need a pre-registered client or dynamic registration. PR E records what works. `agent-memory mcp` stays the path that works everywhere.
- **A metadata document fetch is a request to a URL a client chose.** The limits in [MCP authorization on `/mcp`](#mcp-authorization-on-mcp) apply, and a failed fetch never shows its body to the client.
- **Tokens with no end.** With no maximum, ending access relies on removing people in the panel. [deploy.md](deploy.md) says so next to the default, and the Tokens page shows each token's age and last use.

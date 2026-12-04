# Sign-in plan (SSO)

Status: drafted on 4 December 2026 from Miguel's answers the same day, and changed the same day after his review. Not approved yet. This PR is the plan; the work is the PRs below.

Today an admin mints each person's token on the server host and sends it to them by a private channel ([deploy.md](deploy.md#tokens)). Tokens never expire. Every MCP client that isn't `agent-memory mcp` needs a token pasted into its config. Nobody can see who holds a token except on the host, with `token list`.

This plan covers four things:

- **Sign-in with the organization's own identity provider.** Google Workspace, Okta, or any OpenID Connect (OIDC) provider. A person signs in in the browser, and the server gives them their own token. Nobody hands tokens around.
- **An admin panel on the team server.** Members, roles, sign-in settings, tokens, MCP clients and an audit log, in the browser. Every person also gets an account page for their own tokens and apps.
- **Standard MCP authorization on `/mcp`.** Any MCP client (Claude Code, Cursor, VS Code, claude.ai, and others) can connect straight to a team server and sign in in the browser. `agent-memory mcp` keeps working as it does.
- **Okta's zero-touch flow** (Enterprise-Managed Authorization), as the last PR.

The model is Claude's own sign-in and admin settings: browser sign-in from the CLI, with a code to paste when no browser can open; a long-lived token for CI; roles; invite-only or automatic provisioning; groups mapped to roles; and a members page. [What we take from Claude](#what-we-take-from-claude-and-what-we-dont) lists what carries over and what doesn't.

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
| Hand-made tokens | **They stay.** `token create` keeps working next to sign-in, for `migrate`, CI and servers without a provider, and gains an optional `--expires`. An admin can also create one in the panel. |
| MCP authorization on `/mcp` | **Yes, the full MCP 2026-07-28 shape:** protected resource metadata, client ID metadata documents, PKCE, resource indicators, and `iss` in the authorization response. People can use any MCP client they like. |
| Dynamic client registration | **Off by default.** An owner turns it on in the panel, for clients that have no metadata document. |
| Consent | **Once per client.** A person approves an MCP client the first time it asks. Later requests from the same client, to the same redirect URI, go through without the page. The person can withdraw it on their account page. |
| One path or two | **One.** The server is an OAuth 2.1 authorization server for itself. The CLI is one of its clients, built in; MCP clients are the others. |
| Providers | **Any OIDC provider with discovery.** Google and Okta get step-by-step deploy docs. CI tests against a fake provider. |
| PR order | **MCP sign-in for the editors before the CLI's `login`.** |
| Okta zero-touch | **The last PR.** The MCP SDK already implements the grant. |

## What was checked

Four read-only checks ran on 4 December 2026: the server's auth code, the pinned MCP SDK, the spec and the providers, and Claude's own sign-in and admin docs. Line numbers are on `main` at `7597cb7`.

### The server

- **One place checks every token.** `caller()` (`agent_memory_server/app.py:134`) runs for every `/v1` route and for `/mcp`. A new kind of token is a change there.
- **Tokens never expire.** The `token` table (`store_core.py:113`) has `revoked_at` but no expiry. `token_for_secret` (`store.py:415`) treats a token as active while it and its parent aren't revoked. Children are one level deep, so that check is enough.
- **The `admin` scope is used once:** `POST /v1/admin/import`, which `migrate` calls (`app.py:282`).
- **The browser rules block an OAuth token endpoint.** They refuse any `Origin` that isn't listed and any POST that isn't JSON (`BrowserRules`, `app.py:81`). OAuth's token, revoke and registration endpoints take form-encoded POSTs (RFC 6749), sometimes from browser-based clients. A consent page and the panel post forms from the server's own origin.
- **A 401 says only `WWW-Authenticate: Bearer`** (`app.py:324`). The MCP spec wants `resource_metadata=` on it.
- **`person` must be one path segment** (`memory_rules.py:60`) and becomes part of every document id, `<person>-<kind>-<session_id>`.
- **The schema is at version 3** (`store_core.py:135`). New columns and tables need version 4.
- **The server has no HTML pages and no template engine.** `jinja2` isn't in `uv.lock`. The panel's pages are built in Python with every value escaped, so nothing new goes into the image.
- **The CLI writes its token files at mode 0600** (`_write_private`, `server_client.py:510`).

### The MCP SDK

The pinned `mcp==2.3.0` already brings everything the server needs:

- **`pyjwt[crypto]`** is one of its dependencies. It checks RS256 and ES256 signatures against a provider's JWKS.
- **`mcp.server.auth`** has handlers for authorization server metadata, authorize, token, dynamic registration and revoke, and the protected resource metadata route. The token handler checks PKCE (S256) and passes the RFC 8707 `resource` on. Public clients (`token_endpoint_auth_method: none`) and loopback redirect URIs are supported.
- **The ID-JAG grant** (Enterprise-Managed Authorization) is in the token handler, behind `identity_assertion_enabled` and the provider's `exchange_identity_assertion`.
- **What it doesn't do:** it doesn't advertise or fetch client ID metadata documents, and its metadata builder doesn't set `authorization_response_iss_parameter_supported`. The server builds its own metadata and uses the SDK's handlers, and its provider's `get_client` fetches a metadata document when a client ID is an https URL.

### The spec and the providers

- **MCP authorization, 2026-07-28:**
  - Optional. HTTP transports SHOULD follow it. Stdio SHOULD NOT, and takes credentials from the environment, as `agent-memory mcp` already does from `read-tokens.json`.
  - The server MUST serve RFC 9728 protected resource metadata naming its authorization servers, MUST check that a token was issued for it, and MUST NOT accept a token issued for anything else.
  - Clients register in this order: pre-registered, client ID metadata document, dynamic registration (deprecated in this revision, kept at least twelve months), or ask the person.
  - Clients send the RFC 8707 `resource` in both the authorize and the token request.
  - New: RFC 9207 `iss` in the authorization response. The server SHOULD include it and, when it does, advertise it.
  - Enterprise-Managed Authorization is a stable extension at the same revision.
- **Google:** OIDC discovery; ID tokens are RS256 JWTs with `email_verified`, and `hd` for a Workspace domain. Access tokens are opaque, with no `resource`. No dynamic registration or metadata documents. No groups in tokens.
- **Okta:** OIDC discovery; a groups claim can go in the ID token. Cross App Access is Okta's name for the ID-JAG flow. Sources in late 2026 describe it as early access, so whether an organization's Okta has it must be checked there.
- **Entra ID, Keycloak, Auth0:** standard OIDC with groups or roles claims. Nothing in the code is specific to a provider.
- **Editors:** Claude Code signs in to an HTTP MCP server in the browser, and takes `--client-id` and `--callback-port`. Two Claude Code issues report a pre-set client ID being ignored (anthropics/claude-code#68853) and a metadata-document redirect mismatch (anthropics/claude-code#37747); neither was checked here. Cursor, VS Code and Codex weren't checked. With dynamic registration off by default, a client that has neither a metadata document nor a pre-set client ID can't connect until an owner turns it on; PR E records which clients need it.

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
  - JIT: anyone the provider lets in joins at first sign-in, with the User role. JIT never removes anyone; someone unassigned in the provider can't sign in but stays a member until an admin removes them. With group mappings on, a person in no mapped group is removed at their next sign-in, except the Primary Owner.
  - SCIM, on Enterprise: the provider adds and removes people.
  - Under JIT, someone removed only in Claude comes back at their next sign-in.
- **Members page.** Filters by role and group, CSV export, and a role change for several people at once.

## What we take from Claude, and what we don't

| From Claude | Here |
| --- | --- |
| Browser sign-in from the CLI, a code to paste when there's no browser | `agent-memory login` does both at once |
| An end date on a sign-in, a warning a few days before | The same, in `review`, `sync` and `server list`. The person picks the length; Claude fixes it |
| `claude setup-token` for CI | `agent-memory setup-token`, which prints a token and saves nothing |
| `/logout` | `agent-memory logout` |
| Primary Owner, Owner, Admin, User | First owner, Owner, Admin, Member, plus Reader, for people who may only read |
| Invite only by default, or JIT | The same two |
| IdP groups mapped to roles | Groups mapped to a role and a team |
| Members page | Members page in `/admin` |
| Removing someone under JIT lets them back at the next sign-in | **Different:** removing someone revokes every token and session at once, and they stay out until invited again |
| Domain verification by DNS | **Not needed.** A self-hosted server trusts its owner's domain list. |
| SSO through a broker (WorkOS) | **Not taken.** Each server talks to its own provider. |
| SCIM | **Not in this plan.** See [Out of this plan](#out-of-this-plan). |
| Custom roles | **Not in this plan.** Five fixed roles cover read, write and the panel. |
| The macOS Keychain | **Not in this plan.** The CLI keeps its 0600 files. |

## Target shape

### Where tokens come from

| Source | Who starts it | Scopes | Lifetime | Accepted on |
| --- | --- | --- | --- | --- |
| `token create` on the host, or Create token in the panel | an admin | any on the host; `read`, `write` in the panel | none, or a chosen end | `/v1` and `/mcp` |
| `agent-memory login` | the person, after sign-in | from their role | the person's choice | `/v1` and `/mcp` |
| `agent-memory setup-token` | the person, after sign-in | `read`, and `write` with `--write` when their role has it | the person's choice, one year by default | `/v1` and `/mcp` |
| A read-only child (`connect --editor`) | the CLI, from its own token | `read` | until its parent ends | `/v1` and `/mcp` |
| An MCP client | the person, after sign-in and, the first time, consent | `read` | an access token of one hour, refreshed until the chosen lifetime | `/mcp` only |
| Okta zero-touch | Okta's policy | `read` | one hour, no refresh | `/mcp` only |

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
  alt no browser session
    S->>B: redirect to the provider (the server's own state, nonce and PKCE)
    B->>P: the person signs in (MFA and policy are the provider's)
    P->>B: redirect to /oauth/callback?code=…
    B->>S: GET /oauth/callback
    S->>P: exchange the code with the client secret
    S->>S: check the ID token, apply the member rules
  end
  S->>B: redirect to 127.0.0.1:<port>/callback?code=…&state=…&iss=…
  B->>C: the code
  C->>C: check state and iss
  C->>S: POST /oauth/token (code, verifier, resource)
  S-->>C: am_… token, its scopes and expires_at
```

- **The token never travels in a URL.** The browser carries only a one-time code, and the code is useless without the CLI's verifier.
- **No browser, or over SSH:** `login` prints the URL, and the built-in client's second redirect URI, `/oauth/code` on the server, shows the code. The terminal waits for either the loopback redirect or a pasted code, whichever comes first. `--no-browser` skips opening one.
- **The sign-in itself keeps no cookie.** The server keeps each sign-in in SQLite under its `state` for ten minutes. A person who already has a [browser session](#the-panels-own-rules) on the server skips the provider.
- **The provider's response comes back as a query string,** never `form_post`, so the callback is a plain GET navigation.
- **On success** `login` prints the person, org, team, role, scopes and the end date, or "no end date".

### The provider, on the host

The admin sets the provider in `.env`. The panel shows these, but can't change them:

| Variable | Example |
| --- | --- |
| `AGENT_MEMORY_PUBLIC_URL` | `https://memory.acme.internal`. The issuer and every redirect URI derive from it. Required for sign-in; must be https. |
| `AGENT_MEMORY_OIDC_ISSUER` | `https://accounts.google.com`, or `https://acme.okta.com` |
| `AGENT_MEMORY_OIDC_CLIENT_ID` | from the app the admin registered |
| `AGENT_MEMORY_OIDC_CLIENT_SECRET_FILE` | `/run/secrets/oidc_client_secret`, a compose secret |

The first owner is added on the host, before anyone signs in:

```bash
docker compose exec server agent-memory-server owner add --email miguel@acme.com --person miguel --org acme --team platform
```

That person's first sign-in completes it. The org named here is the server's: every member writes as it, as every hand-made token does today. The host commands keep working when the provider doesn't, so a server whose sign-in is broken can still be fixed: `owner add`, `token create` and `token revoke`.

### Members and roles

| Role | Memories | Panel |
| --- | --- | --- |
| Reader | read | none |
| Member | read, write | none |
| Admin | read, write | members other than owners, tokens, MCP clients, the audit log |
| Owner | read, write | everything, including sign-in settings, roles and other owners |
| First owner | as Owner | as Owner. The panel can't remove or demote them; only the host can. |

Every member has a person name, an email, a role, a team, and the teams they may read. The `signin_identity` table binds the provider's `(iss, sub)` to a member at their first sign-in. A later sign-in with the same `sub` gets the same person, even after an email change.

### Sign-in settings, in the panel

Owners set these on the panel's Sign-in page. They live in SQLite and apply at the next sign-in, without a restart. The defaults let nobody in but the owners, until an owner says otherwise.

| Setting | Default | Choices |
| --- | --- | --- |
| Provisioning | Invite only | **Invite only:** the verified email must be on the members list. **Automatic:** anyone who passes the checks below joins at first sign-in. |
| Domains | none | Google: `hd` must be one of them. Other providers: the email's domain. Required for Automatic. |
| Default role and team | Member, the first owner's team | For Automatic sign-ins that no group mapping covers. |
| Groups claim and group mappings | off | For providers that send groups (Okta, Entra ID; not Google): a group maps to a role and a team. |
| Person name | the email's local part | the local part, the whole email, or a named claim |
| Default lifetime | 30 days | Any lifetime, `never` included. People may choose another. |
| MCP clients | any client with a metadata document | any client with a metadata document, or only clients an admin allowed |
| Dynamic registration | off | off or on |

At every sign-in the server checks:

- **The code exchange:** PKCE S256, the client secret, `state`, and `iss` when the provider sends it.
- **The ID token:** its signature against the provider's JWKS (cached, fetched again once for an unknown `kid`), `iss` exactly, the client ID in `aud` (and `azp` when there are several audiences), `exp` and `iat` within two minutes, and `nonce`.
- **`email_verified` is true.**
- **The domain:** for Google, `hd` must be in the domains; an email suffix alone doesn't prove a Workspace account. For other providers, the email's domain, when domains are set. Okta also decides who may sign in, through the people and groups the app is assigned to.
- **Membership:**
  - Under Invite only, the email must belong to an invited member.
  - Under Automatic, a newcomer joins with the role and team from the group mappings, or else the defaults.
  - With group mappings on, each sign-in sets the person's role and team from their groups, and a person in no mapped group is refused. The first owner is exempt, as Claude exempts its Primary Owner.
  - A removed member is refused, under both settings, until an admin invites them again.
- **The person name:**
  - A name already bound to another `sub`, such as `miguel` for both miguel@acme.com and miguel@acme.co.uk, is refused. The refusal tells an admin to invite this person under another name.
  - A name that already has hand-made tokens is refused until an admin invites that email under that name. That keeps the protection `--same-person` gives today.
- **Scopes:** from the role. `admin` never.

Every sign-in and every refusal, with its reason, goes to the audit log.

### Lifetime

- **The person chooses** with `agent-memory login --lifetime 30d` (`h`, `d`, or `never`), `setup-token --lifetime`, or on the consent page for an MCP client. Without a choice, the default from the panel applies.
- **There is no maximum.** An owner sets only the default.
- **The CLI remembers the choice** per server in `servers.toml`, so the next `login` reuses it.
- **Using a token doesn't extend it,** as with Claude.
- **A few days before the end,** `review`, `sync` and `server list` say: "Your sign-in to team ends in 2 days. Run agent-memory login." The warning never blocks anything.
- **When a token expires,** every route answers 401 with `"code": "expired"`. The outbox keeps its queue, as for any 401. The review banner and `sync` say to run `agent-memory login`.
- **A new sign-in revokes the CLI's earlier sign-in token** for that server, and its read-only child with it. `login` then mints a new child when `read-tokens.json` had one, so the editors keep working.
- **Removing someone in the panel ends every token and session they hold, at once.** That is the way to end access, since a token may have no end date.

### MCP authorization on `/mcp`

- **Protected resource metadata** at `/.well-known/oauth-protected-resource/mcp`: the resource is `<public URL>/mcp`, the authorization server is the public URL, and the only scope is `read`. A second document at `/.well-known/oauth-protected-resource` covers the whole server, for the CLI.
- **A 401 on `/mcp`** says `WWW-Authenticate: Bearer resource_metadata="…", scope="read"`.
- **Authorization server metadata** at `/.well-known/oauth-authorization-server`: `/oauth/authorize`, `/oauth/token`, `/oauth/revoke`, and `/oauth/register` when registration is on. PKCE S256 only, `client_id_metadata_document_supported`, `authorization_response_iss_parameter_supported`.
- **Clients:**
  - `agent-memory-cli`, built in: public, any loopback port (RFC 8252) or `/oauth/code`, `read` and `write`, no consent page.
  - A client ID metadata document: an https client ID the server fetches, with no redirects, a 5-second timeout, a 64 KB cap, no private or loopback addresses, and a cache of at most a day.
  - Dynamic registration: off by default. When an owner turns it on, a registration unused for a week is dropped.
  - Redirect URIs must match exactly, except a loopback port.
  - A client an admin blocked is refused, and its tokens are revoked.
- **A consent page, once per client.** It names the client, the host it redirects to, the person, and "read the memories on this server", and offers the lifetime. On approval the server records a grant for that person, client ID and redirect URI. A later request from the same client, to the same redirect URI, goes through without the page. A new redirect URI, a withdrawn grant, or a client whose metadata document changed its name or redirect URIs shows the page again.
- **Why a consent page at all:** the server uses one provider app for every client, so a person already signed in to Google or Okta would otherwise pass through without seeing who asked. The page guards the first use. The grant covers only a client and redirect URI the person already approved.
- **Tokens for MCP clients** are `am_` access tokens of one hour, `read` only, bound to the `/mcp` resource, plus a refresh token that rotates at each use and ends at the chosen lifetime. A rotated refresh token used again revokes the whole chain.
- **The resource check** in `caller()`: a token with a resource is accepted only on paths under it. CLI tokens are bound to the whole server, MCP client tokens to `/mcp`. Hand-made tokens have none and work everywhere, as today.

### The admin panel

At `/admin` on a team server with sign-in on. Pages are plain HTML forms, built on the server. No JavaScript framework and no new dependency.

- **Members.** Each person's role, team, provisioning (invited or joined), last sign-in and active tokens. Filters by role and team, and a CSV export.
  - Invite: an email, a person name, a role and a team. No mail is sent; the person signs in when told to.
  - Change a role or team, for one person or several.
  - Sign out everywhere: revoke their tokens and sessions, and keep them a member.
  - Remove: the same, and block their sign-in until they're invited again.
- **Tokens.** Every active token: person, source, label, scopes, resource, created, ends, last used. Revoke any. Create a hand-made token for a person, shown once.
- **MCP clients.** Every client that asked: its name, client ID or metadata URL, redirect hosts, how many people approved it, and last use. Allow or block it. With the setting "only clients an admin allowed", a client must be allowed before anyone can approve it.
- **Sign-in** (owners only). The provider from `.env`, read-only, and the [settings](#sign-in-settings-in-the-panel).
- **Audit log.** Every sign-in and refusal, token created or revoked, member invited, changed or removed, setting changed, client allowed or blocked, and consent given or withdrawn: who, what, on what, and when. Filters and a CSV export. Kept for a year.

### The account page

At `/account`, for every signed-in person, as Claude's settings show a person their own sessions:

- Their name, role, team and the teams they may read.
- Their tokens: CLI sign-ins, setup tokens, read-only children and MCP clients, each with when it ends and when it was last used. Revoke any.
- Connected apps: the MCP clients they approved. Withdraw one, which revokes its tokens; it asks again next time.
- Sign out everywhere.

### The panel's own rules

The panel and the account page make the server a web app with sessions, so they get their own rules:

- **Only where it's safe.** On a team server with sign-in on and an https public URL. A laptop's server has neither page.
- **A browser session.**
  - Any sign-in in the browser leaves one: for the CLI, an MCP client, the panel or the account page.
  - The cookie is `__Host-am_session`: `Secure`, `HttpOnly`, `SameSite=Lax`, holding a random value that SQLite keeps hashed.
  - It ends after eight hours, at sign-out, or when the person is signed out everywhere or removed.
  - The panel asks for a new sign-in after an hour without use.
- **Every request reads the person's role again** from SQLite, so a demotion or removal applies at the next click.
- **Every POST** must come from the public URL's `Origin` and carry a one-time value tied to the session. These pages are the only ones besides the OAuth routes that take form-encoded POSTs.
- **Headers.** Every page sends `Content-Security-Policy: default-src 'self'; frame-ancestors 'none'` and has no inline script. The panel and the account page add `form-action 'self'`. The consent page leaves it out, because its POST ends in a redirect to the client, which `form-action` would block. Every value is escaped.
- **Secrets stay hidden.** No page shows a token, a hash, or the client secret. A token created in the panel is shown once, at creation.
- **Owners keep control.** Only owners can change owners and sign-in settings. Nobody can demote or remove the first owner from the panel.
- **Every change goes to the audit log.**

### The browser rules on the new routes

- **Discovery documents, `/oauth/token`, `/oauth/register` and `/oauth/revoke`** accept any `Origin` and form-encoded POSTs. They use no ambient credential, such as a cookie, so another web page gains nothing from calling them, and browser-based MCP clients need them. The `Host` rule still applies.
- **`/oauth/authorize`, `/oauth/callback` and `/oauth/code`** are GET navigations, which carry no `Origin`.
- **`/oauth/consent`, `/admin` and `/account`** follow [the panel's own rules](#the-panels-own-rules).
- **Every other route** keeps today's rules.

### Okta zero-touch (Enterprise-Managed Authorization)

- The authorization server metadata adds the `urn:ietf:params:oauth:grant-profile:id-jag` grant profile, and `/oauth/token` accepts the jwt-bearer grant.
- The server checks the ID-JAG: its signature against the trusted provider's JWKS (`AGENT_MEMORY_EMA_ISSUER`, often the same as the OIDC issuer), `typ` `oauth-id-jag+jwt`, `aud` equal to the server's issuer, `resource` equal to `<public URL>/mcp`, `client_id` equal to the client that presents it, a short `exp`, and a `jti` it hasn't seen.
- The same member rules then apply, through the same `(iss, sub)` binding, and a blocked client is refused.
- The result is a one-hour `read` token for `/mcp`, with no refresh token, as the extension recommends.
- It needs Cross App Access enabled in the organization's Okta.

### What is not a boundary

- **Removing someone from Google or Okta doesn't end their tokens.** It stops new sign-ins. Removing them in the panel ends every token and session at once. With no maximum lifetime, a token someone chose to keep `never` lasts until one of those happens. The Tokens page shows each token's age and last use.
- **A process that runs as the person can read their token,** as today.
- **The consent page is the only check on a new client.** Anyone can publish a metadata document; only a person who approves it gives it a token. An admin can block a client, or allow only listed ones.
- **An owner can do anything,** including create a token for any person. The audit log records it.

## Review of every PR

For each PR in this plan (0, S1, S2, A1, S3, A2, C1, E, S4, S5):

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
| S2 Sign-in, members and roles | server | S1 |
| A1 The admin panel: members, sign-in settings, audit log | server | S2 |
| S3 MCP authorization on `/mcp` | server | A1 |
| A2 Tokens and MCP clients in the panel, and the account page | server | S3 |
| C1 `agent-memory login`, `logout` and `setup-token` | client | S2 |
| E The editors, by hand | – | S3 |
| S4 The team compose file and the deploy guides | server | A2, C1 |
| S5 Okta zero-touch | server | S3 |
| A release | – | all of them |

They're built in that order. MCP sign-in for the editors (S3) comes before the CLI's `login` (C1). C1 needs only S2, so it could move earlier if the editors stall.

### PR 0: This plan

- **Scope:** `docs/sso-plan.md`, linked from the README's "Where to read next" and from `AGENTS.md`. The "OIDC or JWT auth" line in [server-plan.md](server-plan.md#out-of-this-plan) points here.
- **Tests:** none.

### PR S1: Token expiry, resources and sources

- **Scope:**
  - Schema 4: `token` gets `expires_at`, `resource`, `source` (`manual`, `signin`, `setup`, `child`, `oauth`) and `last_used_at`. Every existing row is `manual` with neither expiry nor resource.
  - `last_used_at` is written at most once an hour per token, so a read doesn't become a write.
  - `token_for_secret` refuses a token, or a child of a token, that has expired. `caller()` refuses a token used outside its resource.
  - A 401 for an expired token carries `"code": "expired"`.
  - `token create --expires 90d`; `token revoke --person <name>` revokes every active token of that person; `token list` shows expiry, source and last use.
  - `/v1/whoami` adds `expires_at` and `source`.
- **Tests:** an expired token and its child get 401 on `/v1` and `/mcp`; a token bound to `/mcp` gets 401 on `/v1/memories`; `last_used_at` moves at most once an hour; the schema 3 to 4 migration keeps every token working.
- **Docs:** [server.md](server.md#auth-and-tokens).
- **Migration:** automatic, at the first start.

### PR S2: Sign-in, members and roles

- **Scope:**
  - The settings in [The provider, on the host](#the-provider-on-the-host). With `AGENT_MEMORY_OIDC_ISSUER` set, the server refuses to start without the public URL, the client ID or a readable secret file, and names what's missing.
  - The `member`, `signin_identity`, `signin_setting` and `audit` tables, with the defaults in [Sign-in settings](#sign-in-settings-in-the-panel).
  - OIDC discovery and the ID token checks, using `pyjwt`. The `server` extra lists `pyjwt[crypto]` at the version `uv.lock` already holds, since the server now imports it itself.
  - Every check in [Sign-in settings](#sign-in-settings-in-the-panel), with roles mapped to scopes.
  - `/oauth/authorize`, `/oauth/callback`, `/oauth/code` and `/oauth/token` for the built-in `agent-memory-cli` client only, built from the SDK's handlers, and the authorization server metadata.
  - `agent-memory-server owner add` and `member list` on the host.
  - `/v1/health` says `signin: true` and gives the public URL.
  - The browser-rule exceptions for these routes.
  - Every sign-in, refusal, and token created or revoked goes to `audit`.
- **Tests:**
  - An in-process fake provider, with discovery, JWKS and a token endpoint, signing with a key generated per test run.
  - One test for each check: a wrong `iss`, `aud`, `nonce` or signature, an expired ID token, an unverified email, a Google account outside `hd`.
  - Membership: an uninvited email under Invite only, a newcomer under Automatic, a person in no mapped group, the first owner exempt, a removed member refused under both settings.
  - Names: a person name bound to another `sub`, a name with hand-made tokens.
  - A group change between two sign-ins, and `admin` never on a sign-in token.
  - They need the server extra, so the plain `python3` suite skips them, like the Starlette tests.
- **Docs:** [server.md](server.md), a new "Sign-in" section.
- **Migration:** none. Without `AGENT_MEMORY_OIDC_ISSUER`, nothing changes.

### PR A1: The admin panel: members, sign-in settings, audit log

- **Scope:**
  - The browser session and every rule in [The panel's own rules](#the-panels-own-rules). Signing in to `/admin` goes through the provider; `/oauth/authorize` reuses a live session.
  - The Members page, the Sign-in page and the Audit log page in [The admin panel](#the-admin-panel).
  - The pages share one small stylesheet, served from the server.
- **Tests:**
  - With no session, `/admin` sends the person to sign in. A Member or Reader gets 403.
  - An Admin can't change an owner or a setting. Nobody can demote or remove the first owner from the panel.
  - A POST with no one-time value, the wrong one, or another `Origin` gets 403.
  - Removing a member revokes their tokens and sessions, and refuses their next sign-in.
  - A demotion applies at the next request. A session expires after eight hours, and the panel asks again after an hour idle.
  - Every page sends the headers, and a value with HTML in it comes back escaped.
  - Every change shows in the audit log.
- **Docs:** [server.md](server.md), a new "Admin panel" section.
- **Migration:** none.

### PR S3: MCP authorization on `/mcp`

- **Scope:**
  - Everything in [MCP authorization on `/mcp`](#mcp-authorization-on-mcp): both protected resource documents and the 401 header.
  - Client ID metadata documents, and dynamic registration behind its setting.
  - The consent page and its grants, one-hour `read` tokens bound to `/mcp`, and rotating refresh tokens.
  - Blocked clients and the "only clients an admin allowed" setting, set on the host or in tests until A2 adds their page.
- **Tests:**
  - Drive the SDK's own OAuth client (`mcp.client.auth`) against the app, with the fake provider.
  - Discovery from a 401, a metadata document, registration refused while it's off and accepted when it's on.
  - Consent the first time, no page the second, the page again for a new redirect URI or a withdrawn grant.
  - `iss` in the response, refresh and its rotation, reuse of a rotated refresh token.
  - A blocked client refused, and its tokens revoked.
  - A token for `/mcp` refused on `/v1`.
  - A metadata document on a private address refused.
  - A consent POST from another `Origin` refused.
- **Docs:** [server.md](server.md#mcp).
- **Migration:** none.

### PR A2: Tokens and MCP clients in the panel, and the account page

- **Scope:** the Tokens and MCP clients pages in [The admin panel](#the-admin-panel), and [the account page](#the-account-page).
- **Tests:**
  - A token created in the panel is shown once and works.
  - An Admin revokes a token; a person revokes their own, and nobody else's.
  - Withdrawing a connected app revokes its tokens, and the client asks again.
  - Blocking a client from the panel revokes its tokens.
  - Sign out everywhere ends every token and session.
- **Docs:** [server.md](server.md).
- **Migration:** none.

### PR C1: `agent-memory login`, `logout` and `setup-token`

- **Scope:**
  - `agent-memory login [<server>] [--lifetime <n>h|<n>d|never] [--no-browser]`. It reads the server's authorization server metadata, refuses an issuer on another origin, and runs the flow in [Signing in from the CLI](#signing-in-from-the-cli), waiting for the loopback redirect or a pasted code.
  - Then it saves the token in `tokens`, revokes the earlier sign-in token, mints a new read-only child when `read-tokens.json` had one, and prints the person, org, team, role, scopes and end date.
  - `agent-memory setup-token [<server>] [--lifetime …] [--write]`: the same sign-in, then it prints a token and saves nothing, for CI.
  - `agent-memory logout [<server>]` revokes the token and its child, and removes both.
  - `connect --url <url> --sign-in` and `server add <name> --url <url> --sign-in` sign in instead of `--token-stdin`. When a server answers 401 and has sign-in, `connect` names the flag.
  - `server list` shows each server's person and end date.
  - The warning a few days before the end, in `review`, `sync` and `server list`. For an expired token, `sync`, the outbox and the banner name `agent-memory login`.
- **Tests:**
  - Against `stub_server.py`, extended with the authorization endpoints.
  - The loopback flow driven by a fake browser, and a pasted code with `--no-browser`.
  - A wrong `state` and a wrong `iss`.
  - The lifetime remembered per server, and the read child replaced.
  - `setup-token` writes no file.
  - `logout`, and the warning before the end.
- **Docs:** [server.md](server.md#connecting-the-cli), [deploy.md](deploy.md#on-each-laptop).
- **Migration:** none.

### PR E: The editors, by hand

- **Scope:**
  - Connect Claude Code, Cursor, VS Code, Codex and a claude.ai custom connector straight to a test server's `/mcp`, sign in, and call `search`.
  - Record, in [server.md](server.md#mcp), what each did, any flag it needed, and whether it needs dynamic registration on.
  - Fix what the server got wrong; report the editors' own bugs upstream.
- **Tests:** none beyond the record.

### PR S4: The team compose file and the deploy guides

- **Scope:**
  - `compose.team.yaml` passes the `AGENT_MEMORY_OIDC_*` variables and `AGENT_MEMORY_PUBLIC_URL`, and mounts the client secret as a compose secret from a file the admin creates.
  - [deploy.md](deploy.md) gets "Sign-in with Google" and "Sign-in with Okta":
    - the app to register, its redirect URI (`<public URL>/oauth/callback`), and the scopes (`openid email profile`, and `groups` for Okta);
    - the first owner on the host, then the panel's Sign-in page;
    - a first `agent-memory login`.
  - Next to the default lifetime, deploy.md says that tokens may never end, and that removing a person in the panel is how access ends.
  - CI's image job runs the fake provider in a container and signs in end to end against the published image.
- **Migration:** none. A team server without the variables keeps hand-made tokens only, and has no panel.

### PR S5: Okta zero-touch

- **Scope:** everything in [Okta zero-touch](#okta-zero-touch-enterprise-managed-authorization), through the SDK's `exchange_identity_assertion`, off unless `AGENT_MEMORY_EMA_ISSUER` is set.
- **Tests:** ID-JAGs signed by the fake provider: a valid one, then a wrong `aud`, `resource`, `client_id` or `typ`, an expired one, a replayed `jti`, and a blocked client.
- **Docs:** [server.md](server.md), and a section in [deploy.md](deploy.md) for Okta's Cross App Access.

## Out of this plan

- **Accepting the provider's own access tokens.** Google can't issue one for our server, and the server's own tokens cover every client. It could come later in `caller()`, for an Okta custom authorization server or Entra ID, for example for CI.
- **SAML.** Okta and Entra ID both offer OIDC for the same people.
- **SCIM, or removing a member the moment the provider does.** Removing them in the panel covers it for now. SCIM would call the same removal.
- **Custom roles.** Five fixed roles cover read, write and the panel.
- **Email invitations.** The server sends no mail. Inviting someone puts their email on the list; telling them is up to the admin.
- **The macOS Keychain for the CLI's tokens.** The CLI keeps its 0600 files.
- **Machine clients through the client credentials grant.** `setup-token` and hand-made tokens cover CI.
- **Sign-in on a laptop's own server,** which has auth off.

## Risks to watch

- **The server becomes security code.** Every check in this plan has a test, and every PR gets a review that reads it as one.
- **The panel makes it a web app.** Cross-site request forgery, framing and script injection now apply. [The panel's own rules](#the-panels-own-rules) answer each one, and A1's review checks them.
- **The provider is down.** Nobody can sign in or open the panel, but tokens already issued keep working, and the host commands still work.
- **Clocks.** ID tokens, ID-JAGs, sessions and expiry all compare times. The server allows two minutes of skew and logs the difference when a token fails on time alone.
- **Editors implement MCP authorization unevenly,** and some may need dynamic registration. PR E records what works. `agent-memory mcp` stays the path that works everywhere.
- **A metadata document fetch is a request to a URL a client chose.** The limits in [MCP authorization on `/mcp`](#mcp-authorization-on-mcp) apply, and a failed fetch never shows its body to the client.
- **Tokens with no end.** With no maximum, ending access relies on removing people in the panel. [deploy.md](deploy.md) says so next to the default, and the Tokens page shows each token's age and last use.

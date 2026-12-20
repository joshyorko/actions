## Exposing a local action server

Action Server provides **native secure MCP exposure** via named exposure
profiles (`action-server start --expose --expose-profile <profile>`), as well
as legacy quick-tunnel compatibility (`action-server start --expose` without
`--expose-profile`).

### Native secure MCP exposure (recommended)

Native exposure runs in **one Runtime process with two listening surfaces**:

- The local Runtime port continues to serve the local UI, REST API, and admin
  endpoints.
- `--expose --expose-profile <name>` mounts a dedicated loopback ASGI listener
  (`127.0.0.1` or `::1`) that serves **only** `/mcp` (plus RFC 9728 protected
  resource metadata at `/.well-known/oauth-protected-resource` and
  `/.well-known/oauth-protected-resource/mcp` in `oauth-resource-server` mode;
  those discovery routes are omitted in `cloudflare-access` mode where
  Cloudflare Access owns edge discovery).
- The public exposure listener strictly excludes `/config`, `/api/*`,
  `/artifacts`, `/oauth2/*`, `/docs`, `/openapi.json`, WebSockets, and native
  Canvas, Task, Work-Item, and Decision methods.

#### 1. Configure a reusable provider connection

`expose setup` validates prerequisites and saves a connection record under
`$ACTIONS_HOME/exposure/connections/` without publishing any endpoint:

```bash
action-server expose setup <connection> \
  --provider {cloudflare,static} \
  --hostname-base <domain> \
  [--email <approved-email>] \
  [--account-id <id>] \
  [--zone-id <id>] \
  [--token-file <0600-path> | --token-env <ENV_VAR>] \
  [--adopt-tunnel <name-or-id>] \
  [--spawn-connector] \
  [--allowed-redirect-uri <uri>] \
  [--allow-loopback-callback] \
  [--cloudflared-path <path>] \
  [--install-cloudflared --cloudflared-url <https-url> --cloudflared-sha256 <64-hex>] \
  [--no-input] [--json]
```

Runtime does not auto-download `cloudflared` by default. Supply an installed
`cloudflared >= 2025.4.0` on `PATH` (or via `--cloudflared-path`), or opt in
explicitly with `--install-cloudflared`, `--cloudflared-url`, and
`--cloudflared-sha256` to install a hash-verified binary under
`$ACTIONS_HOME/bin`.

#### 2. Create and activate an exposure profile

Create a profile on first run by passing `--create-profile` and
`--connection`:

```bash
action-server start --expose --expose-profile <profile> \
  --create-profile --connection <conn> \
  [--expose-package <package>] \
  --expose-capabilities <cap>[,<cap>...] \
  [--expose-hostname <hostname>] \
  [--expose-port <port>] \
  [--expose-auth-mode {cloudflare-access,static-bearer,oauth-resource-server}] \
  [--expose-oauth-config <path>] \
  [--ttl 2h | --persistent] \
  [--cleanup retain|destroy] \
  [--no-input]
```

- `--ttl` sets a bounded lease duration (default `2h`); `--persistent` keeps
  exposure active for the foreground Runtime lifetime. The two flags are
  mutually exclusive.
- `--cleanup retain` (default) keeps reusable provider resources across stops;
  `--cleanup destroy` marks the profile disposable.
- Cloudflare profiles require Access. For an existing remote-managed tunnel,
  pass `--adopt-tunnel` during setup. The running external connector must
  reach the selected loopback port. Choose a dedicated unused hostname.
  Adoption does not transfer ownership of an existing Access app or DNS record.
- Select capabilities explicitly by name. A saved profile rejects a replacement
  package ID even when the display name matches.

For a separate OAuth issuer, use a `static` connection with your own HTTPS
ingress to the dedicated listener. Set `--expose-auth-mode oauth-resource-server`
and `--expose-oauth-config oauth.json` during creation. Route the MCP path and
both protected-resource metadata paths to this listener. Keep the main
Runtime port private. The JSON contains only public trust configuration.

```json
{
  "issuer": "https://id.example.org",
  "jwks_url": "https://id.example.org/keys",
  "audience": "https://reports.example.org/mcp",
  "resource": "https://reports.example.org/mcp",
  "authorization_servers": ["https://id.example.org"],
  "required_scopes": ["reports.read"]
}
```

Use the exact MCP endpoint for both audience and resource. The authorization
server must issue supported signed JWTs. Warm starts use the saved settings.

#### 3. Warm daily reuse

Once created, reactivate a saved profile directly:

```bash
action-server start --expose --expose-profile <profile> [--ttl 2h]
```

#### 4. Connect a client, inspect status, and manage lifecycle

```bash
# Show MCP endpoint URL, capability pins, and client setup recipe
action-server expose connect --profile <profile> \
  --client {chatgpt,codex,executor,generic} [--json]

# Inspect profile or activation status (read-only)
action-server expose status [--profile <profile>] [--json]

# Close remote exposure while keeping the local Runtime alive
action-server expose stop [--profile <profile>] [--json]

# Review and approve capability contract changes across enabled packages
action-server expose update --profile <profile> \
  [--capabilities <cap> ...] [--approve-diff] [--datadir <dir>] [--no-input] [--json]

# Manage Cloudflare Access first-person enrollment
action-server expose enrollment --profile <profile> \
  {status,open,approve,revoke,reset} [--ttl 10m] [--subject <subject>] [--json]

# Inspect or retry persisted recovery/cleanup steps
action-server expose reconcile --profile <profile> \
  [--plan] [--token-file <path>] [--token-env <ENV_VAR>] [--json]

# Fail-closed removal of owned exposure resources and local secrets
action-server expose teardown --profile <profile> \
  [--plan] [--token-file <path>] [--token-env <ENV_VAR>] [--json]
```

#### Safe existing tunnel adoption (`--adopt-tunnel`)

When adopting an existing Cloudflare named tunnel via
`--adopt-tunnel <name-or-id>`:

- Runtime verifies the tunnel uses remote configuration
  (`config_src=cloudflare`) and rejects locally managed tunnels.
- Adoption defaults to `external_connector=True` so an already-running shared
  connector is never duplicated and unrelated ingress rules are preserved
  verbatim (pass `--spawn-connector` only if Runtime should spawn its own
  connector for that tunnel).
- The adopted tunnel is marked `owned=False` (borrowed): `expose teardown`
  removes only owned ingress/DNS/Access resources and never deletes or
  disconnects the adopted tunnel or its unrelated rules.

#### Client interoperability

- **ChatGPT Developer Mode**: Requires OAuth 2.1 with PKCE
  (`cloudflare-access` or `oauth-resource-server`). Static Bearer
  (`static-bearer`) is unsupported by ChatGPT Developer Mode.
- **Codex CLI**: Supports OAuth 2.1 via `codex mcp add` and `codex mcp login`
  with `mcp_oauth_callback_port` in `~/.codex/config.toml`, or static Bearer
  via `bearer_token_env_var` (never write raw bearer secrets into
  `~/.codex/config.toml`).
- **Executor**: Supports Streamable HTTP with RFC 9728 OAuth discovery or
  `Authorization: Bearer` loaded from an environment variable.
- **Generic clients**: Use Streamable HTTP with
  `Accept: application/json, text/event-stream`, `Content-Type: application/json`,
  and `MCP-Protocol-Version`.

> **Verification boundary:** Local source, loopback, and real-subprocess tests
> exercise the native exposure listener, verifiers, store, and CLI workflows
> offline. Live Cloudflare account, ChatGPT Developer Mode, and Codex CLI
> Gate 0 interoperability and native Windows qualification remain separate
> live/platform gates (see `docs/design/mcp-authorization-draft.md`).

#### Credentials and secret storage

- Exposure records and secrets are stored privately under
  `$ACTIONS_HOME/exposure/` (`0o700` directories, `0o600` regular files,
  rejecting symlinks and reparse points).
- Profile bearer credentials (`bearer_secret_ref`) are stored separately from
  tunnel connector tokens (`connector_secret_ref`) and separately from the
  local Runtime installation API key.
- Managed Cloudflare connectors receive tunnel tokens via `--token-file` in a
  scrubbed child environment (`cloudflared >= 2025.4.0`), never on the command
  line or via inherited operator tokens.
- Never store Cloudflare API tokens, exposure secret files, or
  `$ACTIONS_HOME/exposure` inside an Action Package. Package build and snapshot
  guards (`private_roots`) refuse packaging when configured or saved exposure
  credential files resolve inside a package root.

---

### Legacy `--expose` and standalone `expose start` compatibility

To expose a local running action server through the legacy quick-tunnel path,
run `action-server start --expose` without `--expose-profile`, or manage a
standalone tunnel directly with `action-server expose providers|start|status|stop`.

The legacy path selects an available installed HTTPS tunnel provider
(`localhost.run` or `cloudflare` via `ssh`/`cloudflared` on `PATH`; Runtime
does not auto-download third-party tunnel binaries). Use `--expose-provider`
to choose `localhost.run` or `cloudflare` explicitly. Plain-HTTP providers such
as `bore` are disabled and rejected because public exposure requires HTTPS.
Quick-tunnel URLs are provider-owned, temporary, and not guaranteed to remain
stable after the server stops.

When an API key is enabled, legacy `action-server start --expose` verifies that
the public endpoint reports the current Runtime identity, rejects an
unauthenticated MCP initialize, and accepts an authenticated MCP initialize
before printing the public URL. This check makes no action call and is specific
to the legacy startup path; it does not set the separate persisted standalone
`expose start/status` lifecycle to ready. Local synthetic transport tests do
not verify a live tunnel, provider availability, public TLS, or native
Windows/macOS CI.

Cloudflare quick tunnels forward to the requested local port, have temporary
URLs, and do not support SSE. A legacy configured Cloudflare tunnel uses
`CLOUDFLARE_TUNNEL_TOKEN` and requires an HTTPS `CLOUDFLARE_TUNNEL_URL`;
configure that tunnel's ingress in Cloudflare to reach the intended local
server and port, because the legacy named-tunnel command does not set or verify
its origin target. Starting the connector and recording a URL do not prove that
the public edge is ready or points to this server; standalone
`expose start/status` reports `starting` with edge readiness unverified.

#### Legacy API key authentication

For local and legacy-exposed routes, pass `--api-key=<api key>` to
`action-server start`. If `--api-key` is omitted with legacy `--expose`, an API
key is automatically generated and saved in `datadir/.api_key`.

When an API key is enabled, include the header on requests (excluding
`/openapi.json`):

```text
Authorization: Bearer <api-key>
```

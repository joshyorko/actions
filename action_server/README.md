# Actions Runtime (Action Server)

`actions-runtime` is the canonical community PyPI distribution for the **Action Server**. It provides the `action-server` command and the `actions.server` module for serving Python functions to AI agents through MCP and OpenAPI.

A `tool` or `action` is a Python function with declared inputs and outputs served by the Action Server. The server also manages the action lifecycle and provides full run traceability.

## 1. Install Action Server

Install the canonical community distribution:

```sh
python -m pip install actions-runtime
```

This installs the `action-server` command in the active Python environment.

### Standalone release binaries

The standalone binaries are an alternative compatibility path when a Python environment is not wanted. Release binaries ship for Linux x86-64, Linux ARM64, and Windows x86-64 (macOS binaries and wheels are paused; older releases remain unchanged). Binaries are unsigned and are not publisher-signed or notarized.

#### For Linux (x86-64)

```sh
curl -fL -o action-server https://github.com/joshyorko/actions/releases/download/actions-runtime-1.3.0/actions-runtime-1.3.0-linux64
chmod a+x action-server

# Add to PATH or move to a folder that is in PATH
sudo mv action-server /usr/local/bin/
```

#### For Linux (ARM64)

```sh
curl -fL -o action-server https://github.com/joshyorko/actions/releases/download/actions-runtime-1.3.0/actions-runtime-1.3.0-linux-arm64
chmod a+x action-server
sudo mv action-server /usr/local/bin/
```

#### For Windows (x86-64)

```sh
curl -fL -o action-server.exe https://github.com/joshyorko/actions/releases/download/actions-runtime-1.3.0/actions-runtime-1.3.0-windows64.exe

# Add to PATH or move to a folder that is in PATH
setx PATH=%PATH%;%CD%
```

## 2. Run your first MCP tool

```sh
# Bootstrap a new project using this template.
# You'll be prompted for the name of the project (directory):
action-server new

# Start Action Server
cd my-project
action-server start
```

👉 You should now have an Action Server running locally at: [http://localhost:8080](http://localhost:8080), so open that in your browser and the web UI will guide you further.

### MCP compatibility

`/mcp` supports the MCP `2026-07-28` per-request contract through the Python
MCP SDK v2. Clients use `server/discover` and then send calls without an
`initialize`/`initialized` exchange or `Mcp-Session-Id`. The legacy `/sse`
endpoint and initialization/session-era compatibility path are intentionally
not provided.

## What do you need in your Action Package

An `Action Package` is currently defined as a local folder that contains at least one Python file containing an action entry point (a Python function marked with `@action` -decorator from `actions`).

The `package.yaml` file is required for specifying the Python environment and dependencies for your Action ([RCC](https://github.com/joshyorko/rcc/) will be used to automatically bootstrap it and keep it updated given the `package.yaml` contents).

> Note: the `package.yaml` is optional if the action server is not being used as a standalone (i.e.: if it was pip-installed it can use the same python environment where it's installed).

### Community RCC Fork

This Action Server uses the **joshyorko/rcc v18.20.0** community fork, which provides:
- **Faster startup** - no proprietary cloud service calls
- **Official sources** - downloads micromamba directly from conda-forge instead of Robocorp CDN
- **Decoupled infrastructure** - works fully offline after initial environment bootstrap
- **Security hardening** - includes upstream archive extraction and TLS fixes, built with Go 1.25.7

Environment caching means subsequent startups are near-instant once the holotree is built.

### Bootstrapping a new Action

Start new projects with:

`action-server new`

Note: the `action-server` executable should be automatically added to your Python installation after `pip install actions-runtime`; if it was not, use `python -m actions.server` instead.

After creating the project, it's possible to serve the actions under the current directory with:

`action-server start`

For example: When running `action-server start`, the action server will scan for existing actions under the current directory, and it'll start serving those.

After it's started, it's possible to access the following URLs:

- `/index.html`: UI for the Action Server.
- `/openapi.json`: Provides the openapi spec for the action server.
- `/docs`: Provides access to the APIs available in the server and a UI to test it.

## Robot run artifacts

After a Robot task exits, Runtime retains regular files from its configured
`artifactsDir`, or `output` when absent, including failure diagnostics. List
them at `/api/runs/{run_id}/artifacts` and download them through the existing
artifact endpoints with your configured Runtime credentials.

Collection captures the trusted output tree as it exists at task completion.
Pre-existing files can be included. Avoid concurrent writers while Runtime
collects the files; collection does not provide an atomic tree snapshot or
prove which invocation created them. Later source changes do not alter the
retained copies.

Output roots must be canonical relative paths inside the Robot package.
Runtime rejects links, hardlinks, special files, portable-name collisions and
reserved names such as `env.json` and `__action_server_*`. Limits are 50 MiB per
file, 500 MiB total, 10,000 entries and depth 32. A collection error marks the
Run failed and preserves its console and any complete files already retained.
The selected Robot configuration must fit within 64 KiB.

## Documentation

Explore our [docs](https://github.com/joshyorko/actions/tree/community/action_server/docs) for extensive documentation.

## Changelog

Clean-break Actions Runtime releases and `actions-runtime-*` tags use the
[Actions Runtime changelog](./docs/ACTIONS_RUNTIME_CHANGELOG.md). The historical
[Action Server changelog](https://github.com/joshyorko/actions/blob/community/action_server/docs/CHANGELOG.md)
is retained for the older `action-server-v1.2.x` delivery line.

## Maintainer and attribution

Maintained by Joshua Yorko. Upstream copyright and license attribution is preserved in
[NOTICE.md](https://github.com/joshyorko/actions/blob/community/NOTICE.md) and
[LICENSE](https://github.com/joshyorko/actions/blob/community/LICENSE).

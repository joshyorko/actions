# Action Templates

These community templates help you create Python action packages for the [Actions Runtime](../README.md#quickstart) and its Action Server. See the [Action Server guide](../action_server/README.md) and [Actions library guide](../actions/README.md) for current product documentation.

## Quickstart

Follow the [Actions Runtime quickstart](../README.md#quickstart) to install the server, create a project, and run it.

## Embedded starter templates

`action-server new` ships eight offline starter templates bundled inside Actions Runtime (`action_server/src/actions/server/templates/action-templates.yaml`):

- `minimal` — Bare-bones starting template.
- `basic` — Offline word-count action using Actions Core.
- `advanced` — Extended configuration features of Actions.
- `canvas-query` — Local typed Action rendered in the Canvas MCP App View.
- `mcp-v2-showcase` — Local example of the stateless core MCP protocol.
- `uv-native` — Minimal typed Action using RCC-managed Python and UV without Conda channels.
- `rattler-uv` — Typed Action using a named RCC channel for native packages and UV for PyPI.
- `workflow-producer-consumer` — Producer-consumer workflow pattern using work items.

`canvas-first-boot` is an isolated host-integration fixture and is intentionally excluded from the default embedded `action-server new` manifest. Additional templates can be refreshed explicitly from a trusted external catalog when online or used offline from a cached catalog.

## Dependency management

Add project dependencies to its `package.yaml` file.

See the [package.yaml guide](../action_server/docs/guides/01-package-yaml.md) for environment and dependency configuration.

The `uv-native` template uses RCC's guarded `uv-runtime` + `uv` providers and
does not require a Conda channel. The `rattler-uv` template composes a named
operator-configured RCC channel with a pinned PyPI layer. See each template's
README and keep channel URLs, credentials, and TLS settings in operator-owned
RCC configuration.

Use any editor for the generated Python project. Run and test actions through the Action Server using the instructions in the [quickstart](../README.md#quickstart).

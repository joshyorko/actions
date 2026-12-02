# Action Templates

These community templates help you create Python action packages for the [Actions Runtime](../README.md#quickstart) and its Action Server. See the [Action Server guide](../action_server/README.md) and [Actions library guide](../actions/README.md) for current product documentation.

## Quickstart

Follow the [Actions Runtime quickstart](../README.md#quickstart) to install the server, create a project, and run it.

## Dependency management

Add project dependencies to its `package.yaml` file.

See the [package.yaml guide](../action_server/docs/guides/01-package-yaml.md) for environment and dependency configuration.

The `uv-native` template uses RCC's guarded `uv-runtime` + `uv` providers and
does not require a Conda channel. The `rattler-uv` template composes a named
operator-configured RCC channel with a pinned PyPI layer. See each template's
README and keep channel URLs, credentials, and TLS settings in operator-owned
RCC configuration.

Use any editor for the generated Python project. Run and test actions through the Action Server using the instructions in the [quickstart](../README.md#quickstart).

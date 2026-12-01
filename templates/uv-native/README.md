# UV Native Action

This template uses RCC's guarded `uv-runtime` + `uv` provider plan. Python and
the exact `actions-core` pin are resolved without a Conda channel.

```sh
action-server start
```

The `echo` Action accepts and returns a typed string. Run the package using an
Actions Runtime that bundles RCC v18.20.0 or newer with the provider-plan
contract.

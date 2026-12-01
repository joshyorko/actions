# Rattler + UV Action

The first layer resolves Python and `zlib` using the RCC channel alias
`approved-default`; the second installs the exact PyPI `actions-core` pin with
UV. Before building, an operator must map that alias to an approved channel in
RCC configuration. Keep the HTTPS URL, credentials, CA policy, and proxy
settings in the operator profile, not this package file. RCC keeps TLS
verification enabled and fails rather than silently switching providers.

Micromamba is another supported first-layer provider for packages that require
Conda link scripts. This example chooses Rattler so native and PyPI packages
remain in separate ordered layers.

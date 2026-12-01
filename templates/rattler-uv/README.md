# Rattler + UV Action

The first layer resolves Python and `zlib` using the named `conda-forge`
channel. The second installs the exact PyPI `actions-core` pin with UV.
To use a private channel, select its configured name, such as
`approved-default`, and configure the channel endpoint in RCC.
Keep the HTTPS URL, credentials, CA policy, and proxy
settings in the operator profile, not this package file. RCC keeps TLS
verification enabled and fails rather than silently switching providers.

Micromamba is another supported first-layer provider for packages that require
Conda link scripts. This example chooses Rattler so native and PyPI packages
remain in separate ordered layers.

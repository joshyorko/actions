## Tools caches

During regular operation of the action server, it uses `rcc`, to manage
environments, which in turn uses other tools (such as `micromamba`, `pip` or `uv`)
and each of those tools can create caches so that rebuilding an environment
is faster (so, for instance, if some library as `playwright` is downloaded
once, asking for the same version a second time will not need to redownload it).

These caches are great in general on a developers machine, but when doing an
actual deployment where the `package.yaml` will be static and the same environment
will be used over and over again, such cache files are not needed and they can
waste precious space.

Given that, the action server has a command:

`action-server env clean-tools-caches`

Which can be used to remove such caches (while still keeping all of the existing
environments in place).

Note that if a new environment is requested (which is the case when the 
`package.yaml` contents change or a new package is imported), then the
caches will be rebuilt (and the command to clean the caches would need to
be called again). 

## RCC network and certificate profiles

Actions and Robots use separate RCC homes. `ACTIONS_HOME` selects the Actions
home and `ROBOTS_HOME` selects the Robots home; each selected home is passed to
RCC as `ROBOCORP_HOME`. A profile imported into one home is not automatically
available to the other.

Inspect the effective profile before changing it:

```bash
action-server env profile status --target actions --json
action-server env profile status --target robots --json
```

The status output includes the target, effective home, RCC executable and
version, active profile, `verify-ssl`, and `ssl-no-revoke`. It omits proxy
credentials and certificate bundle contents.

Import an approved profile into only the affected home:

```bash
action-server env profile import --target robots --filename approved-profile.yaml
action-server env profile status --target robots --json
```

Use an RCC profile export with a unique top-level `name` field. The name must
start with a letter or digit and may contain letters, digits, underscores,
periods, spaces and hyphens. The maximum profile size is 8 MiB.
Import does not activate the profile unless `--switch` is supplied.
Activation requires a matching `settings.meta.name`. If the profile defines
`settings.certificates`, explicitly set `verify-ssl: true`. To activate
an already imported profile, use
`action-server env profile switch --target robots --name PROFILE`. Keep
certificate verification enabled; do not use cache cleanup or disabled TLS
verification as the first response to a certificate error. Profile files may
contain private proxy or certificate paths and must stay outside source control.


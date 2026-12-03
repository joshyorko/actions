# Disposable Floci recovery lane

This optional lane provisions a real Floci DocumentDB cluster using the local
AWS Query protocol and discovers its MongoDB wire endpoint from
`DescribeDBClusters`. It uses synthetic credentials, a task-unique internal
Docker network, an unpublished Floci API port, a namespaced persistent volume,
and uniquely identified resources. It does not contact AWS.

## What this lane proves

The verifier pins the official Floci 2.6.0 image and the MongoDB 7.0 image
configured by Floci's DocumentDB service. The platform digests below were
resolved from Docker Registry manifests on 2026-12-02; the verifier has no
floating tags and refuses to pull implicitly.

| Platform | Floci 2.6.0 | MongoDB 7.0 |
|---|---|---|
| Linux amd64 | `sha256:a65fabf970a29acbb207df43153335c3b8eb6bd44bd524f2b7758ca3b7c51f2f` | `sha256:b0a2eaadfed52aa4dab7b84d324f8d7ca3c6989793695aa9e05c81fe282642b0` |
| Linux arm64 | `sha256:036f7034a394e45e87996ec101de682e220d08d1e97e089f16f690c330c2d9d0` | `sha256:73833ef4e14bb6838e0225c081ce83c38f6d9e604fc608929010ccd54a0a0818` |

## Run the release verification fixture

From a Linux checkout with Python 3.12, Poetry and an owned local Docker
Engine on `/var/run/docker.sock`, run:

```sh
python work-items/scripts/verify_floci_recovery.py --pull-images --evidence-dir /absolute/empty/evidence
```

The harness builds an SDK wheel when called without `--wheel`. The Work Items
Release workflow passes its already-built distribution with `--wheel PATH`.
Both paths install the wheel, the pinned test driver, boto3 and pytest into a
temporary Python environment. The harness checks the installed distribution’s
origin and wheel digest before using the SDK. Floci and boto3 are test-only.

For the opt-in Linux Dev Container, run the following from a fresh clone on
the Docker host with the Dev Container CLI installed:

```sh
export FLOCI_DOCKER_GID="$(stat -c %g /var/run/docker.sock)"
export FLOCI_DOCKER_CLI="$(readlink -f "$(command -v docker)")"
devcontainer up --workspace-folder . --config .devcontainer/floci/devcontainer.json
devcontainer exec --workspace-folder . --config .devcontainer/floci/devcontainer.json \
  python work-items/scripts/verify_floci_recovery.py --pull-images --evidence-dir /tmp/work-items-floci
```

This opt-in container grants its user access to the host Docker socket and
shares the host network to reach the internal fixture bridge. Use a disposable
development host or CI runner. The default Dev Container has neither grant.

## Reading the receipt

The fixture signs boto3 requests with explicit synthetic credentials and
disables ambient credential files, metadata and proxies. It calls CreateDBCluster
and DescribeDBClusters on the attempt-owned Floci address. The Mongo endpoint
and port must come from DescribeDBClusters and the inspected container must
match the attempt, account, region and internal network. The fixture publishes
no host ports. It writes a synthetic record, restarts the control plane in
persistent mode, rediscovers the cluster, checks its data, and opens the SDK
adapter. It exercises ordinary Work Item writes/readback and attempts recovery
enrollment on a fresh input queue.

A passing provisioning lane records `PROVISIONED_RECOVERY_UNSUPPORTED` when
the SDK rejects standalone MongoDB. Transaction-capable replica-set endpoints
must pass the shared MongoDB recovery cases, including the 111-item manifest
and replay/acknowledgment crash windows. Unexpected topology acceptance, failed
checks and retained fixture resources fail verification. The publish job depends
on this verification job. Inspect the retained receipt for the image digests,
wheel SHA-256, topology, persistence and cleanup.

Floci 2.6.0 configures the MongoDB image, network and mock flag. Its DocumentDB
container builder starts one mongod with the image defaults, offers no replica-set
command or external cluster attachment, and owns container recreation during
restore. The direct replica-set suite remains the transactional MongoDB gate.
Native DocumentDB TLS enforcement, IAM authentication, failover and global
cluster behavior require separate qualification. See the
[tagged service guide](https://github.com/floci-io/floci/blob/2.6.0/docs/services/docdb.md),
[tagged container builder](https://github.com/floci-io/floci/blob/2.6.0/src/main/java/io/floci/aws/services/docdb/container/DocDbContainerManager.java)
and [native owner-run procedure](recovery.md#owner-run-native-acceptance).

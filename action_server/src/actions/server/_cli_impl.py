import argparse
import logging
import os.path
import sys
import typing
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional, Sequence, Union

from termcolor import colored

from actions.server._protocols import IBeforeStartCallback
from actions.server.vendored_deps.termcolors import bold_red

from . import __version__
from ._errors_action_server import ActionServerValidationError
from ._protocols import (
    ArgumentsNamespace,
    ArgumentsNamespaceBaseImportOrStart,
    ArgumentsNamespaceDatadir,
    ArgumentsNamespaceDownloadRcc,
    ArgumentsNamespaceImport,
    ArgumentsNamespaceRequiringDatadir,
    ArgumentsNamespaceStart,
)

if typing.TYPE_CHECKING:
    from actions.server._database import Database
    from actions.server._rcc import Rcc

    from ._settings import Settings

log = logging.getLogger(__name__)


def _unfinished_legacy_runs(db):
    """Preserve admitted Runs for explicit fenced recovery after restart."""
    from ._models import Run, RunStatus

    return db.all(
        Run,
        where="status IN (?, ?) AND NOT EXISTS (SELECT 1 FROM run_pin p WHERE p.run_id=run.id)",
        values=[RunStatus.NOT_RUN, RunStatus.RUNNING],
    )


def _add_skip_lint(parser, defaults):
    parser.add_argument(
        "--skip-lint",
        default=False,
        help="Skip `@action` linting when an action is found (by default any "
        "`@action` is linted for errors when found).",
        action="store_true",
    )


def _add_whitelist_args(parser, defaults):
    parser.add_argument(
        "--whitelist",
        default="",
        help="Allows whitelisting the actions/packages to be used",
    )


def str2bool(v):
    if isinstance(v, bool):
        return v
    if v.lower() in ("yes", "true", "t", "y", "1"):
        return True
    elif v.lower() in ("no", "false", "f", "n", "0"):
        return False
    else:
        raise argparse.ArgumentTypeError("Boolean value expected.")


def _worker_startup_timeout(value: str) -> float:
    try:
        timeout = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(
            "Worker startup timeout must be a number."
        ) from error
    if not 1.0 <= timeout <= 300.0:
        raise argparse.ArgumentTypeError(
            "Worker startup timeout must be between 1 and 300 seconds."
        )
    return timeout


def _add_start_server_command(command_parser, defaults):
    from actions.server._cli_helpers import add_data_args, add_verbose_args

    start_parser = command_parser.add_parser(
        "start",
        help=(
            "Starts the Actions Runtime (importing the actions in the "
            "current directory by default)."
        ),
    )

    start_parser.add_argument(
        "-a",
        "--address",
        default=defaults["address"],
        help="Server address (default: %(default)s)",
    )
    start_parser.add_argument(
        "-p",
        "--port",
        type=int,
        default=defaults["port"],
        help="Server port (default: %(default)s)",
    )
    start_parser.add_argument(
        "--expose",
        action="store_true",
        help="Expose the server to the world",
    )
    start_parser.add_argument(
        "--server-url",
        help=(
            "Explicit server url to be defined in the OpenAPI spec 'servers' section. "
            "Defaults to the localhost url."
        ),
        default=None,
    )
    start_parser.add_argument(
        "--cors-allow-origin",
        dest="cors_allow_origins",
        action="append",
        metavar="ORIGIN",
        default=list(defaults["cors_allow_origins"]),
        help=(
            "Allow a browser Origin for credentialed CORS and WebSocket handshakes. "
            "May be repeated; origins must be explicit http(s) scheme/host/port "
            "values without credentials, paths, queries, or fragments."
        ),
    )
    start_parser.add_argument(
        "--expose-provider",
        dest="expose_provider",
        choices=["auto", "localhost.run", "bore", "cloudflare"],
        default="auto",
        help=(
            "Tunnel provider for legacy --expose. Options: auto (try HTTPS providers in order), "
            "localhost.run (SSH-based HTTPS), bore (plain HTTP, disabled), "
            "cloudflare (cloudflared HTTPS). "
            "(default: %(default)s)"
        ),
    )
    start_parser.add_argument(
        "--expose-profile",
        dest="expose_profile",
        metavar="PROFILE",
        default=None,
        help=(
            "Activate a saved native secure MCP exposure profile on a dedicated "
            "isolated loopback listener (requires --expose)."
        ),
    )
    start_parser.add_argument(
        "--create-profile",
        dest="expose_create_profile",
        action="store_true",
        default=False,
        help=(
            "Authorize creating a new exposure profile (and dedicated provider "
            "resources) when --expose-profile does not exist yet."
        ),
    )
    start_parser.add_argument(
        "--connection",
        dest="expose_connection",
        metavar="CONNECTION",
        default=None,
        help="Saved provider connection name to use with --create-profile.",
    )
    start_parser.add_argument(
        "--expose-package",
        dest="expose_package",
        metavar="PACKAGE",
        default=None,
        help="Explicit Action Package name to bind when creating an exposure profile.",
    )
    start_parser.add_argument(
        "--expose-capabilities",
        dest="expose_capabilities",
        action="append",
        metavar="CAPABILITY",
        default=None,
        help=(
            "Explicit capability name(s) (repeatable or comma-separated) to "
            "publish when creating an exposure profile."
        ),
    )
    start_parser.add_argument(
        "--expose-hostname",
        dest="expose_hostname",
        metavar="HOSTNAME",
        default=None,
        help="Explicit public HTTPS hostname override for --create-profile.",
    )
    start_parser.add_argument(
        "--expose-port",
        dest="expose_port",
        type=int,
        metavar="PORT",
        default=None,
        help="Explicit loopback listener port to persist for --create-profile.",
    )
    start_parser.add_argument(
        "--ttl",
        dest="expose_ttl",
        metavar="DURATION",
        default=None,
        help=(
            "Temporary exposure lease duration (e.g. '30m', '2h', '3600s'; "
            "default: 2h). Cannot be combined with --persistent."
        ),
    )
    start_parser.add_argument(
        "--persistent",
        dest="expose_persistent",
        action="store_true",
        default=False,
        help=(
            "Keep the exposure profile active for the lifetime of this foreground "
            "Runtime without an automatic lease TTL. Cannot be combined with --ttl."
        ),
    )
    start_parser.add_argument(
        "--cleanup",
        dest="expose_cleanup",
        choices=("retain", "destroy"),
        default="retain",
        help=(
            "Profile cleanup policy on stop/expiry: 'retain' keeps reusable "
            "resources (default); 'destroy' marks the profile disposable."
        ),
    )
    start_parser.add_argument(
        "--expose-auth-mode",
        dest="expose_auth_mode",
        choices=("cloudflare-access", "static-bearer", "oauth-resource-server"),
        default=None,
        help="Explicit authentication mode override for --create-profile.",
    )
    start_parser.add_argument(
        "--expose-oauth-config",
        type=Path,
        metavar="PATH",
        default=None,
        help="Public OAuth resource-server JSON configuration for --create-profile.",
    )
    start_parser.add_argument(
        "--no-input",
        dest="expose_no_input",
        action="store_true",
        default=False,
        help="Disable interactive prompts and browser launches during exposure setup.",
    )
    start_parser.add_argument(
        "--api-key",
        dest="api_key",
        help=(
            'Adds authentication. Pass it as `{"Authorization": "Bearer <API_KEY>"}` '
            "header. Pass `--api-key None` to disable authentication."
        ),
        default=None,
    )
    start_parser.add_argument(
        "--actions-sync",
        type=str2bool,
        help=(
            "By default the actions will be synchronized (added/removed) given the "
            "directories provided (if not specified the current directory is used). To "
            "start without synchronizing it's possible to use `--actions-sync=false`"
        ),
        default=True,
    )
    start_parser.add_argument(
        "--dir",
        metavar="PATH",
        help="By default, when starting, actions will be collected from the current "
        "directory to serve, but it's also possible to use `--dir` to load actions "
        "from a different directory",
        action="append",
    )
    _add_skip_lint(start_parser, defaults)
    start_parser.add_argument(
        "--min-processes",
        type=int,
        help=(
            "The minimum number of action processes that should always be kept alive, "
            "ready to process any incoming request."
        ),
        default=2,
    )
    start_parser.add_argument(
        "--max-processes",
        type=int,
        help=(
            "The maximum number of processes that may be created to handle the actions."
        ),
        default=20,
    )
    start_parser.add_argument(
        "--reuse-processes",
        action="store_true",
        help=(
            "By default actions are run once and then after the action runs the "
            "process that ran the action exits. This can be changed by using "
            "--reuse-processes. With this flag, after running the action instead of "
            "exiting the process will be available to run another action in the same "
            "process (note that in this case care must be taken so that memory leakage "
            "does not happen in the action and that global state from one run does not "
            "interfere with a subsequent run)."
        ),
    )
    start_parser.add_argument(
        "--worker-startup-timeout",
        type=_worker_startup_timeout,
        default=defaults["worker_startup_timeout"],
        metavar="SECONDS",
        help=(
            "Maximum seconds to wait for an action worker to connect during startup "
            "(1-300, default: %(default)s)."
        ),
    )

    start_parser.add_argument(
        "--full-openapi-spec",
        action="store_true",
        help="By default, the public OpenAPI specification will include only endpoints to run "
        "individual actions and omit all other endpoints. With this flag, all endpoints "
        "available will be defined in the public OpenAPI specification.",
    )

    start_parser.add_argument(
        "--auto-reload",
        action="store_true",
        help="When specified changes to Action Packages will be automatically picked up by the Action Server.",
    )

    start_parser.add_argument(
        "--mcp-catalog-mode",
        choices=("full", "compact"),
        default="full",
        help=(
            "Use the full MCP tool listing by default, or opt in to compact discovery "
            "with catalog search/describe/call for ordinary Actions."
        ),
    )

    start_parser.add_argument(
        "--parent-pid",
        type=int,
        help=(
            "The parent pid for the action server (when the parent pid exits, the action server will automatically exit)."
        ),
        default=0,
    )

    start_parser.add_argument(
        "--https",
        action="store_true",
        help="Starts the action server using https. If no certificate is provided, a self "
        "signed certificate will be created and used.",
    )

    start_parser.add_argument(
        "--ssl-self-signed",
        action="store_true",
        help="When using `--https`, a self-signed certificate will be created and used.",
    )

    start_parser.add_argument(
        "--ssl-keyfile",
        metavar="PATH",
        help="When using `--https` can be used to specify the key file containing the private key for the SSL.",
        nargs="?",
    )

    start_parser.add_argument(
        "--ssl-certfile",
        metavar="PATH",
        help="When using `--https` can be used to specify the certificate (which contains the public key for the SSL).",
        nargs="?",
    )

    start_parser.add_argument(
        "--oauth2-settings",
        metavar="PATH",
        help="A yaml file with the OAuth2 settings with a mapping from the provider name to the provider information (such as clientId and clientSecret).",
        nargs="?",
    )

    # Distributed mode arguments (Redis)
    start_parser.add_argument(
        "--redis-url",
        metavar="URL",
        help="Redis URL for distributed mode. Example: redis://localhost:6379. "
        "Can also be set via REDIS_URL or ACTION_SERVER_REDIS_URL environment variables. "
        "When Redis is available, distributed features (job queue, horizontal scaling) are auto-enabled.",
        default=None,
    )
    start_parser.add_argument(
        "--redis-password",
        metavar="PASSWORD",
        help="Redis password for authentication. Can also be set via ACTION_SERVER_REDIS_PASSWORD "
        "environment variable.",
        default=None,
    )
    start_parser.add_argument(
        "--artifact-storage-backend",
        choices=("local", "shared-filesystem"),
        default="local",
        help="Artifact storage backend. Shared filesystem requires --artifact-storage-root.",
    )
    start_parser.add_argument(
        "--artifact-storage-root",
        metavar="PATH",
        type=Path,
        default=None,
        help="Root directory for artifact storage; required by shared-filesystem.",
    )

    add_data_args(start_parser, defaults)
    _add_kill_lock_holder_args(start_parser, defaults)
    add_verbose_args(start_parser, defaults)
    _add_whitelist_args(start_parser, defaults)


def _add_expose_command(command_parser):
    from actions.server._cli_helpers import (
        add_data_args,
        add_json_output_args,
        add_verbose_args,
    )
    from actions.server._settings import Settings

    defaults = Settings.defaults()
    expose_parser = command_parser.add_parser(
        "expose", help="Configure, inspect, and manage native MCP exposure and tunnels"
    )
    expose_subparsers = expose_parser.add_subparsers(
        dest="expose_command", required=True
    )

    providers_parser = expose_subparsers.add_parser(
        "providers", help="List installed tunnel providers and transport security"
    )
    add_json_output_args(providers_parser)

    setup_parser = expose_subparsers.add_parser(
        "setup",
        help="Validate prerequisites and save a reusable exposure provider connection",
    )
    setup_parser.add_argument(
        "connection",
        help="Connection name (lowercase alphanumeric with hyphens, e.g. 'personal')",
    )
    setup_parser.add_argument(
        "--provider",
        required=True,
        choices=["cloudflare", "static"],
        help="Exposure provider to configure ('cloudflare' or 'static').",
    )
    setup_parser.add_argument(
        "--hostname-base",
        default=None,
        help="Base DNS zone/domain for generated hostnames (e.g. 'yorko.io').",
    )
    setup_parser.add_argument(
        "--email",
        dest="approved_email",
        default=None,
        help="Approved human email selector for Cloudflare Access enrollment.",
    )
    setup_parser.add_argument(
        "--account-id",
        default=None,
        help="Explicit Cloudflare account ID (required when multiple accounts exist).",
    )
    setup_parser.add_argument(
        "--zone-id",
        default=None,
        help="Explicit Cloudflare zone ID override.",
    )
    setup_parser.add_argument(
        "--token-file",
        type=Path,
        default=None,
        help="Private 0600 file containing the scoped Cloudflare API token.",
    )
    setup_parser.add_argument(
        "--token-env",
        default=None,
        help="Environment variable name holding the scoped Cloudflare API token.",
    )
    setup_parser.add_argument(
        "--adopt-tunnel",
        default=None,
        metavar="NAME_OR_ID",
        help=(
            "Safely adopt an existing remotely-managed Cloudflare named tunnel "
            "(marked borrowed; unrelated ingress rules are preserved and the tunnel "
            "is never deleted on teardown). Defaults to --external-connector unless "
            "--spawn-connector is passed."
        ),
    )
    connector_group = setup_parser.add_mutually_exclusive_group()
    connector_group.add_argument(
        "--external-connector",
        dest="external_connector",
        action="store_true",
        default=None,
        help=(
            "Expect an external cloudflared connector process to serve the tunnel "
            "(default when --adopt-tunnel is used)."
        ),
    )
    connector_group.add_argument(
        "--spawn-connector",
        dest="spawn_connector",
        action="store_true",
        default=False,
        help=(
            "Explicitly opt in to fetching the connector token and spawning a "
            "managed cloudflared process when using --adopt-tunnel."
        ),
    )
    setup_parser.add_argument(
        "--allowed-redirect-uri",
        dest="allowed_redirect_uris",
        action="append",
        default=None,
        metavar="URI",
        help=(
            "Explicit OAuth DCR redirect URI allowlist entry for Cloudflare Access "
            "(repeatable; defaults to ChatGPT, Codex 127.0.0.1:8787, and Executor callbacks)."
        ),
    )
    setup_parser.add_argument(
        "--allow-loopback-callback",
        dest="allow_any_on_loopback",
        action="store_true",
        default=False,
        help=(
            "Opt in to Cloudflare Access DCR allow_any_on_loopback (default: False; "
            "explicit callback URIs are preferred)."
        ),
    )
    setup_parser.add_argument(
        "--cloudflared-path",
        type=Path,
        default=None,
        help="Explicit path to an installed cloudflared (>= 2025.4.0) binary.",
    )
    setup_parser.add_argument(
        "--install-cloudflared",
        action="store_true",
        default=False,
        help=(
            "Opt-in verified per-user cloudflared download into $ACTIONS_HOME/bin "
            "(requires --cloudflared-url and --cloudflared-sha256)."
        ),
    )
    setup_parser.add_argument(
        "--cloudflared-url",
        default=None,
        help="HTTPS download URL for opt-in --install-cloudflared.",
    )
    setup_parser.add_argument(
        "--cloudflared-sha256",
        default=None,
        help="Expected 64-hex SHA-256 digest for opt-in --install-cloudflared.",
    )
    setup_parser.add_argument(
        "--no-input",
        action="store_true",
        default=False,
        help="Never prompt or launch a browser.",
    )
    add_json_output_args(setup_parser)

    connect_parser = expose_subparsers.add_parser(
        "connect",
        help="Show MCP endpoint URL, capability policy, and client connection recipe",
    )
    connect_parser.add_argument(
        "--profile", required=True, help="Exposure profile name"
    )
    connect_parser.add_argument(
        "--client",
        choices=["chatgpt", "codex", "executor", "generic"],
        default="chatgpt",
        help="Target MCP client recipe (default: %(default)s).",
    )
    add_json_output_args(connect_parser)

    start_parser = expose_subparsers.add_parser(
        "start", help="Start a legacy tunnel and hold its lifecycle until it stops"
    )
    start_parser.add_argument(
        "--provider",
        required=True,
        choices=["localhost.run", "bore", "cloudflare"],
        help="Select an installed provider; Bore is disabled because it uses HTTP.",
    )
    start_parser.add_argument("--port", required=True, type=int)
    add_json_output_args(start_parser)

    status_parser = expose_subparsers.add_parser(
        "status",
        help="Inspect exposure profile or owned legacy tunnel status (read-only)",
    )
    status_parser.add_argument(
        "--profile",
        default=None,
        help="Saved exposure profile name (omit for legacy tunnel status or profile list).",
    )
    add_json_output_args(status_parser)

    stop_parser = expose_subparsers.add_parser(
        "stop",
        help="Close remote exposure (keeping local Runtime alive) or stop legacy tunnel",
    )
    stop_parser.add_argument(
        "--profile",
        default=None,
        help="Saved exposure profile name (omit for legacy tunnel stop).",
    )
    add_json_output_args(stop_parser)

    update_parser = expose_subparsers.add_parser(
        "update",
        help="Review and approve capability contract changes for an exposure profile",
    )
    update_parser.add_argument("--profile", required=True, help="Exposure profile name")
    update_parser.add_argument(
        "--capabilities",
        action="append",
        default=None,
        help="Explicit capability name(s) to select (repeatable or comma-separated).",
    )
    update_parser.add_argument(
        "--approve-diff",
        action="store_true",
        default=False,
        help="Apply the displayed capability contract diff and bump policy_revision.",
    )
    update_parser.add_argument(
        "--no-input",
        action="store_true",
        default=False,
        help="Never prompt for confirmation.",
    )
    add_data_args(update_parser, defaults)
    add_verbose_args(update_parser, defaults)
    add_json_output_args(update_parser)

    enrollment_parser = expose_subparsers.add_parser(
        "enrollment",
        help="Inspect, open, approve, revoke, or reset Cloudflare Access enrollment",
    )
    enrollment_parser.add_argument(
        "--profile", required=True, help="Exposure profile name"
    )
    enrollment_parser.add_argument(
        "enrollment_action",
        choices=["status", "open", "approve", "revoke", "reset"],
        help="Enrollment operation.",
    )
    enrollment_parser.add_argument(
        "--ttl",
        default="10m",
        help="Window duration for 'open' (default: 10m, capped at 600s and lease expiry).",
    )
    enrollment_parser.add_argument(
        "--subject",
        default=None,
        help="Verified pending subject identifier for 'approve'.",
    )
    add_json_output_args(enrollment_parser)

    reconcile_parser = expose_subparsers.add_parser(
        "reconcile",
        help="Inspect or retry persisted owned exposure recovery/cleanup steps",
    )
    reconcile_parser.add_argument(
        "--profile", required=True, help="Exposure profile name"
    )
    reconcile_parser.add_argument(
        "--plan",
        action="store_true",
        default=False,
        help="Read-only inspection of pending work without mutating provider state.",
    )
    reconcile_parser.add_argument(
        "--token-file",
        type=Path,
        default=None,
        help="Private 0600 file containing the scoped Cloudflare API token.",
    )
    reconcile_parser.add_argument(
        "--token-env",
        default=None,
        help="Environment variable name holding the scoped Cloudflare API token.",
    )
    add_json_output_args(reconcile_parser)

    teardown_parser = expose_subparsers.add_parser(
        "teardown",
        help="Fail-closed removal of owned exposure resources and local secrets",
    )
    teardown_parser.add_argument(
        "--profile", required=True, help="Exposure profile name"
    )
    teardown_parser.add_argument(
        "--plan",
        action="store_true",
        default=False,
        help="Read-only plan listing owned resources to remove and borrowed resources preserved.",
    )
    teardown_parser.add_argument(
        "--token-file",
        type=Path,
        default=None,
        help="Private 0600 file containing the scoped Cloudflare API token.",
    )
    teardown_parser.add_argument(
        "--token-env",
        default=None,
        help="Environment variable name holding the scoped Cloudflare API token.",
    )
    add_json_output_args(teardown_parser)


def _add_kill_lock_holder_args(parser, defaults):
    parser.add_argument(
        "--kill-lock-holder",
        action="store_true",
        help="Kill the process holding the data directory lock file if it exists.",
        default=False,
    )


def _add_migrate_command(command_subparser, defaults):
    from actions.server._cli_helpers import add_data_args, add_verbose_args

    migration_parser = command_subparser.add_parser(
        "migrate",
        help="Makes a database migration (if needed) and exits",
    )
    add_data_args(migration_parser, defaults)
    _add_kill_lock_holder_args(migration_parser, defaults)
    add_verbose_args(migration_parser, defaults)


def _add_import_command(command_subparser, defaults):
    from actions.server._cli_helpers import add_data_args, add_verbose_args

    import_parser = command_subparser.add_parser(
        "import",
        help="Imports an Action Package and exits",
    )

    import_parser.add_argument(
        "--dir",
        metavar="PATH",
        help="Can be used to import an action package from the local filesystem",
        action="append",
    )
    _add_skip_lint(import_parser, defaults)
    add_data_args(import_parser, defaults)
    _add_kill_lock_holder_args(import_parser, defaults)
    add_verbose_args(import_parser, defaults)
    _add_whitelist_args(import_parser, defaults)


def _add_devenv_command(command_subparser, defaults):
    from actions.server._cli_helpers import add_datadir_arg, add_verbose_args

    # Ok, now add the `devenv` command. It should then have a
    # `task` subcommand which will receive the task name to run.
    devenv_parser = command_subparser.add_parser(
        "devenv",
        help="Commands related to development tasks",
    )

    devenv_subparsers = devenv_parser.add_subparsers(dest="devenv_command")

    add_datadir_arg(devenv_parser, defaults)
    add_verbose_args(devenv_parser, defaults)

    task_parser = devenv_subparsers.add_parser(
        "task",
        help="Runs a task in the development environment",
    )

    # Now, after the task, we should receive (multiple) task names to run.
    task_parser.add_argument(
        "task_names",
        nargs="+",
        help="The names of the tasks to run",
    )


def _add_new_command(command_subparser, defaults):
    from actions.server._cli_helpers import add_json_output_args, add_verbose_args

    new_parser = command_subparser.add_parser(
        "new",
        help="Bootstrap new project from template",
    )

    new_parser.add_argument(
        "--name",
        help="Name for the project",
    )

    new_parser.add_argument(
        "--template",
        help="Action template for the project",
    )

    new_parser.add_argument(
        "--template-version",
        help="Exact independently released template version; unavailable versions fail",
    )

    new_parser.add_argument(
        "--offline",
        action="store_true",
        help="Use only the installed verified catalog and bundled starters",
    )

    new_parser.add_argument(
        "--force",
        action="store_true",
        help="Force the project to be created even if it already exists",
    )

    add_verbose_args(new_parser, defaults)

    new_subparsers = new_parser.add_subparsers(dest="new_command")

    list_templates_parser = new_subparsers.add_parser(
        "list-templates", help="List the available templates"
    )

    add_verbose_args(list_templates_parser, defaults)
    add_json_output_args(list_templates_parser)


def _add_templates_command(command_subparser, defaults):
    from actions.server._cli_helpers import add_json_output_args, add_verbose_args

    parser = command_subparser.add_parser(
        "templates",
        help="Inspect and explicitly refresh the independently released template catalog",
    )
    subparsers = parser.add_subparsers(dest="templates_command")

    list_parser = subparsers.add_parser(
        "list", help="List the installed verified catalog"
    )
    add_json_output_args(list_parser)
    add_verbose_args(list_parser, defaults)

    refresh_parser = subparsers.add_parser(
        "refresh",
        help="Install a catalog using an independently trusted SHA-256",
    )
    refresh_parser.add_argument("--catalog-url", required=True)
    refresh_parser.add_argument("--catalog-sha256", required=True)
    add_verbose_args(refresh_parser, defaults)


def _add_cloud_command(command_subparser, defaults):
    from actions.server._cli_helpers import (
        add_json_output_args,
        add_login_args,
        add_verbose_args,
    )

    cloud_parser = command_subparser.add_parser(
        "cloud",
        help="Utilities to perform Control Room operations",
    )

    cloud_subparsers = cloud_parser.add_subparsers(dest="cloud_command")

    login_parser = cloud_subparsers.add_parser(
        "login",
        help="Store Control Room login information",
    )
    add_login_args(login_parser)
    add_verbose_args(login_parser, defaults)

    verify_login_parser = cloud_subparsers.add_parser(
        "verify-login", help="Check if user is logged in to Control Room"
    )
    add_json_output_args(verify_login_parser)

    list_organizations_parser = cloud_subparsers.add_parser(
        "list-organizations",
        help="List the Control Room organizations",
    )
    add_json_output_args(list_organizations_parser)
    add_login_args(list_organizations_parser)
    add_verbose_args(list_organizations_parser, defaults)


def _add_oauth2_command(command_subparser, defaults):
    from actions.server._cli_helpers import add_json_output_args

    oauth2_parser = command_subparser.add_parser(
        "oauth2",
        help="Utilities to manage the OAuth2 configuration",
    )

    oauth2_subparsers = oauth2_parser.add_subparsers(dest="oauth2_command")

    oauth2_subparsers.add_parser(
        "actions-config",
        help="Returns Actions OAuth2 configuration",
    )

    user_config_path_parser = oauth2_subparsers.add_parser(
        "user-config-path", help="Returns the path to user's OAuth2 config"
    )

    add_json_output_args(user_config_path_parser)


def _add_datadir_command(command_subparser, defaults):
    from actions.server._cli_helpers import add_data_args, add_verbose_args

    datadir_parser = command_subparser.add_parser(
        "datadir",
        help="Commands related to the datadir handling",
    )

    datadir_subparser = datadir_parser.add_subparsers(dest="datadir_command")

    clear_actions_parser = datadir_subparser.add_parser(
        "clear-actions",
        help="Clears all actions that were previously imported",
    )

    add_data_args(clear_actions_parser, defaults)
    _add_kill_lock_holder_args(clear_actions_parser, defaults)
    add_verbose_args(clear_actions_parser, defaults)


def _create_parser():
    from actions.server.package._package_build_cli import add_package_command

    from ._settings import Settings

    defaults = Settings.defaults()
    base_parser = argparse.ArgumentParser(
        prog="action-server",
        description=f"Actions Runtime ({__version__})",
        formatter_class=argparse.RawTextHelpFormatter,
    )

    command_subparser = base_parser.add_subparsers(dest="command")

    # Starts the server
    _add_start_server_command(command_subparser, defaults)
    _add_expose_command(command_subparser)
    local_auth = command_subparser.add_parser(
        "authorize-local",
        help="Explicit offline owner-only SQLite grants; never automatic startup authorization",
        description="Stop Runtime first. Validated active revision selection gates existing application-wide Run grants and all-queues revision grants. References are not grants. Requires private existing datadir and request file; no RCC or external databases.",
    )
    local_auth.add_argument(
        "--datadir", help="Existing private absolute Runtime datadir (server.db)"
    )
    local_auth.add_argument(
        "--request",
        help="Private absolute JSON request; use --schema for its exact shape",
    )
    local_auth.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect exact scopes and current grant CAS digest without granting",
    )
    local_auth.add_argument(
        "--schema",
        action="store_true",
        help="Print strict request JSON schema without opening state",
    )

    local_provider = command_subparser.add_parser(
        "providers-local",
        help="Explicit offline saved-owner provider setup for local SQLite",
        description="Stop Runtime first. Import sealed sources, register immutable metadata, grant named permissions and configure private host state explicitly. No probes, queries or automatic grants; shared PostgreSQL control planes are refused.",
    )
    local_provider.add_argument(
        "--datadir", help="Existing private absolute Runtime datadir"
    )
    local_provider.add_argument(
        "--request", help="Private absolute JSON request; use --schema"
    )
    local_provider.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and show exact scope/CAS without mutation or probing",
    )
    local_provider.add_argument(
        "--schema",
        action="store_true",
        help="Print strict request schema without opening state",
    )

    # Import
    _add_import_command(command_subparser, defaults)

    # Download RCC
    rcc_parser = command_subparser.add_parser(
        "download-rcc",
        help=(
            "Downloads RCC (by default to the location required by the "
            "Actions Runtime)"
        ),
    )

    rcc_parser.add_argument(
        "--file",
        metavar="PATH",
        help="Target file to where RCC should be downloaded",
        nargs="?",
    )

    # Schema
    # schema_parser = command_subparser.add_parser(
    #     "schema",
    #     help="Prints the schema and exits",
    # )
    #
    # schema_parser.add_argument(
    #     "--file",
    #     metavar="PATH",
    #     help=(
    #         "Write openapi.json schema and exit (if path is given the schema "
    #         "is written to that file instead of stdout)"
    #     ),
    #     nargs="?",
    # )

    # New project from template
    _add_new_command(command_subparser, defaults)
    _add_templates_command(command_subparser, defaults)

    # Version
    command_subparser.add_parser(
        "version",
        help="Prints the version and exits",
    )

    _add_migrate_command(command_subparser, defaults)
    add_package_command(command_subparser, defaults)

    # Clean env caches
    env_parser = command_subparser.add_parser(
        "env",
        help="Commands related to the environment handling",
    )

    env_subparser = env_parser.add_subparsers(dest="env_command")

    env_parser = env_subparser.add_parser(
        "clean-tools-caches",
        help="Cleans up caches from tools used to build the environment (such as micromamba, pip and uv).",
    )

    profile_parser = env_subparser.add_parser(
        "profile",
        help="Inspect or manage the RCC profile for the Actions or Robots home.",
    )
    profile_subparser = profile_parser.add_subparsers(
        dest="env_profile_command", required=True
    )

    profile_status = profile_subparser.add_parser(
        "status", help="Show the selected RCC home and safe profile settings."
    )
    profile_status.add_argument(
        "--target", choices=("actions", "robots"), required=True
    )
    profile_status.add_argument("--json", action="store_true")

    profile_import = profile_subparser.add_parser(
        "import", help="Import a profile into one selected RCC home."
    )
    profile_import.add_argument(
        "--target", choices=("actions", "robots"), required=True
    )
    profile_import.add_argument("--filename", required=True, metavar="PATH")
    profile_import.add_argument(
        "--switch", action="store_true", help="Activate this profile after import."
    )

    profile_switch = profile_subparser.add_parser(
        "switch", help="Activate a named profile in one selected RCC home."
    )
    profile_switch.add_argument(
        "--target", choices=("actions", "robots"), required=True
    )
    profile_switch.add_argument("--name", required=True, metavar="PROFILE")

    _add_cloud_command(command_subparser, defaults)
    _add_oauth2_command(command_subparser, defaults)
    _add_devenv_command(command_subparser, defaults)
    _add_datadir_command(command_subparser, defaults)

    return base_parser


def _setup_global_logging():
    # Always disable the debug for requests oauthlib (as it'll print
    # refresh token information).
    logging.getLogger("requests_oauthlib").setLevel(logging.INFO)


def _setup_stderr_logging(log_level):
    from logging import StreamHandler

    from actions.server._robo_utils.log_formatter import (
        TransportCredentialFilter,
        UvicornAccessDisableOAuth2LogFilter,
    )

    # stderr is the default, but make it explicit.
    stream_handler = StreamHandler(sys.stderr)
    stream_handler.setLevel(log_level)
    if log_level == logging.DEBUG:
        os.environ["NO_COLOR"] = "true"
        formatter = logging.Formatter(
            "%(asctime)s [%(name)s: %(levelname)s] %(message)s",
            datefmt="[%Y-%m-%d %H:%M:%S]",
        )
    else:
        from ._robo_utils.log_formatter import FormatterStdout, UvicornLogFilter

        formatter = FormatterStdout("%(message)s", datefmt="[%X]")
        stream_handler.addFilter(UvicornLogFilter())

    stream_handler.addFilter(TransportCredentialFilter())
    stream_handler.addFilter(UvicornAccessDisableOAuth2LogFilter())
    stream_handler.setFormatter(formatter)
    logger = logging.root
    logger.addHandler(stream_handler)


def _setup_logging(datadir: Path, log_level):
    from logging.handlers import RotatingFileHandler

    from actions.server._robo_utils.log_formatter import (
        TransportCredentialFilter,
        UvicornAccessDisableOAuth2LogFilter,
    )

    from ._robo_utils.log_formatter import FormatterNoColor

    log_file = str(datadir / "server_log.txt")
    log.info(colored(f"Logs may be found at: {log_file}.", attrs=["dark"]))
    rotating_handler = RotatingFileHandler(
        log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    rotating_handler.addFilter(TransportCredentialFilter())
    rotating_handler.addFilter(UvicornAccessDisableOAuth2LogFilter())
    rotating_handler.setLevel(log_level)
    rotating_handler.setFormatter(
        FormatterNoColor(
            "%(asctime)s [%(levelname)s] %(message)s", datefmt="[%Y-%m-%d %H:%M:%S]"
        )
    )
    logger = logging.root
    logger.addHandler(rotating_handler)


def _import_actions(
    base_args: ArgumentsNamespaceBaseImportOrStart,
    settings: "Settings",
    disable_not_imported: bool,
    after_import: typing.Callable[
        [], tuple[typing.Callable[[], None], typing.Callable[[], None]]
    ]
    | None = None,
) -> int:
    """
    Args:
        base_args: The base arguments collected from the cli input.
        settings: The settings for the action server.
        disable_not_imported: Whether actions which were not imported should be disabled.

    Returns: 0 if everything is correct and some other number if some error happened
        while importing the actions.
    """

    from . import _actions_import

    if not base_args.dir:
        base_args.dir = ["."]

    try:
        _actions_import.import_action_packages(
            datadir=settings.datadir,
            action_package_dirs=[os.path.abspath(path) for path in base_args.dir],
            skip_lint=base_args.skip_lint,
            disable_not_imported=disable_not_imported,
            whitelist=base_args.whitelist,
            after_import=after_import,
        )
    except ActionServerValidationError as e:
        log.critical(
            bold_red(
                f"\nUnable to import action. Please fix the error below and retry.\n{e}",
            )
        )
        return 1
    return 0


def _get_log_level(base_args):
    verbose = getattr(base_args, "verbose", False)
    log_level = logging.DEBUG if verbose else logging.INFO
    return log_level


def _redact_cli_arguments(args: Sequence[str]) -> list[str]:
    from actions.server._database import redact_database_url

    redacted: list[str] = []
    redact_next: str | None = None
    for argument in args:
        if redact_next:
            redacted.append(
                "<redacted>"
                if redact_next == "api-key"
                else str(redact_database_url(argument))
            )
            redact_next = None
        elif argument == "--database-url":
            redacted.append(argument)
            redact_next = "database-url"
        elif (
            argument.startswith("--")
            and len(argument.partition("=")[0]) > 2
            and "--api-key".startswith(argument.partition("=")[0])
        ):
            option, separator, _ = argument.partition("=")
            if separator:
                redacted.append(f"{option}=<redacted>")
            else:
                redacted.append(option)
                redact_next = "api-key"
        elif argument.startswith("--database-url="):
            option, value = argument.split("=", 1)
            redacted.append(f"{option}={redact_database_url(value)}")
        else:
            redacted.append(argument)
    return redacted


def _main_retcode(
    args: Optional[list[str]],
    is_subcommand: bool = False,
    use_db: Optional["Database"] = None,
    before_start: Sequence[IBeforeStartCallback] = (),
) -> int:
    """
    The main entrypoint that returns the returncode.
    Args:
        args: The (cli) arguments to run.
        is_subcommand: This call may be recursive on cases where one command
            calls another command (such as the package build which makes an in-
            memory import). In these cases, is_subcommand must be True.
        use_db: If given this in the db used to run the command (otherwise
            one is either created or loaded from the datadir).
        before_start: If given it's a list of callbacks which should be called
            before the app is actually started (note that if a callback returns
            False the startup process will be halted).

    Returns: The returncode for the process (0 means all was ok).
    """
    _setup_global_logging()

    if args is None:
        args = sys.argv[1:]

    parser = _create_parser()
    base_args: ArgumentsNamespace = parser.parse_args(args)

    command = base_args.command
    if not command:
        parser.print_help()
        return 0

    if command == "providers-local":
        import json

        from actions.server._local_provider_setup import (
            LocalProviderRequest,
            run_local_provider_setup,
        )

        local_args = typing.cast(argparse.Namespace, base_args)
        try:
            if local_args.schema:
                print(
                    json.dumps(LocalProviderRequest.model_json_schema(), sort_keys=True)
                )
                return 0
            if not local_args.datadir or not local_args.request:
                raise ValueError("datadir and request required")
            result = run_local_provider_setup(
                local_args.datadir, local_args.request, dry_run=local_args.dry_run
            )
        except Exception:
            # Private source/config validation can include secrets. Leave the
            # handler before logging, including when a logging stream is broken.
            refusal = "Local provider setup refused; check private request and stopped local Runtime"
        else:
            print(json.dumps(result, sort_keys=True))
            return 0
        log.critical("%s", refusal)
        return 1

    if command == "authorize-local":
        import json

        from pydantic import ValidationError

        from ._local_authorization import (
            LocalAuthorizationRequest,
            run_local_authorization,
        )

        local_args = typing.cast(argparse.Namespace, base_args)
        try:
            if local_args.schema:
                print(
                    json.dumps(
                        LocalAuthorizationRequest.model_json_schema(), sort_keys=True
                    )
                )
                return 0
            if not local_args.datadir or not local_args.request:
                raise ValueError("--datadir and --request are required")
            print(
                json.dumps(
                    run_local_authorization(
                        local_args.datadir,
                        local_args.request,
                        dry_run=local_args.dry_run,
                    ),
                    sort_keys=True,
                )
            )
            return 0
        except ValidationError:
            refusal = "Invalid local authorization request or profile; use --schema"
        except (ValueError, PermissionError, OSError) as exc:
            refusal = f"Local authorization refused: {exc}"
        # A failing logging handler can print the active exception context.
        # Leave the handler before logging so rejected validation input stays private.
        log.critical("%s", refusal)
        return 1

    if command == "version":
        print(__version__)
        sys.stdout.flush()
        return 0

    if command == "expose":
        return _handle_expose_command(typing.cast(typing.Any, base_args))

    if not is_subcommand:
        # Setup logging for the command (only if this is not a subcommand
        # as if it's a subcommand we're actually recursing here).
        log_level = _get_log_level(base_args)

        logger = logging.root
        logger.setLevel(log_level)

        # Log to stderr.
        _setup_stderr_logging(log_level)

        if log_level == logging.DEBUG:
            import subprocess

            log.debug(
                "Arguments: %s",
                subprocess.list2cmdline(_redact_cli_arguments(sys.argv)),
            )
            log.debug(f"CWD: {os.path.abspath(os.getcwd())}")

        # Project creation and catalog operations use verified local bytes or
        # an explicitly digest-pinned release; neither needs RCC bootstrap.
        if command in ("new", "templates"):
            from ._new_project import handle_new_command, handle_templates_command

            if command == "new":
                return handle_new_command(base_args)
            return handle_templates_command(base_args)

    from ._download_rcc import download_rcc

    if command == "download-rcc":
        download_args: ArgumentsNamespaceDownloadRcc = typing.cast(
            ArgumentsNamespaceDownloadRcc, base_args
        )

        download_rcc(target=download_args.file, force=True)
        return 0

    from actions.server._rcc import initialize_rcc_actions, initialize_rcc_robots
    from actions.server._settings import get_actions_home, get_robots_home

    rcc_location = download_rcc()
    actions_home = get_actions_home()
    robots_home = get_robots_home()

    try:
        # Initialize both RCC instances with separate homes to avoid holotree lock contention
        with initialize_rcc_actions(rcc_location, actions_home) as rcc:
            with initialize_rcc_robots(rcc_location, robots_home) as robots_rcc:
                if command == "package":
                    from actions.server.package._package_build_cli import (
                        handle_package_command,
                    )

                    return handle_package_command(base_args)

                if command == "env":
                    from actions.server.env import handle_env_command

                    return handle_env_command(base_args, rcc, robots_rcc)

                if command == "cloud":
                    from actions.server._actions_cloud import handle_cloud_command

                    return handle_cloud_command(base_args)

                if command == "oauth2":
                    from ._oauth2 import handle_oauth2_command

                    return handle_oauth2_command(base_args)

                if command == "devenv":
                    from ._devenv import handle_devenv_command

                    return handle_devenv_command(base_args)

                if command not in (
                    "migrate",
                    "import",
                    "start",
                    "new",
                    "cloud",
                    "datadir",
                ):
                    log.critical(f"Unexpected command: {command}.")
                    return 1

                log.info(
                    colored("\n  ⚡️ Starting Action Server... ", attrs=["bold"])
                    + colored(f"v{__version__}\n", attrs=["dark"])
                )

                if command == "new":
                    from ._new_project import handle_new_command

                    return handle_new_command(base_args)

                migrate_import_or_start_args = typing.cast(
                    ArgumentsNamespaceRequiringDatadir, base_args
                )

                with _basic_setup(migrate_import_or_start_args, rcc) as setup_info:
                    return _command_requiring_datadir(
                        migrate_import_or_start_args,
                        command,
                        setup_info,
                        use_db=use_db,
                        before_start=before_start,
                    )
    except ActionServerValidationError as e:
        log.critical(bold_red(str(e)))
        return 1
    return 0


def _print_expose_receipt(receipt: dict[str, typing.Any], *, as_json: bool) -> None:
    if as_json:
        import json

        print(json.dumps(receipt, sort_keys=True), flush=True)
    else:
        for key, value in receipt.items():
            print(f"{key}: {value}", flush=True)


def _load_catalog_pins_from_datadir(
    profile_record: typing.Any,
    selected_names: list[str] | None,
    expose_args: typing.Any,
) -> list[typing.Any]:
    """Load current MCP capability pins for a package from the Runtime DB."""
    import json

    from ._api_action_routes import (
        _make_name_user_friendly,
        get_action_description_from_docs,
    )
    from ._exposure_store import CapabilityPin
    from ._models import Action, ActionPackage, McpCatalogName, load_db
    from ._settings import Settings
    from .mcp._exposure import catalog_capability_pins
    from .mcp.catalog import BUILTIN_TOOL_NAMES
    from .mcp.setup_mcp_server_from_actions import McpServerSetupHelper

    package_name = profile_record.package_name
    settings = Settings._create(expose_args)
    db_path = settings.datadir / settings.db_file
    if not settings.database_url and not db_path.exists():
        raise RuntimeError(
            f"Action Server database not found at {db_path}. "
            "Pass --datadir or start/import the package first."
        )
    target: typing.Union[Path, str] = settings.database_url or db_path
    with load_db(target) as db:
        all_packages = {pkg.id: pkg for pkg in db.all(ActionPackage)}
        if not any(pkg.name == package_name for pkg in all_packages.values()):
            raise RuntimeError(
                f"Action package {package_name!r} was not found in the Runtime database."
            )
        actions_to_register: list[tuple[ActionPackage, Action]] = []
        for action in db.all(Action):
            if not action.enabled:
                continue
            pkg = all_packages.get(action.action_package_id)
            if pkg is None:
                continue
            actions_to_register.append((pkg, action))

        try:
            reserved_names = {binding.id: binding for binding in db.all(McpCatalogName)}
        except Exception:
            reserved_names = {}
        legacy_tool_owners = {
            binding.name: (binding.package_name, binding.action_name)
            for binding in reserved_names.values()
            if binding.namespace == "tool" and binding.name in BUILTIN_TOOL_NAMES
        }

        helper = McpServerSetupHelper()
        helper._catalog.discovery_tool_names = BUILTIN_TOOL_NAMES.difference(
            legacy_tool_owners
        )
        tool_names = helper.resolve_tool_names(
            actions_to_register, bare_name_owners=legacy_tool_owners
        )
        for pkg, action in actions_to_register:
            doc_desc = (
                get_action_description_from_docs(action.docs) if action.docs else ""
            )
            display_name = _make_name_user_friendly(action.name)
            if action.options:
                options_as_dict = json.loads(action.options)
                if options_as_dict and options_as_dict.get("display_name"):
                    display_name = options_as_dict["display_name"]

            async def _noop(**kwargs: typing.Any) -> str:
                return ""

            helper.register_action(
                _noop,
                pkg,
                action,
                display_name,
                doc_desc,
                tool_name=tool_names.get(action.id),
            )
        raw_pins = catalog_capability_pins(helper, package_name, selected_names)
        return [
            CapabilityPin(
                name=pin["name"],
                kind=typing.cast(typing.Any, pin["kind"]),
                contract_sha256=pin["contract_sha256"],
                action_id=pin.get("action_id"),
            )
            for pin in raw_pins
        ]


def _handle_expose_command(expose_args: typing.Any) -> int:
    from . import _community_expose_lifecycle as lifecycle
    from . import _exposure_cli as exposure_cli
    from ._exposure_store import parse_ttl_duration

    sub = expose_args.expose_command
    as_json = bool(getattr(expose_args, "json", False))

    # Preserve legacy tunnel subcommands unchanged.
    if sub in ("providers", "start") or (
        sub in ("status", "stop") and not getattr(expose_args, "profile", None)
    ):
        try:
            if sub == "providers":
                receipt = lifecycle.providers()
            elif sub == "start":
                receipt = lifecycle.run_foreground(
                    expose_args.provider,
                    expose_args.port,
                    on_started=lambda started: _print_expose_receipt(
                        started, as_json=as_json
                    ),
                )
            elif sub == "status":
                # If legacy state exists, preserve exact legacy status output.
                legacy_receipt = lifecycle.status()
                if legacy_receipt.get("status") != "stopped":
                    receipt = legacy_receipt
                else:
                    native_receipt = exposure_cli.cmd_status(profile=None)
                    if native_receipt.get("profiles"):
                        print(
                            exposure_cli.format_receipt(
                                native_receipt, as_json=as_json
                            ),
                            flush=True,
                        )
                        return 0
                    receipt = legacy_receipt
            else:
                receipt = lifecycle.stop()
        except (OSError, RuntimeError, ValueError) as error:
            log.error("Tunnel lifecycle failed (%s).", type(error).__name__)
            return 1
        if sub != "start":
            _print_expose_receipt(receipt, as_json=as_json)
        return 0

    try:
        if sub == "setup":
            receipt = exposure_cli.cmd_setup(
                expose_args.connection,
                provider=expose_args.provider,
                hostname_base=expose_args.hostname_base,
                approved_email=expose_args.approved_email,
                account_id=expose_args.account_id,
                zone_id=expose_args.zone_id,
                token_file=expose_args.token_file,
                token_env=expose_args.token_env,
                adopt_tunnel=expose_args.adopt_tunnel,
                external_connector=expose_args.external_connector,
                spawn_connector=expose_args.spawn_connector,
                allowed_redirect_uris=expose_args.allowed_redirect_uris,
                allow_any_on_loopback=expose_args.allow_any_on_loopback,
                cloudflared_path=expose_args.cloudflared_path,
                install_cloudflared_opt_in=expose_args.install_cloudflared,
                cloudflared_url=expose_args.cloudflared_url,
                cloudflared_sha256=expose_args.cloudflared_sha256,
                no_input=expose_args.no_input,
            )
        elif sub == "connect":
            receipt = exposure_cli.cmd_connect(
                expose_args.profile, client=expose_args.client
            )
        elif sub == "status":
            receipt = exposure_cli.cmd_status(profile=expose_args.profile)
        elif sub == "stop":
            receipt = exposure_cli.cmd_stop(profile=expose_args.profile)
        elif sub == "update":
            selected: list[str] | None = None
            if expose_args.capabilities:
                selected = [
                    item.strip()
                    for entry in expose_args.capabilities
                    for item in entry.split(",")
                    if item.strip()
                ]

            def _catalog_loader(
                profile_rec: typing.Any, names: list[str] | None
            ) -> list[typing.Any]:
                return _load_catalog_pins_from_datadir(profile_rec, names, expose_args)

            receipt = exposure_cli.cmd_update(
                expose_args.profile,
                select_capabilities=selected,
                approve_diff=expose_args.approve_diff,
                no_input=expose_args.no_input,
                catalog_loader=_catalog_loader,
            )
        elif sub == "enrollment":
            ttl_seconds = parse_ttl_duration(expose_args.ttl)
            receipt = exposure_cli.cmd_enrollment(
                expose_args.profile,
                expose_args.enrollment_action,
                ttl_seconds=ttl_seconds,
                subject=expose_args.subject,
            )
        elif sub == "reconcile":
            receipt = exposure_cli.cmd_reconcile(
                expose_args.profile,
                plan_only=expose_args.plan,
                token_file=expose_args.token_file,
                token_env=expose_args.token_env,
            )
        elif sub == "teardown":
            receipt = exposure_cli.cmd_teardown(
                expose_args.profile,
                plan_only=expose_args.plan,
                token_file=expose_args.token_file,
                token_env=expose_args.token_env,
            )
        else:
            raise exposure_cli.ExposureCliError(
                "unknown-command", f"Unsupported expose command: {sub}"
            )
    except exposure_cli.ExposureCliError as exc:
        if as_json:
            print(
                exposure_cli.format_receipt(exc.to_receipt(), as_json=True),
                flush=True,
            )
        else:
            exposure_cli.emit_diagnostic(f"Error [{exc.error_code}]: {exc.message}")
            if exc.next_action:
                exposure_cli.emit_diagnostic(f"Next action: {exc.next_action}")
        return exc.exit_code
    except (OSError, RuntimeError, ValueError) as exc:
        err = exposure_cli.ExposureCliError(
            "exposure-cli-failed", str(exc), retryable=False
        )
        if as_json:
            print(
                exposure_cli.format_receipt(err.to_receipt(), as_json=True),
                flush=True,
            )
        else:
            exposure_cli.emit_diagnostic(f"Error: {exc}")
        return 1

    print(exposure_cli.format_receipt(receipt, as_json=as_json), flush=True)
    return 0


@dataclass
class _SetupInfo:
    rcc: "Rcc"
    settings: "Settings"


@contextmanager
def _basic_setup(
    base_args: ArgumentsNamespaceRequiringDatadir,
    rcc: "Rcc",
):
    from ._settings import setup_settings

    with setup_settings(base_args) as settings:
        settings.datadir.mkdir(parents=True, exist_ok=True)

        yield _SetupInfo(rcc=rcc, settings=settings)


def _command_requiring_datadir(
    base_args: ArgumentsNamespaceRequiringDatadir,
    command: Literal["import"]
    | Literal["migrate"]
    | Literal["start"]
    | Literal["datadir"],
    setup_info: _SetupInfo,
    use_db: Optional["Database"] = None,
    before_start: Sequence[IBeforeStartCallback] = (),
) -> int:
    from actions.server._common.app_mutex import obtain_app_mutex
    from actions.server._common.process import kill_subprocesses
    from actions.server._database import redact_database_url
    from actions.server._preload_actions.preload_actions_autoexit import (
        exit_when_pid_exists,
    )
    from actions.server.migrations import MigrationStatus

    from ._models import RunStatus, run_status_to_str
    from ._runs_state_cache import use_runs_state_ctx

    settings: "Settings" = setup_info.settings

    mutex = obtain_app_mutex(
        kill_lock_holder=base_args.kill_lock_holder,
        data_dir=settings.datadir,
        lock_basename="action_server.lock",
        app_name="Action Server",
    )

    if mutex is None:
        return 1

    # Log to file in datadir, always in debug mode
    # (only after lock is in place as multiple loggers to the same
    # file would be troublesome).
    _setup_logging(settings.datadir, _get_log_level(base_args))

    try:
        db_path: Union[Path, str]
        if settings.database_url:
            db_path = settings.database_url
            log.info(
                "Using shared database backend: %s",
                redact_database_url(db_path),
            )
        elif settings.db_file != ":memory:":
            db_path = settings.datadir / settings.db_file
        else:
            db_path = settings.db_file

        from actions.server._models import create_db, load_db
        from actions.server.migrations import db_migration_status, migrate_db

        is_new = db_path == ":memory:" or (
            not settings.database_url and not os.path.exists(db_path)
        )

        if use_db is not None:

            @contextmanager
            def _use_db_ctx(*args, **kwags):
                yield use_db

            use_db_ctx = _use_db_ctx

        elif is_new:
            log.info(
                "Database file does not exist. Creating it at: %s",
                redact_database_url(db_path),
            )
            use_db_ctx = create_db
        else:
            use_db_ctx = load_db

        if command == "migrate":
            if db_path == ":memory:":
                log.critical(
                    "Cannot do migration of in-memory databases",
                )
                return 1
            if not migrate_db(db_path):
                return 1
            return 0
        else:
            if not is_new:
                migration_status = db_migration_status(db_path)
                if migration_status == MigrationStatus.NEEDS_MIGRATION:
                    # Do auto-migration
                    if not migrate_db(db_path):
                        return 1
                elif migration_status == MigrationStatus.TOO_NEW:
                    log.critical(
                        """
The current action server datadir was written with a newer version of the
action server and can no longer be used with this version of the action server.

Please use a newer version of the action server version to access the
information from this datadir.
"""
                    )
                    return 1

        with use_db_ctx(db_path) as db:
            if command == "import":
                return _import_actions(
                    typing.cast(ArgumentsNamespaceImport, base_args),
                    settings,
                    disable_not_imported=False,
                )

            elif command == "datadir":
                from actions.server._datadir_commands import datadir_command

                return datadir_command(
                    typing.cast(ArgumentsNamespaceDatadir, base_args),
                )

            elif command == "start":
                start_args: ArgumentsNamespaceStart = typing.cast(
                    ArgumentsNamespaceStart, base_args
                )
                # start imports the current directory by default
                # (unless --actions-sync=false is specified).
                log.debug("Synchronize actions: %s", start_args.actions_sync)

                setup_info.rcc.feedack_metric("action-server.started", __version__)

                parent_pid = start_args.parent_pid
                if parent_pid:
                    exit_when_pid_exists(parent_pid)

                # This is for subprocesses to automatically exit too (inherited
                # by the preload actions modules) -- when the action server exits,
                # all the running actions processes should exit too.
                os.environ["ACTIONS_RUNTIME_PARENT_PID"] = str(os.getpid())

                if start_args.auto_reload:
                    if not start_args.actions_sync:
                        log.critical(
                            "Unable to start Action Server: --auto-reload cannot be used with --actions-sync=false."
                        )
                        return 1

                if (
                    getattr(start_args, "expose_profile", None)
                    and not start_args.expose
                ):
                    log.critical(
                        "Unable to start Action Server: --expose-profile requires --expose."
                    )
                    return 1

                if not getattr(start_args, "expose_profile", None) and (
                    getattr(start_args, "expose_create_profile", False)
                    or getattr(start_args, "expose_oauth_config", None)
                    or getattr(start_args, "expose_capabilities", None)
                    or getattr(start_args, "expose_auth_mode", None)
                ):
                    log.critical(
                        "Native profile options require --expose --expose-profile PROFILE."
                    )
                    return 1

                if start_args.actions_sync:
                    code = _import_actions(
                        start_args,
                        settings,
                        disable_not_imported=start_args.actions_sync,
                    )
                    if code != 0:
                        return code

                # Legacy process runs retain their historical restart policy.
                # Admitted Runs retain their Attempt, launch and effect evidence;
                # a process restart proves neither cancellation nor no effect.
                runs_to_cancel = _unfinished_legacy_runs(db)
                if runs_to_cancel:
                    with db.transaction():
                        for run in runs_to_cancel:
                            current_status_str = run_status_to_str(run.status)
                            if not run.error_message:
                                run.error_message = f"Run marked as cancelled in Action Server Start (when the Action Server was last shutdown its state was: '{current_status_str}')"
                                log.warning(
                                    f"Run {run.id} marked as cancelled in Action Server Start (when the Action Server was last shutdown its state was: '{current_status_str}')"
                                )
                            run.status = RunStatus.CANCELLED
                            db.update(run, "status", "error_message")

                with use_runs_state_ctx(db):
                    from ._server import start_server

                    settings.artifacts_dir.mkdir(parents=True, exist_ok=True)

                    api_key = None
                    if start_args.api_key:
                        api_key = start_args.api_key
                    elif start_args.expose and not getattr(
                        start_args, "expose_profile", None
                    ):
                        from ._robo_utils.auth import get_api_key

                        api_key = get_api_key(settings.datadir)

                    try:
                        start_server(
                            start_args=start_args,
                            api_key=api_key,
                            before_start=before_start,
                        )
                    except KeyboardInterrupt:
                        log.critical("Exiting action server...")
                        return 1
                    except Exception as exc:
                        if getattr(start_args, "expose_profile", None):
                            log.critical("Native MCP exposure failed: %s", exc)
                            return 1
                        raise
                    finally:
                        kill_subprocesses()
                    return 0

            else:
                log.critical(f"Unexpected command: {command}.")
                return 1
    finally:
        mutex.release_mutex()

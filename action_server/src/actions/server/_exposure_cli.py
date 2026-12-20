"""Native MCP exposure CLI operations, client recipes, and secret-redacted receipts.

All operations are non-interactive (supporting ``--no-input`` without prompts or
browser launches), emit structured schema-versioned JSON dicts alongside human
formatters, and use ``httpx2`` for loopback control requests when needed.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import inspect
import json
import math
import os
import re
import stat
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, NoReturn, TextIO
from urllib.parse import urlsplit
from uuid import uuid4

import httpx2
import psutil

from ._community_expose import TunnelManager, TunnelProvider
from ._community_expose_lifecycle import (
    _actions_home,
    _is_reparse_point,
    _owned_process,
    _read_state,
    _reject_reparse_ancestors,
    _write_state,
)
from ._community_expose_lifecycle import status as _legacy_expose_status
from ._exposure_assertion import AccessAssertionVerifier
from ._exposure_cloudflare import (
    CloudflareApiClient,
    CloudflareApiError,
    CloudflareControlPlane,
    _normalize_hostname,
)
from ._exposure_connector import (
    CloudflaredInfo,
    ConnectorError,
    detect_cloudflared,
    install_cloudflared,
)
from ._exposure_reconcile import _REMOVE, ExposureSession
from ._exposure_store import (
    DEFAULT_OAUTH_CALLBACKS,
    ActivationRecord,
    CapabilityPin,
    CleanupReceipt,
    ConnectionRecord,
    CredentialSource,
    ExposureStoreError,
    ProfileRecord,
    ReadinessRecord,
    delete_private_secret,
    delete_profile,
    list_activations,
    list_profiles,
    load_activation,
    load_connection,
    load_profile,
    read_private_secret,
    redact_secret_values,
    save_activation,
    save_connection,
    save_profile,
    validate_name,
)
from .mcp._exposure import AccessEnrollment

SCHEMA_VERSION: Literal[1] = 1
RECIPE_VERSION = "2026-04"
DEFAULT_CLOUDFLARE_TOKEN_ENV = "CLOUDFLARE_API_TOKEN"
DEFAULT_CODEX_CALLBACK_PORT = 8787
MCP_PROTOCOL_VERSION = "2025-11-25"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+$")
_AUTH_HEADER_SECRET_RE = re.compile(
    r"(?i)(authorization\s*:\s*bearer\s+)(?!\$|\[REDACTED\])(\S+)"
)
_RETIRE_ROLES = frozenset({"tunnel", "application"})
_SUPPORTED_CLIENTS = ("chatgpt", "codex", "executor", "generic")
_SUPPORTED_ENROLLMENT_ACTIONS = ("status", "open", "approve", "revoke", "reset")

ApiClientFactory = Callable[[str], CloudflareApiClient]
ControlRequester = Callable[
    [ActivationRecord, str, str, dict[str, Any] | None], dict[str, Any]
]
CatalogLoader = Callable[[ProfileRecord, list[str] | None], list[CapabilityPin]]
CloudflaredInstaller = Callable[..., Path]
CloudflaredDetector = Callable[[Path | None], CloudflaredInfo]


def _valid_redirect_uri(uri: str) -> bool:
    """Accept exact HTTPS or explicit-port loopback HTTP callbacks only."""
    if (
        not uri
        or len(uri) > 2048
        or "*" in uri
        or any(c.isspace() or ord(c) < 32 for c in uri)
    ):
        return False
    try:
        parsed = urlsplit(uri)
        port = parsed.port
    except ValueError:
        return False
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        return False
    if parsed.scheme == "https":
        return bool(parsed.hostname)
    if parsed.scheme == "http":
        return parsed.hostname in ("127.0.0.1", "localhost", "::1") and port is not None
    return False


class ExposureCliError(RuntimeError):
    """Structured CLI operation error with deterministic exit code and JSON receipt."""

    def __init__(
        self,
        error_code: str,
        message: str,
        *,
        retryable: bool = False,
        next_action: str | None = None,
        exit_code: int = 1,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.error_code = error_code
        self.message = _scrub_text(message)
        self.retryable = bool(retryable)
        self.next_action = _scrub_text(next_action) if next_action else None
        self.exit_code = int(exit_code) if int(exit_code) != 0 else 1
        self.details = dict(details) if details is not None else None
        super().__init__(self.message)

    def to_receipt(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "error_code": self.error_code,
            "message": self.message,
            "retryable": self.retryable,
            "next_action": self.next_action,
        }
        if self.details:
            payload["details"] = self.details
        return _sanitize_receipt(payload)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _scrub_text(text: str, secrets_to_strip: Iterable[str] = ()) -> str:
    result = text
    for secret in secrets_to_strip:
        if secret:
            result = result.replace(secret, "[REDACTED]")
    result = _AUTH_HEADER_SECRET_RE.sub(r"\1[REDACTED]", result)
    return result


def _scrub_nested(value: Any, secrets_to_strip: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return _scrub_text(value, secrets_to_strip)
    if isinstance(value, dict):
        return {k: _scrub_nested(v, secrets_to_strip) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_nested(item, secrets_to_strip) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_nested(item, secrets_to_strip) for item in value)
    return value


def _sanitize_receipt(
    data: dict[str, Any], *, secrets_to_strip: Iterable[str] = ()
) -> dict[str, Any]:
    redacted = redact_secret_values(data)
    stripped = tuple(s for s in secrets_to_strip if s)
    sanitized = _scrub_nested(redacted, stripped)
    return sanitized if isinstance(sanitized, dict) else {}


def emit_diagnostic(message: str, *, stream: TextIO | None = None) -> None:
    """Emit nonsecret operational progress/diagnostics strictly to stderr."""
    target = stream if stream is not None else sys.stderr
    target.write(_scrub_text(message).rstrip("\n") + "\n")
    target.flush()


def _run_async(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _validate_name_or_error(value: str, *, label: str) -> str:
    try:
        return validate_name(value)
    except ValueError as exc:
        raise ExposureCliError(
            f"invalid_{label}_name",
            f"Invalid {label} name {value!r}: {exc}",
            next_action=f"Use lowercase alphanumeric characters and hyphens starting with a letter for --{label}.",
        ) from None


def _owned_live_process(
    pid: int | None, created: float | None
) -> psutil.Process | None:
    if pid is None or created is None:
        return None
    proc = _owned_process({"pid": pid, "process_created": created})
    if proc is None:
        return None
    try:
        if proc.status() == psutil.STATUS_ZOMBIE or not proc.is_running():
            return None
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return None
    return proc


def _resolve_cloudflare_token(
    *,
    token_file: Path | None = None,
    token_env: str | None = None,
    credential_source: CredentialSource | None = None,
) -> tuple[str, CredentialSource]:
    """Resolve Cloudflare API token strictly from private file or environment variable."""
    if token_file is not None and token_env is not None:
        raise ExposureCliError(
            "conflicting_token_sources",
            "Specify either --token-file or --token-env, not both.",
            next_action="Pass only one of --token-file <0600-path> or --token-env <ENV_VAR>.",
        )

    def _validate_token_text(raw: str, source_desc: str) -> str:
        token = raw.strip()
        if not token or any(ch.isspace() or ord(ch) < 32 for ch in token):
            raise ExposureCliError(
                "invalid_cloudflare_token",
                f"Cloudflare API token from {source_desc} is empty or contains invalid characters.",
                next_action="Provide a single-line scoped Cloudflare API token.",
            )
        return token

    if token_file is not None:
        resolved = Path(os.path.abspath(Path(token_file).expanduser()))
        try:
            raw = read_private_secret(resolved)
        except (FileNotFoundError, ExposureStoreError, OSError, ValueError) as exc:
            raise ExposureCliError(
                "invalid_token_file",
                f"Unable to read Cloudflare API token file '{resolved}': {exc}",
                next_action="Store the token in an owner-only regular file (chmod 600) without symlinks.",
            ) from None
        token = _validate_token_text(raw, f"file '{resolved}'")
        return token, CredentialSource(kind="file", path=str(resolved))

    if token_env is not None:
        try:
            source = CredentialSource(kind="env", env_var=token_env)
        except ValueError as exc:
            raise ExposureCliError(
                "invalid_token_env",
                f"Invalid environment variable name {token_env!r}: {exc}",
                next_action="Specify a valid environment variable name such as CLOUDFLARE_API_TOKEN.",
            ) from None
        raw_env = os.environ.get(token_env)
        if not raw_env:
            raise ExposureCliError(
                "missing_cloudflare_token",
                f"Environment variable '{token_env}' is not set or empty.",
                next_action=f"Export {token_env} or pass --token-file <0600-path>.",
            )
        return _validate_token_text(raw_env, f"env '{token_env}'"), source

    if credential_source is not None:
        if credential_source.kind == "file" and credential_source.path:
            return _resolve_cloudflare_token(token_file=Path(credential_source.path))
        if credential_source.kind == "env" and credential_source.env_var:
            return _resolve_cloudflare_token(token_env=credential_source.env_var)

    default_env_val = os.environ.get(DEFAULT_CLOUDFLARE_TOKEN_ENV)
    if default_env_val:
        return (
            _validate_token_text(
                default_env_val, f"env '{DEFAULT_CLOUDFLARE_TOKEN_ENV}'"
            ),
            CredentialSource(kind="env", env_var=DEFAULT_CLOUDFLARE_TOKEN_ENV),
        )

    raise ExposureCliError(
        "missing_cloudflare_token",
        "Cloudflare API token not provided.",
        next_action=(
            f"Export {DEFAULT_CLOUDFLARE_TOKEN_ENV} or pass --token-file <0600-path> "
            "or --token-env <ENV_VAR>."
        ),
    )


def _default_control_request(
    activation: ActivationRecord,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Send an authenticated loopback request to the live exposure controller."""
    if activation.control_port is None or activation.control_port <= 0:
        raise ExposureCliError(
            "control_channel_unavailable",
            f"Profile '{activation.profile}' has no active control port recorded.",
            next_action=f"Inspect status with 'action-server expose status --profile {activation.profile}'.",
        )
    if not activation.control_secret_ref:
        raise ExposureCliError(
            "control_secret_missing",
            f"Profile '{activation.profile}' has no control secret reference recorded.",
        )

    # Lazy import of _exposure_runtime.control_request to avoid circular imports.
    runtime_control: Callable[..., Any] | None = None
    try:
        runtime_mod = importlib.import_module("actions.server._exposure_runtime")
        candidate = getattr(runtime_mod, "control_request", None)
        if callable(candidate):
            runtime_control = candidate
    except ImportError:
        runtime_control = None

    if runtime_control is not None:
        try:
            res = runtime_control(activation, method, path, payload)
            if inspect.isawaitable(res):
                res = _run_async(res)
            return res if isinstance(res, dict) else {"ok": True, "result": res}
        except ExposureCliError:
            raise
        except Exception as exc:
            raise ExposureCliError(
                "control_request_failed",
                _scrub_text(str(exc)),
                retryable=True,
                next_action=f"Check process state with 'action-server expose status --profile {activation.profile}'.",
            ) from None

    try:
        secret = read_private_secret(Path(activation.control_secret_ref)).strip()
    except (FileNotFoundError, ExposureStoreError, OSError, ValueError) as exc:
        raise ExposureCliError(
            "control_secret_unreadable",
            f"Unable to read control channel secret for profile '{activation.profile}': {exc}",
        ) from None

    host = (
        f"[{activation.listen_host}]"
        if ":" in activation.listen_host
        else activation.listen_host
    )
    url = f"http://{host}:{activation.control_port}/{path.lstrip('/')}"
    headers = {
        "Authorization": f"Bearer {secret}",
        "Accept": "application/json",
    }
    try:
        with httpx2.Client(
            follow_redirects=False,
            timeout=5.0,
            trust_env=False,
        ) as client:
            response = client.request(
                method.upper(),
                url,
                headers=headers,
                json=payload if payload is not None else None,
            )
    except httpx2.HTTPError as exc:
        raise ExposureCliError(
            "control_request_failed",
            _scrub_text(
                f"Failed to contact local exposure controller ({type(exc).__name__}).",
                (secret,),
            ),
            retryable=True,
            next_action=f"Check process state with 'action-server expose status --profile {activation.profile}'.",
        ) from None

    if response.status_code >= 400:
        raise ExposureCliError(
            "control_request_rejected",
            f"Local exposure controller rejected {method.upper()} {path} with HTTP {response.status_code}.",
            retryable=response.status_code >= 500,
        )
    try:
        parsed = response.json()
    except ValueError:
        return {"ok": True, "status_code": response.status_code}
    return parsed if isinstance(parsed, dict) else {"ok": True, "result": parsed}


def _invoke_control(
    control_requester: ControlRequester | None,
    activation: ActivationRecord,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    requester = (
        control_requester if control_requester is not None else _default_control_request
    )
    return requester(activation, method, path, payload)


def _journal_path(profile: str, *, create: bool = False) -> Path:
    return _actions_home(create=create) / f"exposure-{profile}.json"


def _read_journal_readonly(profile: str) -> dict[str, Any] | None:
    try:
        path = _journal_path(profile, create=False)
    except RuntimeError:
        return None
    if not path.parent.exists():
        return None
    raw = _read_state(path=path)
    if raw is None:
        return None
    if raw.get("status") == "failed" and "schema_version" not in raw:
        raise ExposureCliError(
            "journal_unreadable",
            f"Exposure journal for '{profile}' cannot be read safely ({raw.get('reason', 'unknown')}).",
            next_action="Restore the journal's owner-only permissions and integrity before retrying.",
        )
    return raw


def _read_enrollment_readonly(record: ProfileRecord) -> dict[str, Any] | None:
    if record.auth_mode != "cloudflare-access" or record.access is None:
        return None
    verifier = AccessAssertionVerifier(
        issuer=record.access.issuer,
        audience=record.access.audience,
        fetch_jwks=lambda _max_bytes, _timeout: b"",
        leeway=record.access.leeway_seconds,
    )
    try:
        home = _actions_home(create=False)
    except RuntimeError:
        return None
    if not home.exists():
        return {
            "phase": "unconfigured",
            "approved_email": record.access.approved_email,
            "subject": None,
            "pending_subject": None,
            "expires": None,
        }
    enrollment = AccessEnrollment(
        verifier,
        profile=record.profile,
        approved_email=record.access.approved_email,
    )
    try:
        return enrollment.status()
    except PermissionError as exc:
        return {
            "phase": "error",
            "approved_email": record.access.approved_email,
            "subject": None,
            "pending_subject": None,
            "expires": None,
            "error": str(exc),
        }


def _build_access_enrollment(record: ProfileRecord) -> AccessEnrollment:
    if record.auth_mode != "cloudflare-access" or record.access is None:
        raise ExposureCliError(
            "unsupported_auth_mode",
            (
                f"Profile '{record.profile}' uses auth_mode='{record.auth_mode}'; "
                "enrollment commands apply only to 'cloudflare-access' profiles."
            ),
            next_action="Use a profile configured with auth_mode='cloudflare-access'.",
        )
    verifier = AccessAssertionVerifier(
        issuer=record.access.issuer,
        audience=record.access.audience,
        fetch_jwks=lambda _max_bytes, _timeout: b"",
        leeway=record.access.leeway_seconds,
    )
    return AccessEnrollment(
        verifier,
        profile=record.profile,
        approved_email=record.access.approved_email,
    )


def _format_cloudflared_info(info: CloudflaredInfo) -> dict[str, Any]:
    return {
        "path": str(info.path) if info.path is not None else None,
        "version": info.version,
        "supported": info.supported,
        "arch": info.arch,
        "remediation": info.remediation,
    }


def _safe_delete_secret_ref(ref: str | None) -> bool:
    if not ref:
        return False
    try:
        return delete_private_secret(Path(ref))
    except (ValueError, ExposureStoreError, OSError):
        return False


def _stop_owned_connector_if_alive(activation: ActivationRecord) -> bool:
    """Stop connector_pid ONLY when connector_created proves process identity."""
    proc = _owned_live_process(activation.connector_pid, activation.connector_created)
    if proc is None:
        return False
    try:
        proc.terminate()
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return False
    try:
        proc.wait(timeout=5)
    except psutil.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            pass
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        pass
    return True


def _extract_codex_callback_port(record: ProfileRecord) -> tuple[int, bool]:
    """Return (port, from_allowlist) for Codex OAuth callback configuration."""
    if record.oauth_discovery and record.oauth_discovery.allowed_callbacks:
        for uri in record.oauth_discovery.allowed_callbacks:
            try:
                parsed = urlsplit(uri)
            except ValueError:
                continue
            if (
                parsed.hostname in ("127.0.0.1", "localhost", "::1")
                and parsed.port is not None
            ):
                return parsed.port, True
    return DEFAULT_CODEX_CALLBACK_PORT, False


def _build_control_plane(
    client: CloudflareApiClient,
    record: ProfileRecord,
    conn: ConnectionRecord | None,
    *,
    adopted_tunnel_id: str | None = None,
    on_forget_connector: Callable[[], None] | None = None,
) -> CloudflareControlPlane:
    account_id = conn.account_id if conn is not None else None
    zone_id = conn.zone_id if conn is not None else None
    if not account_id or not zone_id:
        raise ExposureCliError(
            "missing_connection_metadata",
            (
                f"Connection '{record.connection}' is missing Cloudflare account_id or zone_id "
                f"required to reconcile profile '{record.profile}'."
            ),
            next_action=f"Re-run 'action-server expose setup {record.connection} --provider cloudflare ...' to restore connection metadata.",
        )

    approved_email = (
        record.access.approved_email
        if record.access is not None
        else (conn.approved_email if conn is not None else None)
    )
    if not approved_email or "@" not in approved_email:
        approved_email = "owner@invalid.local"

    effective_adopted = adopted_tunnel_id
    if effective_adopted is None and conn is not None and conn.adopted_tunnel_id:
        effective_adopted = conn.adopted_tunnel_id
    if effective_adopted is None:
        tunnel_res = record.resources.get("tunnel")
        if tunnel_res is not None and not tunnel_res.owned and tunnel_res.remote_id:
            effective_adopted = tunnel_res.remote_id

    allowed_redirects: tuple[str, ...] = ()
    if record.oauth_discovery and record.oauth_discovery.allowed_callbacks:
        allowed_redirects = tuple(record.oauth_discovery.allowed_callbacks)

    app_extra = (
        record.resources["application"].extra
        if "application" in record.resources
        else {}
    )
    allow_any_loopback = app_extra.get("allow_any_on_loopback") == "true"
    include_path = app_extra.get("app_domain_include_path") == "true"

    return CloudflareControlPlane(
        client,
        account_id=account_id,
        zone_id=zone_id,
        profile=record.profile,
        hostname=record.hostname,
        listen_port=record.listen_port,
        approved_email=approved_email,
        listen_host=record.listen_host,
        allowed_redirect_uris=allowed_redirects,
        allow_any_on_loopback=allow_any_loopback,
        app_domain_include_path=include_path,
        adopted_tunnel_id=effective_adopted,
        binding=record.binding,
        on_forget_connector=on_forget_connector,
    )


def _seed_journal_from_profile_if_missing(record: ProfileRecord) -> bool:
    """If no journal exists yet but ProfileRecord tracks resources, materialize it."""
    if _read_journal_readonly(record.profile) is not None:
        return True
    if not record.resources:
        return False
    resources_payload: dict[str, dict[str, Any]] = {}
    for role, res in record.resources.items():
        resources_payload[role] = {
            "key": res.intent_key,
            "retired": bool(res.retired),
            "owned": bool(res.owned),
            "remote_id": res.remote_id,
        }
    journal_data = {
        "schema_version": 1,
        "binding": record.binding,
        "endpoint": record.endpoint,
        "port": record.listen_port,
        "phase": "inactive",
        "owner": None,
        "owner_pid": None,
        "owner_created": None,
        "generation": 0,
        "expires": None,
        "disposable": record.disposable,
        "persistent": False,
        "resources": resources_payload,
    }
    _write_state(journal_data, path=_journal_path(record.profile, create=True))
    return True


def _collect_plan_resources(
    record: ProfileRecord | None,
    conn: ConnectionRecord | None,
    journal: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition tracked resources into owned_to_remove and borrowed_preserved."""
    owned_remove: list[dict[str, Any]] = []
    borrowed_preserve: list[dict[str, Any]] = []

    raw_journal_resources = (
        journal.get("resources") if isinstance(journal, dict) else None
    )
    journal_resources: dict[str, Any] = (
        raw_journal_resources if isinstance(raw_journal_resources, dict) else {}
    )
    profile_resources = record.resources if record is not None else {}

    seen_roles: set[str] = set()
    for role in _REMOVE:
        entry_owned: bool | None = None
        remote_id: str | None = None
        if role in journal_resources and isinstance(journal_resources[role], dict):
            jitem = journal_resources[role]
            entry_owned = bool(jitem.get("owned", True))
            rid = jitem.get("remote_id")
            remote_id = str(rid) if isinstance(rid, str) else None
            seen_roles.add(role)
        elif role in profile_resources:
            pitem = profile_resources[role]
            entry_owned = bool(pitem.owned)
            remote_id = pitem.remote_id
            seen_roles.add(role)

        if entry_owned is None:
            continue

        if entry_owned:
            owned_remove.append(
                {
                    "role": role,
                    "remote_id": remote_id,
                    "owned": True,
                    "action": (
                        "retire_and_delete" if role in _RETIRE_ROLES else "delete"
                    ),
                }
            )
        else:
            borrowed_preserve.append(
                {
                    "role": role,
                    "remote_id": remote_id,
                    "owned": False,
                    "action": "preserve_untouched",
                }
            )

    if (
        "tunnel" not in seen_roles
        and conn is not None
        and conn.adopted_tunnel_id is not None
    ):
        borrowed_preserve.append(
            {
                "role": "tunnel",
                "remote_id": conn.adopted_tunnel_id,
                "name": conn.adopted_tunnel_name,
                "owned": False,
                "action": "preserve_untouched",
            }
        )

    return owned_remove, borrowed_preserve


# ---------------------------------------------------------------------------
# Public CLI operations
# ---------------------------------------------------------------------------


def cmd_setup(
    connection: str,
    *,
    provider: Literal["cloudflare", "static"] = "cloudflare",
    hostname_base: str | None = None,
    approved_email: str | None = None,
    account_id: str | None = None,
    zone_id: str | None = None,
    token_file: Path | None = None,
    token_env: str | None = None,
    adopt_tunnel: str | None = None,
    external_connector: bool | None = None,
    spawn_connector: bool = False,
    allowed_redirect_uris: Sequence[str] | None = None,
    allow_any_on_loopback: bool = False,
    cloudflared_path: Path | None = None,
    install_cloudflared_opt_in: bool = False,
    cloudflared_url: str | None = None,
    cloudflared_sha256: str | None = None,
    no_input: bool = False,
    api_client_factory: ApiClientFactory | None = None,
    installer: CloudflaredInstaller | None = None,
    detector: CloudflaredDetector | None = None,
) -> dict[str, Any]:
    """Configure and validate an exposure connection without publishing any endpoint."""
    conn_name = _validate_name_or_error(connection, label="connection")
    if provider not in ("cloudflare", "static"):
        raise ExposureCliError(
            "invalid_provider",
            f"Unsupported exposure provider {provider!r}; expected 'cloudflare' or 'static'.",
        )
    if not hostname_base or not hostname_base.strip():
        raise ExposureCliError(
            "missing_hostname_base",
            "A hostname base (e.g. --hostname-base mcp.example.com) is required.",
            next_action=f"Re-run 'action-server expose setup {conn_name} --provider {provider} --hostname-base <domain>'.",
        )
    try:
        normalized_host = _normalize_hostname(hostname_base)
    except ValueError as exc:
        raise ExposureCliError(
            "invalid_hostname_base",
            str(exc),
            next_action="Provide a valid DNS hostname such as mcp.example.com.",
        ) from None

    normalized_email: str | None = None
    if approved_email is not None:
        candidate_email = approved_email.strip()
        if not _EMAIL_RE.fullmatch(candidate_email):
            raise ExposureCliError(
                "invalid_approved_email",
                f"Invalid approved email address: {approved_email!r}.",
            )
        normalized_email = candidate_email

    next_start_cmd = (
        f"action-server start --expose --expose-profile <name> "
        f"--create-profile --connection {conn_name} --ttl 2h"
    )

    if external_connector and spawn_connector:
        raise ExposureCliError(
            "conflicting_options",
            "--external-connector and --spawn-connector are mutually exclusive.",
        )
    redirect_uris: list[str] = []
    for raw_uri in allowed_redirect_uris or (
        DEFAULT_OAUTH_CALLBACKS if provider == "cloudflare" else ()
    ):
        uri = str(raw_uri)
        if not _valid_redirect_uri(uri):
            raise ExposureCliError(
                "invalid_redirect_uri",
                f"Invalid OAuth redirect URI {raw_uri!r}: use an exact HTTPS URI or an "
                "explicit-port loopback HTTP URI without wildcards.",
            )
        if uri not in redirect_uris:
            redirect_uris.append(uri)
    if len(redirect_uris) > 32:
        raise ExposureCliError(
            "invalid_redirect_uri", "At most 32 OAuth redirect URIs are allowed."
        )

    if provider == "static":
        if (
            adopt_tunnel is not None
            or external_connector
            or spawn_connector
            or redirect_uris
            or allow_any_on_loopback
        ):
            raise ExposureCliError(
                "unsupported_option",
                "--adopt-tunnel, connector, and OAuth callback options are only "
                "supported with --provider cloudflare.",
            )
        record = ConnectionRecord(
            name=conn_name,
            provider="static",
            hostname_base=normalized_host,
            approved_email=normalized_email,
            capabilities={
                "auth_modes": ["static-bearer", "oauth-resource-server"],
                "no_input": bool(no_input),
            },
        )
        save_connection(record)
        return _sanitize_receipt(
            {
                "schema_version": SCHEMA_VERSION,
                "command": "expose setup",
                "ok": True,
                "connection": conn_name,
                "provider": "static",
                "hostname_base": normalized_host,
                "approved_email": normalized_email,
                "published": False,
                "no_input": bool(no_input),
                "warnings": [],
                "next_action": next_start_cmd,
            }
        )

    # Cloudflare provider setup
    effective_cf_path = cloudflared_path
    installed_cloudflared_path: Path | None = None
    if install_cloudflared_opt_in:
        if not cloudflared_url or not cloudflared_sha256:
            raise ExposureCliError(
                "missing_install_verification",
                "Opt-in cloudflared installation requires both --cloudflared-url and --cloudflared-sha256.",
                next_action="Pass --install-cloudflared with both --cloudflared-url <https-url> and --cloudflared-sha256 <64-hex>.",
            )
        try:
            dest_dir = _actions_home(create=True) / "bin"
            install_fn = installer if installer is not None else install_cloudflared
            installed_cloudflared_path = install_fn(
                dest_dir,
                expected_sha256=cloudflared_sha256,
                download_url=cloudflared_url,
            )
            effective_cf_path = installed_cloudflared_path
        except (ConnectorError, ValueError, OSError, RuntimeError) as exc:
            raise ExposureCliError(
                "cloudflared_install_failed",
                f"Verified cloudflared installation failed: {exc}",
                retryable=True,
                next_action="Verify --cloudflared-url and --cloudflared-sha256 and retry.",
            ) from None

    detect_fn = detector if detector is not None else detect_cloudflared
    cf_info = detect_fn(effective_cf_path)

    api_token, cred_source = _resolve_cloudflare_token(
        token_file=token_file,
        token_env=token_env,
    )

    client_factory = (
        api_client_factory if api_client_factory is not None else CloudflareApiClient
    )

    async def _run_preflight_and_adopt() -> tuple[Any, Any]:
        client = client_factory(api_token)
        async with client:
            preflight = await client.preflight(
                hostname_base=normalized_host,
                account_id=account_id,
                zone_id=zone_id,
                cloudflared_path=effective_cf_path,
            )
            inspection = None
            if (
                adopt_tunnel is not None
                and preflight.account_id is not None
                and preflight.entitlement_status == "ready"
                and not preflight.missing_permissions
            ):
                inspection = await client.inspect_tunnel(
                    preflight.account_id,
                    adopt_tunnel,
                    fetch_token=False,
                )
            return preflight, inspection

    try:
        preflight, inspection = _run_async(_run_preflight_and_adopt())
    except CloudflareApiError as exc:
        raise ExposureCliError(
            str(exc.code or "cloudflare_api_error"),
            _scrub_text(exc.message, (api_token,)),
            retryable=exc.retryable,
            next_action=exc.remediation,
        ) from None
    except ValueError as exc:
        raise ExposureCliError(
            "invalid_setup_parameter",
            _scrub_text(str(exc), (api_token,)),
        ) from None

    if preflight.entitlement_status != "ready" or preflight.missing_permissions:
        remediation_text = (
            "; ".join(preflight.remediation)
            if preflight.remediation
            else "Verify Cloudflare Zero Trust entitlement and API token permissions."
        )
        raise ExposureCliError(
            "cloudflare_preflight_failed",
            (
                f"Cloudflare preflight failed (entitlement={preflight.entitlement_status}, "
                f"missing_permissions={list(preflight.missing_permissions)})."
            ),
            retryable=False,
            next_action=remediation_text,
            details={
                "entitlement_status": preflight.entitlement_status,
                "missing_permissions": list(preflight.missing_permissions),
                "cloudflared": _format_cloudflared_info(cf_info),
            },
        )

    adopted_summary: dict[str, Any] | None = None
    adopted_tunnel_id: str | None = None
    adopted_tunnel_name: str | None = None
    if inspection is not None:
        if inspection.config_src != "cloudflare":
            raise ExposureCliError(
                "local_managed_tunnel",
                (
                    f"Tunnel '{inspection.name}' ({inspection.tunnel_id}) has "
                    f"config_src='{inspection.config_src}', expected 'cloudflare'."
                ),
                next_action="Use a remotely managed Cloudflare Tunnel (config_src='cloudflare') or omit --adopt-tunnel.",
            )
        existing_hostnames = sorted(
            {
                str(rule["hostname"]).strip().rstrip(".").lower()
                for rule in inspection.ingress
                if isinstance(rule, dict) and isinstance(rule.get("hostname"), str)
            }
        )
        adopted_tunnel_id = inspection.tunnel_id
        adopted_tunnel_name = inspection.name
        adopted_summary = {
            "id": inspection.tunnel_id,
            "name": inspection.name,
            "config_src": inspection.config_src,
            "status": inspection.status,
            "owned": False,
            "borrowed": True,
            "existing_ingress_hostnames": existing_hostnames,
        }

    # An adopted tunnel is normally already served by another connector (for
    # example an existing service). Never fetch its token or start a competing
    # replica unless the operator explicitly opts in.
    if external_connector is not None:
        effective_external = bool(external_connector)
    else:
        effective_external = adopted_tunnel_id is not None and not spawn_connector
    if spawn_connector:
        effective_external = False
    if effective_external and adopted_tunnel_id is None:
        raise ExposureCliError(
            "unsupported_option",
            "--external-connector requires --adopt-tunnel; dedicated tunnels are "
            "served by a Runtime-managed cloudflared process.",
        )

    warnings: list[str] = []
    if not cf_info.supported and cf_info.remediation and not effective_external:
        warnings.append(cf_info.remediation)
    if allow_any_on_loopback:
        warnings.append(
            "allow_any_on_loopback is enabled: any loopback redirect URI can register "
            "an OAuth client for this Access application."
        )

    record = ConnectionRecord(
        name=conn_name,
        provider="cloudflare",
        account_id=preflight.account_id,
        zone_id=preflight.zone_id,
        zone_name=preflight.zone_name,
        hostname_base=normalized_host,
        team_domain=preflight.team_domain,
        approved_email=normalized_email,
        credential_source=cred_source,
        adopted_tunnel_id=adopted_tunnel_id,
        adopted_tunnel_name=adopted_tunnel_name,
        external_connector=effective_external,
        cloudflared_path=str(cf_info.path.resolve()) if cf_info.path else None,
        allowed_redirect_uris=redirect_uris,
        allow_any_on_loopback=bool(allow_any_on_loopback),
        capabilities={
            "entitlement_status": preflight.entitlement_status,
            "cloudflared_supported": cf_info.supported,
            "cloudflared_version": cf_info.version,
            "adopted_tunnel_borrowed": adopted_tunnel_id is not None,
            "permission_groups": list(preflight.permission_groups),
        },
    )
    save_connection(record)

    return _sanitize_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "command": "expose setup",
            "ok": True,
            "connection": conn_name,
            "provider": "cloudflare",
            "credential_verified": preflight.token_status.lower() == "active",
            "account_id": preflight.account_id,
            "account_name": preflight.account_name,
            "zone_id": preflight.zone_id,
            "zone_name": preflight.zone_name,
            "hostname_base": normalized_host,
            "team_domain": preflight.team_domain,
            "approved_email": normalized_email,
            "credential_source": cred_source.model_dump(mode="json"),
            "entitlement_status": preflight.entitlement_status,
            "cloudflared": _format_cloudflared_info(cf_info),
            "cloudflared_installed_path": (
                str(installed_cloudflared_path)
                if installed_cloudflared_path is not None
                else None
            ),
            "adopted_tunnel": adopted_summary,
            "external_connector": effective_external,
            "oauth_callbacks": redirect_uris or list(DEFAULT_OAUTH_CALLBACKS),
            "allow_any_on_loopback": bool(allow_any_on_loopback),
            "published": False,
            "no_input": bool(no_input),
            "warnings": warnings,
            "next_action": next_start_cmd,
        },
        secrets_to_strip=(api_token,),
    )


def cmd_connect(profile: str, *, client: str = "chatgpt") -> dict[str, Any]:
    """Generate version-qualified client connection recipes for an exposure profile."""
    profile_name = _validate_name_or_error(profile, label="profile")
    client_key = client.strip().lower()
    if client_key not in _SUPPORTED_CLIENTS:
        raise ExposureCliError(
            "invalid_client",
            f"Unsupported client {client!r}; expected one of {', '.join(_SUPPORTED_CLIENTS)}.",
            next_action=f"Choose --client from: {', '.join(_SUPPORTED_CLIENTS)}.",
        )

    record = load_profile(profile_name)
    if record is None:
        raise ExposureCliError(
            "profile_not_found",
            f"Exposure profile '{profile_name}' does not exist.",
            next_action=(
                f"Create and activate it with 'action-server start --expose "
                f"--expose-profile {profile_name} --create-profile --connection <conn> --ttl 2h'."
            ),
        )

    activation = load_activation(profile_name)
    enrollment = _read_enrollment_readonly(record)

    warnings: list[str] = []
    if activation is None or activation.phase != "active":
        warnings.append(
            f"Profile '{profile_name}' is not currently active "
            f"(phase={activation.phase if activation else 'inactive'}); start Runtime with --expose before connecting."
        )

    env_var = f"ACTIONS_EXPOSE_{profile_name.upper().replace('-', '_')}_BEARER"
    prm_url = f"https://{record.hostname}/.well-known/oauth-protected-resource/mcp"
    auth_servers: list[str] = []
    if record.oauth_resource and record.oauth_resource.authorization_servers:
        auth_servers = list(record.oauth_resource.authorization_servers)
    elif record.oauth_discovery and record.oauth_discovery.authorization_server:
        auth_servers = [record.oauth_discovery.authorization_server]
    elif record.access is not None:
        auth_servers = [record.access.issuer]

    enrollment_reminder: str | None = None
    if record.auth_mode == "cloudflare-access":
        phase = (
            enrollment.get("phase") if isinstance(enrollment, dict) else "unconfigured"
        )
        if phase != "bound":
            enrollment_reminder = (
                f"First-person enrollment is currently '{phase}'. Open a bounded enrollment window with "
                f"'action-server expose enrollment --profile {profile_name} open --ttl 10m' immediately "
                "before your first OAuth sign-in (or approve a recorded pending identity with 'approve')."
            )
        else:
            enrollment_reminder = (
                "First-person enrollment is bound for this profile. Use "
                f"'action-server expose enrollment --profile {profile_name} revoke' to revoke access."
            )

    recipe: dict[str, Any]
    if client_key == "chatgpt":
        if record.auth_mode == "static-bearer":
            warnings.append(
                "ChatGPT Developer Mode requires OAuth 2.1 with PKCE and does NOT support "
                "static-bearer authentication. Recreate this profile with 'cloudflare-access' "
                "or 'oauth-resource-server', or use a client that supports static Bearer headers."
            )
            recipe = {
                "recipe_version": RECIPE_VERSION,
                "client": "chatgpt",
                "supported": False,
                "mcp_url": record.endpoint,
                "auth_requirement": "OAuth 2.1 with PKCE required (static-bearer is unsupported by ChatGPT Developer Mode)",
                "steps": [],
            }
        else:
            callbacks = (
                list(record.oauth_discovery.allowed_callbacks)
                if record.oauth_discovery and record.oauth_discovery.allowed_callbacks
                else ["https://chatgpt.com/connector_platform_oauth_redirect"]
            )
            recipe = {
                "recipe_version": RECIPE_VERSION,
                "client": "chatgpt",
                "supported": True,
                "mcp_url": record.endpoint,
                "auth_type": "OAuth 2.1 (PKCE)",
                "discovery_url": prm_url,
                "allowed_callbacks": callbacks,
                "steps": [
                    "Open ChatGPT -> Settings -> Apps & Connectors (Developer Mode) -> Create.",
                    f"Paste the exact MCP Server URL: {record.endpoint}",
                    "Select OAuth authentication and complete browser login.",
                ],
                "callback_and_rfc9207_note": (
                    "Ensure the authorization server allows the ChatGPT redirect URI and emits "
                    "consistent issuer metadata (RFC 9207 'iss' parameter when supported)."
                ),
                "enrollment_reminder": enrollment_reminder,
            }
    elif client_key == "codex":
        if record.auth_mode == "static-bearer":
            config_toml = (
                f"[mcp_servers.{profile_name}]\n"
                f'url = "{record.endpoint}"\n'
                f'bearer_token_env_var = "{env_var}"\n'
            )
            recipe = {
                "recipe_version": RECIPE_VERSION,
                "client": "codex",
                "supported": True,
                "mcp_url": record.endpoint,
                "auth_type": "static-bearer",
                "env_var": env_var,
                "secret_ref": record.effective_bearer_secret_ref,
                "commands": [
                    f'export {env_var}="$(cat "{record.effective_bearer_secret_ref or "<private-secret-file>"}")"',
                    f"codex mcp add {profile_name} --url {record.endpoint} --bearer-token-env-var {env_var}",
                ],
                "config_toml_path": "~/.codex/config.toml",
                "config_toml": config_toml,
                "security_note": (
                    "Never write raw bearer secrets directly into ~/.codex/config.toml; "
                    f'always reference bearer_token_env_var = "{env_var}".'
                ),
            }
        else:
            callback_port, from_allowlist = _extract_codex_callback_port(record)
            config_toml = (
                f"[mcp_servers.{profile_name}]\n"
                f'url = "{record.endpoint}"\n'
                f"mcp_oauth_callback_port = {callback_port}\n"
            )
            port_note = (
                f"Port {callback_port} matches the profile DCR callback allowlist."
                if from_allowlist
                else (
                    f"Ensure http://127.0.0.1:{callback_port}/callback (or your chosen "
                    "mcp_oauth_callback_port) is included in the OAuth DCR allowed_callbacks allowlist."
                )
            )
            recipe = {
                "recipe_version": RECIPE_VERSION,
                "client": "codex",
                "supported": True,
                "mcp_url": record.endpoint,
                "auth_type": "OAuth 2.1 (PKCE)",
                "mcp_oauth_callback_port": callback_port,
                "commands": [
                    f"codex mcp add {profile_name} --url {record.endpoint}",
                    f"codex mcp login {profile_name}",
                ],
                "config_toml_path": "~/.codex/config.toml",
                "config_toml": config_toml,
                "callback_note": port_note,
                "enrollment_reminder": enrollment_reminder,
            }
    elif client_key == "executor":
        if record.auth_mode == "static-bearer":
            recipe = {
                "recipe_version": RECIPE_VERSION,
                "client": "executor",
                "supported": True,
                "mcp_url": record.endpoint,
                "transport": "streamable-http",
                "auth_type": "static-bearer",
                "header_template": f"Authorization: Bearer ${env_var}",
                "env_var": env_var,
                "secret_ref": record.effective_bearer_secret_ref,
                "steps": [
                    f"Import MCP server URL into Executor: {record.endpoint}",
                    f"Configure the Authorization Bearer header using secret environment variable {env_var} (never hardcode the secret).",
                ],
            }
        else:
            recipe = {
                "recipe_version": RECIPE_VERSION,
                "client": "executor",
                "supported": True,
                "mcp_url": record.endpoint,
                "transport": "streamable-http",
                "auth_type": "OAuth 2.1 (PKCE)",
                "discovery_url": prm_url,
                "auth_servers": auth_servers,
                "steps": [
                    f"Import MCP server URL into Executor: {record.endpoint}",
                    f"Enable OAuth discovery (RFC 9728 metadata at {prm_url}) and complete OAuth sign-in.",
                ],
                "enrollment_reminder": enrollment_reminder,
            }
    else:  # generic
        recipe = {
            "recipe_version": RECIPE_VERSION,
            "client": "generic",
            "supported": True,
            "mcp_url": record.endpoint,
            "transport": "streamable-http",
            "mcp_protocol_version": MCP_PROTOCOL_VERSION,
            "required_headers": {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
            },
            "auth_mode": record.auth_mode,
            "auth_requirement": (
                f"Supply 'Authorization: Bearer ${env_var}' loaded from private secret file."
                if record.auth_mode == "static-bearer"
                else "Complete OAuth 2.1 PKCE discovery and present authenticated credentials."
            ),
            "discovery_url": (
                prm_url
                if record.auth_mode in ("oauth-resource-server", "cloudflare-access")
                else None
            ),
            "auth_servers": auth_servers if auth_servers else None,
            "enrollment_reminder": enrollment_reminder,
        }

    return _sanitize_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "command": "expose connect",
            "ok": True,
            "profile": record.profile,
            "endpoint": record.endpoint,
            "auth_mode": record.auth_mode,
            "policy_revision": record.policy_revision,
            "capabilities": [
                pin.model_dump(mode="json") for pin in record.capabilities
            ],
            "activation_phase": activation.phase if activation else "inactive",
            "expires_at": activation.expires_at if activation else None,
            "persistent": activation.persistent if activation else False,
            "enrollment": enrollment,
            "warnings": warnings,
            "recipe": recipe,
        }
    )


def _status_for_profile(
    profile_name: str,
    *,
    control_requester: ControlRequester | None = None,
) -> dict[str, Any]:
    record = load_profile(profile_name)
    activation = load_activation(profile_name)
    journal = _read_journal_readonly(profile_name)

    if record is None and activation is None and journal is None:
        return {
            "schema_version": SCHEMA_VERSION,
            "command": "expose status",
            "ok": True,
            "profile": profile_name,
            "exists": False,
            "state": "absent",
            "phase": "absent",
            "cleanup_pending": False,
            "owner_unverified": False,
            "owner_alive": False,
        }

    enrollment = _read_enrollment_readonly(record) if record is not None else None

    phase: str = activation.phase if activation is not None else "inactive"
    recorded_phase: str = phase
    owner_alive = False
    owner_unverified = False
    cleanup_pending = phase in ("stopping", "destroying", "cleanup_pending")
    live_reachable = False
    live_status: dict[str, Any] | None = None
    live_error: str | None = None
    next_action: str | None = None

    if activation is not None and activation.phase in (
        "starting",
        "active",
        "stopping",
    ):
        proc = _owned_live_process(activation.pid, activation.process_created)
        if proc is not None:
            owner_alive = True
            if activation.control_port is not None:
                try:
                    live_status = _invoke_control(
                        control_requester,
                        activation,
                        "GET",
                        "/_control/status",
                        None,
                    )
                    live_reachable = True
                except ExposureCliError as exc:
                    live_error = exc.message
                except Exception as exc:
                    live_error = _scrub_text(str(exc))
        else:
            phase = "stale"
            cleanup_pending = True
            owner_unverified = True
            next_action = f"action-server expose reconcile --profile {profile_name}"
    elif journal is not None and journal.get("phase") in (
        "preparing",
        "stopping",
        "destroying",
    ):
        cleanup_pending = True
        next_action = f"action-server expose reconcile --profile {profile_name}"

    return _sanitize_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "command": "expose status",
            "ok": True,
            "profile": profile_name,
            "exists": record is not None or activation is not None,
            "state": phase,
            "phase": phase,
            "recorded_phase": recorded_phase,
            "provider": record.provider if record is not None else None,
            "auth_mode": record.auth_mode if record is not None else None,
            "endpoint": record.endpoint if record is not None else None,
            "policy_revision": record.policy_revision if record is not None else None,
            "disposable": record.disposable if record is not None else None,
            "capabilities_count": len(record.capabilities) if record is not None else 0,
            "activation_id": activation.activation_id if activation else None,
            "generation": activation.generation if activation else None,
            "expires_at": activation.expires_at if activation else None,
            "persistent": activation.persistent if activation else False,
            "readiness": (
                activation.readiness.model_dump(mode="json") if activation else None
            ),
            "cleanup_receipt": (
                activation.cleanup_receipt.model_dump(mode="json")
                if activation and activation.cleanup_receipt
                else None
            ),
            "enrollment": enrollment,
            "owner_alive": owner_alive,
            "owner_unverified": owner_unverified,
            "cleanup_pending": cleanup_pending,
            "live_reachable": live_reachable,
            "live_status": live_status,
            "live_error": live_error,
            "next_action": next_action,
        }
    )


def cmd_status(
    profile: str | None = None,
    *,
    control_requester: ControlRequester | None = None,
) -> dict[str, Any]:
    """Strictly read-only status inspection for native exposure profiles."""
    if profile is not None:
        profile_name = _validate_name_or_error(profile, label="profile")
        return _status_for_profile(profile_name, control_requester=control_requester)

    profiles = list_profiles()
    activations = list_activations()
    names = sorted({p.profile for p in profiles} | {a.profile for a in activations})
    if names:
        items = [
            _status_for_profile(name, control_requester=control_requester)
            for name in names
        ]
        return _sanitize_receipt(
            {
                "schema_version": SCHEMA_VERSION,
                "command": "expose status",
                "ok": True,
                "profiles": items,
            }
        )

    legacy = _legacy_expose_status()
    return _sanitize_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "command": "expose status",
            "ok": True,
            "profiles": [],
            "legacy_tunnel": legacy,
        }
    )


def cmd_stop(
    profile: str,
    *,
    control_requester: ControlRequester | None = None,
    api_client_factory: ApiClientFactory | None = None,
) -> dict[str, Any]:
    """Stop an active exposure via its live controller or safely clean up a crashed owner."""
    _ = api_client_factory  # Reserved for consistent injectable CLI signature.
    profile_name = _validate_name_or_error(profile, label="profile")
    record = load_profile(profile_name)
    activation = load_activation(profile_name)

    if record is None and activation is None:
        return _sanitize_receipt(
            {
                "schema_version": SCHEMA_VERSION,
                "command": "expose stop",
                "ok": True,
                "profile": profile_name,
                "state": "absent",
                "phase": "absent",
                "stopped": False,
                "message": f"Exposure profile '{profile_name}' does not exist.",
            }
        )

    if activation is None or activation.phase in (
        "inactive",
        "destroyed",
        "cleanup_pending",
    ):
        current_phase = activation.phase if activation is not None else "inactive"
        remediation = (
            activation.cleanup_receipt.remediation
            if activation and activation.cleanup_receipt
            else None
        )
        if current_phase == "cleanup_pending" and not remediation:
            remediation = (
                f"Run 'action-server expose reconcile --profile {profile_name}' "
                f"or 'action-server expose teardown --profile {profile_name}'."
            )
        return _sanitize_receipt(
            {
                "schema_version": SCHEMA_VERSION,
                "command": "expose stop",
                "ok": True,
                "profile": profile_name,
                "state": "already_inactive",
                "phase": current_phase,
                "stopped": False,
                "cleanup_receipt": (
                    activation.cleanup_receipt.model_dump(mode="json")
                    if activation and activation.cleanup_receipt
                    else None
                ),
                "remediation": remediation,
                "message": f"Exposure profile '{profile_name}' is already {current_phase}.",
            }
        )

    owner_proc = _owned_live_process(activation.pid, activation.process_created)
    if owner_proc is not None:
        if activation.control_port is None:
            raise ExposureCliError(
                "control_channel_unavailable",
                f"Exposure profile '{profile_name}' is owned by live PID {activation.pid} but has no control_port.",
                next_action="Stop the owning Action Server process directly or inspect its logs.",
            )
        control_response = _invoke_control(
            control_requester,
            activation,
            "POST",
            "/_control/stop",
            {"profile": profile_name},
        )
        refreshed = load_activation(profile_name)
        final_phase = (
            refreshed.phase
            if refreshed is not None
            else str(control_response.get("phase") or "inactive")
        )
        receipt_dict: dict[str, Any] | None = None
        if refreshed is not None and refreshed.cleanup_receipt is not None:
            receipt_dict = refreshed.cleanup_receipt.model_dump(mode="json")
        elif isinstance(control_response.get("cleanup_receipt"), dict):
            receipt_dict = control_response["cleanup_receipt"]
        return _sanitize_receipt(
            {
                "schema_version": SCHEMA_VERSION,
                "command": "expose stop",
                "ok": True,
                "profile": profile_name,
                "state": "stopped",
                "phase": final_phase,
                "stopped": True,
                "via": "control_channel",
                "local_runtime_running": True,
                "control_response": control_response,
                "cleanup_receipt": receipt_dict,
            }
        )

    # Crashed owner recovery path: NEVER kill unverified PIDs.
    now_iso = _utc_now_iso()
    connector_stopped = _stop_owned_connector_if_alive(activation)
    control_secret_removed = _safe_delete_secret_ref(activation.control_secret_ref)

    needs_remote_teardown = bool(record is not None and record.disposable)
    new_phase: Literal["inactive", "cleanup_pending"] = (
        "cleanup_pending" if needs_remote_teardown else "inactive"
    )
    pending_steps = ["remote_teardown"] if needs_remote_teardown else []
    remediation = (
        (
            f"Owning Runtime process died before disposable teardown completed. "
            f"Run 'action-server expose reconcile --profile {profile_name}' or "
            f"'action-server expose teardown --profile {profile_name}' to finish remote cleanup."
        )
        if needs_remote_teardown
        else (
            f"Owning Runtime process was already dead; local exposure state was marked inactive. "
            f"Run 'action-server expose teardown --profile {profile_name}' to remove remote resources if desired."
        )
    )
    cleanup_receipt = CleanupReceipt(
        local_denied_at=now_iso,
        streams_closed_at=now_iso,
        connector_retired_at=now_iso if connector_stopped else None,
        secrets_removed_at=now_iso if control_secret_removed else None,
        pending_steps=pending_steps,
        remediation=remediation,
    )
    updated_activation = activation.model_copy(
        update={
            "phase": new_phase,
            "pid": None,
            "process_created": None,
            "control_port": None,
            "control_secret_ref": None,
            "connector_pid": None,
            "connector_created": None,
            "readiness": ReadinessRecord(stage="stopped"),
            "cleanup_receipt": cleanup_receipt,
        }
    )
    save_activation(updated_activation)

    return _sanitize_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "command": "expose stop",
            "ok": True,
            "profile": profile_name,
            "state": "recovered_crashed_owner",
            "phase": new_phase,
            "stopped": True,
            "owner_process_dead": True,
            "connector_stopped": connector_stopped,
            "control_secret_removed": control_secret_removed,
            "cleanup_receipt": cleanup_receipt.model_dump(mode="json"),
            "remediation": remediation,
        }
    )


def cmd_update(
    profile: str,
    *,
    current_pins: Sequence[CapabilityPin] | None = None,
    select_capabilities: Sequence[str] | None = None,
    approve_diff: bool = False,
    no_input: bool = False,
    catalog_loader: CatalogLoader | None = None,
) -> dict[str, Any]:
    """Diff and optionally approve updated capability contract pins for a profile."""
    profile_name = _validate_name_or_error(profile, label="profile")
    record = load_profile(profile_name)
    if record is None:
        raise ExposureCliError(
            "profile_not_found",
            f"Exposure profile '{profile_name}' does not exist.",
        )

    selected_list = (
        list(select_capabilities) if select_capabilities is not None else None
    )
    loaded_pins: list[CapabilityPin]
    if current_pins is not None:
        all_pins = [
            pin if isinstance(pin, CapabilityPin) else CapabilityPin.model_validate(pin)
            for pin in current_pins
        ]
        if selected_list is not None:
            wanted = set(selected_list)
            loaded_pins = [p for p in all_pins if p.name in wanted]
            found = {p.name for p in loaded_pins}
            missing = sorted(wanted - found)
            if missing:
                raise ExposureCliError(
                    "unknown_capability",
                    f"Requested capabilities not found in catalog: {', '.join(missing)}.",
                )
        else:
            loaded_pins = list(all_pins)
    elif catalog_loader is not None:
        loaded_pins = [
            pin if isinstance(pin, CapabilityPin) else CapabilityPin.model_validate(pin)
            for pin in catalog_loader(record, selected_list)
        ]
    else:
        raise ExposureCliError(
            "catalog_unavailable",
            "Cannot compute capability diff without current catalog pins or a catalog_loader.",
            next_action="Run 'expose update' with loaded action packages or provide current_pins.",
        )

    candidate_pins = sorted(loaded_pins, key=lambda p: (p.kind, p.name))
    old_map = {(p.kind, p.name): p for p in record.capabilities}
    new_map = {(p.kind, p.name): p for p in candidate_pins}

    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    contract_changed: list[dict[str, Any]] = []
    unchanged: list[dict[str, Any]] = []

    for key in sorted(set(old_map) | set(new_map)):
        old_pin = old_map.get(key)
        new_pin = new_map.get(key)
        if old_pin is None and new_pin is not None:
            added.append(new_pin.model_dump(mode="json"))
        elif old_pin is not None and new_pin is None:
            removed.append(old_pin.model_dump(mode="json"))
        elif old_pin is not None and new_pin is not None:
            if old_pin.contract_sha256 != new_pin.contract_sha256:
                contract_changed.append(
                    {
                        "name": new_pin.name,
                        "kind": new_pin.kind,
                        "old_contract_sha256": old_pin.contract_sha256,
                        "new_contract_sha256": new_pin.contract_sha256,
                    }
                )
            else:
                unchanged.append(new_pin.model_dump(mode="json"))

    has_diff = bool(added or removed or contract_changed)
    diff_payload = {
        "added": added,
        "removed": removed,
        "contract_changed": contract_changed,
        "unchanged": unchanged,
    }

    if not has_diff:
        return _sanitize_receipt(
            {
                "schema_version": SCHEMA_VERSION,
                "command": "expose update",
                "ok": True,
                "profile": profile_name,
                "applied": False,
                "has_diff": False,
                "policy_revision": record.policy_revision,
                "client_refresh_required": False,
                "no_input": bool(no_input),
                "diff": diff_payload,
            }
        )

    if not approve_diff:
        return _sanitize_receipt(
            {
                "schema_version": SCHEMA_VERSION,
                "command": "expose update",
                "ok": True,
                "profile": profile_name,
                "applied": False,
                "has_diff": True,
                "approval_required": True,
                "policy_revision": record.policy_revision,
                "client_refresh_required": False,
                "no_input": bool(no_input),
                "diff": diff_payload,
                "next_action": f"action-server expose update --profile {profile_name} --approve-diff",
            }
        )

    previous_revision = record.policy_revision
    new_revision = uuid4().hex
    updated = record.model_copy(
        update={
            "capabilities": candidate_pins,
            "policy_revision": new_revision,
            "updated_at": _utc_now_iso(),
        }
    )
    save_profile(updated)

    return _sanitize_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "command": "expose update",
            "ok": True,
            "profile": profile_name,
            "applied": True,
            "has_diff": True,
            "previous_policy_revision": previous_revision,
            "policy_revision": new_revision,
            "capabilities": [p.model_dump(mode="json") for p in candidate_pins],
            "diff": diff_payload,
            "client_refresh_required": True,
            "no_input": bool(no_input),
            "next_action": (
                "Refresh or reconnect MCP clients so they pick up the updated capability catalog "
                f"(policy_revision={new_revision})."
            ),
        }
    )


def cmd_enrollment(
    profile: str,
    action: str,
    *,
    ttl_seconds: float = 600.0,
    subject: str | None = None,
    control_requester: ControlRequester | None = None,
) -> dict[str, Any]:
    """Manage Cloudflare Access first-person enrollment for an exposure profile."""
    profile_name = _validate_name_or_error(profile, label="profile")
    normalized_action = action.strip().lower()
    if normalized_action not in _SUPPORTED_ENROLLMENT_ACTIONS:
        raise ExposureCliError(
            "invalid_enrollment_action",
            (
                f"Unsupported enrollment action {action!r}; "
                f"expected one of {', '.join(_SUPPORTED_ENROLLMENT_ACTIONS)}."
            ),
        )

    record = load_profile(profile_name)
    if record is None:
        raise ExposureCliError(
            "profile_not_found",
            f"Exposure profile '{profile_name}' does not exist.",
        )

    enrollment = _build_access_enrollment(record)
    assert record.access is not None

    activation = load_activation(profile_name)
    live_active = (
        activation is not None
        and activation.phase == "active"
        and activation.control_port is not None
        and _owned_live_process(activation.pid, activation.process_created) is not None
    )
    live_notified = False
    control_response: dict[str, Any] | None = None

    if (
        normalized_action in ("open", "revoke", "reset")
        and activation is not None
        and activation.phase in ("starting", "active", "stopping")
        and _owned_live_process(activation.pid, activation.process_created) is not None
        and not live_active
    ):
        raise ExposureCliError(
            "owner_unavailable",
            "The live Runtime is not ready to manage enrollment.",
            next_action="Wait for the Runtime to become active or stop it before retrying.",
        )

    try:
        if normalized_action == "status":
            pass
        elif normalized_action == "open":
            if (
                isinstance(ttl_seconds, bool)
                or not isinstance(ttl_seconds, (int, float))
                or not math.isfinite(ttl_seconds)
                or not (0 < float(ttl_seconds) <= 600.0)
            ):
                raise ExposureCliError(
                    "invalid_enrollment_ttl",
                    "Enrollment window --ttl must be finite and between 1 and 600 seconds.",
                )
            now = time.time()
            if (
                activation is not None
                and activation.phase == "active"
                and activation.expires_epoch is not None
            ):
                lease_expires = float(activation.expires_epoch)
                if lease_expires <= now:
                    raise ExposureCliError(
                        "lease_expired",
                        f"Active exposure lease for '{profile_name}' has already expired.",
                    )
            else:
                lease_expires = now + float(ttl_seconds) + 1.0
            if live_active and activation is not None:
                control_response = _invoke_control(
                    control_requester,
                    activation,
                    "POST",
                    "/_control/enrollment/open",
                    {
                        "profile": profile_name,
                        "seconds": float(ttl_seconds),
                        "ttl_seconds": float(ttl_seconds),
                    },
                )
                live_notified = True
            else:
                enrollment.open_window(
                    seconds=float(ttl_seconds), lease_expires=lease_expires
                )
        elif normalized_action == "approve":
            if not subject or not subject.strip():
                raise ExposureCliError(
                    "missing_subject",
                    "Approving a pending enrollment identity requires --subject <subject>.",
                )
            clean_subject = subject.strip()
            enrollment.approve_pending(clean_subject)
            updated_access = record.access.model_copy(
                update={"enrolled_subject": clean_subject}
            )
            save_profile(
                record.model_copy(
                    update={"access": updated_access, "updated_at": _utc_now_iso()}
                )
            )
        elif normalized_action == "revoke":
            if live_active and activation is not None:
                control_response = _invoke_control(
                    control_requester,
                    activation,
                    "POST",
                    "/_control/enrollment/revoke",
                    {"profile": profile_name},
                )
                live_notified = True
            else:
                enrollment.revoke()
                updated_access = record.access.model_copy(
                    update={"enrolled_subject": None}
                )
                save_profile(
                    record.model_copy(
                        update={"access": updated_access, "updated_at": _utc_now_iso()}
                    )
                )
        elif normalized_action == "reset":
            if live_active and activation is not None:
                control_response = _invoke_control(
                    control_requester,
                    activation,
                    "POST",
                    "/_control/enrollment/revoke",
                    {"profile": profile_name},
                )
                live_notified = True
            enrollment.reset()
            # Clear the local enrollment file safely so status returns 'unconfigured'.
            enroll_path = enrollment._path
            try:
                _reject_reparse_ancestors(enroll_path.parent)
                meta = enroll_path.lstat()
                if not _is_reparse_point(meta) and stat.S_ISREG(meta.st_mode):
                    enroll_path.unlink()
            except FileNotFoundError:
                pass
            updated_access = record.access.model_copy(update={"enrolled_subject": None})
            save_profile(
                record.model_copy(
                    update={"access": updated_access, "updated_at": _utc_now_iso()}
                )
            )
    except ExposureCliError:
        raise
    except (PermissionError, ValueError) as exc:
        raise ExposureCliError("enrollment_error", str(exc)) from None

    return _sanitize_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "command": "expose enrollment",
            "ok": True,
            "profile": profile_name,
            "action": normalized_action,
            "enrollment": enrollment.status(),
            "live_notified": live_notified,
            "control_response": control_response,
        }
    )


def cmd_reconcile(
    profile: str,
    *,
    plan_only: bool = False,
    token_file: Path | None = None,
    token_env: str | None = None,
    api_client_factory: ApiClientFactory | None = None,
) -> dict[str, Any]:
    """Inspect or recover incomplete/crashed owned exposure state without touching unowned resources."""
    profile_name = _validate_name_or_error(profile, label="profile")
    record = load_profile(profile_name)
    activation = load_activation(profile_name)
    journal = _read_journal_readonly(profile_name)

    if record is None and activation is None and journal is None:
        raise ExposureCliError(
            "profile_not_found",
            f"Exposure profile '{profile_name}' does not exist.",
        )

    if record is None and journal is not None and journal.get("phase") != "destroyed":
        raise ExposureCliError(
            "profile_record_missing",
            f"Cannot reconcile '{profile_name}': its profile record is missing while its journal still tracks provisioning.",
            next_action="Restore the matching profile and connection records before retrying reconciliation.",
        )

    conn = load_connection(record.connection) if record is not None else None
    owner_alive = (
        activation is not None
        and activation.phase in ("starting", "active", "stopping")
        and _owned_live_process(activation.pid, activation.process_created) is not None
    )
    crashed_owner = (
        activation is not None
        and activation.phase in ("starting", "active", "stopping")
        and not owner_alive
    )
    journal_phase = (
        str(journal.get("phase"))
        if isinstance(journal, dict) and journal.get("phase")
        else None
    )
    owned_resources, borrowed_resources = _collect_plan_resources(record, conn, journal)

    planned_actions: list[str] = []
    if crashed_owner:
        planned_actions.append("recover_crashed_owner")
    if activation is not None and _owned_live_process(
        activation.connector_pid, activation.connector_created
    ):
        planned_actions.append("stop_orphaned_connector")
    should_destroy_remote = bool(
        (record is not None and (record.disposable or record.provisioning_pending))
        or (activation is not None and activation.phase == "cleanup_pending")
        or journal_phase in ("preparing", "destroying")
    )
    if should_destroy_remote and owned_resources:
        for res in owned_resources:
            planned_actions.append(f"{res['action']}:{res['role']}")
    for res in borrowed_resources:
        planned_actions.append(f"preserve_borrowed:{res['role']}")

    if plan_only:
        return _sanitize_receipt(
            {
                "schema_version": SCHEMA_VERSION,
                "command": "expose reconcile",
                "plan_only": True,
                "ok": True,
                "profile": profile_name,
                "provider": record.provider if record is not None else None,
                "activation_phase": activation.phase
                if activation is not None
                else None,
                "journal_phase": journal_phase,
                "owner_alive": owner_alive,
                "crashed_owner_detected": crashed_owner,
                "owned_resources": owned_resources,
                "borrowed_resources_preserved": borrowed_resources,
                "planned_actions": planned_actions,
                "cleanup_pending": bool(
                    crashed_owner or (should_destroy_remote and owned_resources)
                ),
            }
        )

    if owner_alive and activation is not None:
        raise ExposureCliError(
            "owner_process_alive",
            f"Exposure profile '{profile_name}' is actively owned by running PID {activation.pid}.",
            next_action=f"Stop it first with 'action-server expose stop --profile {profile_name}'.",
        )

    if (
        record is not None
        and journal is None
        and should_destroy_remote
        and record.resources
    ):
        _seed_journal_from_profile_if_missing(record)
        journal = _read_journal_readonly(profile_name)

    now_iso = _utc_now_iso()
    recovered_owner = False
    connector_stopped = False
    control_secret_removed = False
    if crashed_owner and activation is not None:
        recovered_owner = True
        connector_stopped = _stop_owned_connector_if_alive(activation)
        control_secret_removed = _safe_delete_secret_ref(activation.control_secret_ref)

    remaining_steps: list[str] = []
    remediation: str | None = None
    connector_retired_at: str | None = now_iso if connector_stopped else None
    app_tokens_revoked_at: str | None = None
    secrets_removed_at: str | None = now_iso if control_secret_removed else None
    final_phase: Literal["inactive", "destroyed", "cleanup_pending"] = "inactive"
    reconcile_receipt: dict[str, Any] | None = None

    has_remote_work = bool(
        record is not None
        and record.provider == "cloudflare"
        and journal is not None
        and (
            journal_phase in ("preparing", "active", "stopping", "destroying")
            or (should_destroy_remote and bool(owned_resources))
        )
    )

    if has_remote_work and record is not None:
        api_token, _cred_source = _resolve_cloudflare_token(
            token_file=token_file,
            token_env=token_env,
            credential_source=conn.credential_source if conn is not None else None,
        )
        client_factory = (
            api_client_factory
            if api_client_factory is not None
            else CloudflareApiClient
        )

        def _forget_reconcile_secret() -> None:
            _safe_delete_secret_ref(record.effective_connector_secret_ref)

        async def _run_reconcile() -> tuple[dict[str, Any], bool, bool]:
            client = client_factory(api_token)
            async with client:
                control = _build_control_plane(
                    client,
                    record,
                    conn,
                    on_forget_connector=_forget_reconcile_secret,
                )
                manager = TunnelManager(preferred_provider=TunnelProvider.CLOUDFLARE)
                session = ExposureSession(
                    manager,
                    control,
                    profile=record.profile,
                    endpoint=record.endpoint,
                    binding=record.binding,
                    port=record.listen_port,
                )
                result = await session.reconcile_cleanup(destroy=should_destroy_remote)
                tunnel_retired = bool(
                    any(control._tunnel_connector_forgotten.values())
                    or control.adopted_tunnel_id is not None
                )
                app_revoked = bool(any(control._app_tokens_revoked.values()))
                return result, tunnel_retired, app_revoked

        try:
            reconcile_receipt, tunnel_retired, app_revoked = _run_async(
                _run_reconcile()
            )
            if tunnel_retired:
                connector_retired_at = _utc_now_iso()
            if app_revoked:
                app_tokens_revoked_at = _utc_now_iso()
            final_phase = (
                "destroyed"
                if reconcile_receipt.get("phase") == "destroyed"
                else "inactive"
            )
        except (CloudflareApiError, RuntimeError, TimeoutError, ValueError) as exc:
            refreshed_journal = _read_journal_readonly(profile_name)
            rem_owned, _ = _collect_plan_resources(record, conn, refreshed_journal)
            remaining_steps = [f"{r['action']}:{r['role']}" for r in rem_owned] or [
                "remote_reconcile"
            ]
            err_msg = _scrub_text(str(exc), (api_token,))
            remediation = (
                f"Reconcile did not finish remote cleanup ({err_msg}). "
                f"Fix connectivity/credentials and retry 'action-server expose reconcile --profile {profile_name}'."
            )
            cleanup = CleanupReceipt(
                local_denied_at=now_iso,
                streams_closed_at=now_iso,
                connector_retired_at=connector_retired_at,
                app_tokens_revoked_at=app_tokens_revoked_at,
                secrets_removed_at=secrets_removed_at,
                pending_steps=remaining_steps,
                remediation=remediation,
            )
            if activation is not None:
                save_activation(
                    activation.model_copy(
                        update={
                            "phase": "cleanup_pending",
                            "pid": None,
                            "process_created": None,
                            "control_port": None,
                            "control_secret_ref": None,
                            "connector_pid": None,
                            "connector_created": None,
                            "readiness": ReadinessRecord(stage="stopped"),
                            "cleanup_receipt": cleanup,
                        }
                    )
                )
            raise ExposureCliError(
                "reconcile_failed",
                err_msg,
                retryable=True,
                next_action=remediation,
                details={
                    "profile": profile_name,
                    "phase": "cleanup_pending",
                    "remaining_steps": remaining_steps,
                    "cleanup_receipt": cleanup.model_dump(mode="json"),
                },
            ) from None

    final_cleanup = CleanupReceipt(
        local_denied_at=now_iso,
        streams_closed_at=now_iso,
        connector_retired_at=connector_retired_at,
        app_tokens_revoked_at=app_tokens_revoked_at,
        secrets_removed_at=secrets_removed_at,
        pending_steps=remaining_steps,
        remediation=remediation,
    )
    if activation is not None:
        save_activation(
            activation.model_copy(
                update={
                    "phase": final_phase,
                    "pid": None,
                    "process_created": None,
                    "control_port": None,
                    "control_secret_ref": None,
                    "connector_pid": None,
                    "connector_created": None,
                    "readiness": ReadinessRecord(stage="stopped"),
                    "cleanup_receipt": final_cleanup,
                }
            )
        )

    return _sanitize_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "command": "expose reconcile",
            "plan_only": False,
            "ok": True,
            "profile": profile_name,
            "phase": final_phase,
            "recovered_owner": recovered_owner,
            "connector_stopped": connector_stopped,
            "remaining_steps": remaining_steps,
            "borrowed_resources_preserved": borrowed_resources,
            "journal_receipt": reconcile_receipt,
            "cleanup_receipt": final_cleanup.model_dump(mode="json"),
            "remediation": remediation,
        }
    )


def cmd_teardown(
    profile: str,
    *,
    plan_only: bool = False,
    token_file: Path | None = None,
    token_env: str | None = None,
    control_requester: ControlRequester | None = None,
    api_client_factory: ApiClientFactory | None = None,
) -> dict[str, Any]:
    """Fail-closed teardown of an exposure profile, preserving borrowed resources."""
    profile_name = _validate_name_or_error(profile, label="profile")
    record = load_profile(profile_name)
    activation = load_activation(profile_name)
    journal = _read_journal_readonly(profile_name)

    if record is None and activation is None and journal is None:
        return _sanitize_receipt(
            {
                "schema_version": SCHEMA_VERSION,
                "command": "expose teardown",
                "plan_only": bool(plan_only),
                "ok": True,
                "profile": profile_name,
                "state": "absent",
                "phase": "absent",
                "already_destroyed": False,
                "message": f"Exposure profile '{profile_name}' does not exist.",
            }
        )

    if record is None and journal is not None and journal.get("phase") != "destroyed":
        raise ExposureCliError(
            "profile_record_missing",
            f"Cannot tear down '{profile_name}': its profile record is missing while its journal still tracks provisioning.",
            next_action="Restore the matching profile and connection records before retrying teardown.",
        )

    journal_destroyed = journal is None or journal.get("phase") == "destroyed"
    if (
        record is None
        and activation is not None
        and activation.phase == "destroyed"
        and journal_destroyed
    ):
        return _sanitize_receipt(
            {
                "schema_version": SCHEMA_VERSION,
                "command": "expose teardown",
                "plan_only": bool(plan_only),
                "ok": True,
                "profile": profile_name,
                "state": "destroyed",
                "phase": "destroyed",
                "already_destroyed": True,
                "cleanup_receipt": (
                    activation.cleanup_receipt.model_dump(mode="json")
                    if activation.cleanup_receipt
                    else None
                ),
                "message": f"Exposure profile '{profile_name}' was already torn down.",
            }
        )

    conn = load_connection(record.connection) if record is not None else None
    owned_remove, borrowed_preserve = _collect_plan_resources(record, conn, journal)
    local_secrets_to_remove = [
        ref
        for ref in (
            *(record.all_secret_refs() if record is not None else []),
            activation.control_secret_ref if activation is not None else None,
        )
        if ref
    ]
    live_stop_required = bool(
        activation is not None
        and activation.phase in ("starting", "active", "stopping")
    )

    if plan_only:
        return _sanitize_receipt(
            {
                "schema_version": SCHEMA_VERSION,
                "command": "expose teardown",
                "plan_only": True,
                "ok": True,
                "profile": profile_name,
                "provider": record.provider if record is not None else None,
                "plan": {
                    "live_stop_required": live_stop_required,
                    "owned_resources_to_remove": owned_remove,
                    "borrowed_resources_preserved": borrowed_preserve,
                    "local_files_to_remove": local_secrets_to_remove,
                    "profile_record_to_delete": record.profile if record else None,
                },
            }
        )

    # Step 1: Stop live exposure FIRST so local admission & connector close before remote teardown.
    local_denied_at: str | None = None
    streams_closed_at: str | None = None
    assertion_expires_at: str | None = None
    connector_retired_at: str | None = None
    app_tokens_revoked_at: str | None = None

    if live_stop_required:
        stop_result = cmd_stop(
            profile_name,
            control_requester=control_requester,
            api_client_factory=api_client_factory,
        )
        activation = load_activation(profile_name)
        stop_cleanup = stop_result.get("cleanup_receipt")
        if isinstance(stop_cleanup, dict):
            local_denied_at = stop_cleanup.get("local_denied_at")
            streams_closed_at = stop_cleanup.get("streams_closed_at")
            assertion_expires_at = stop_cleanup.get("assertion_expires_at")
            connector_retired_at = stop_cleanup.get("connector_retired_at")

    now_iso = _utc_now_iso()
    local_denied_at = local_denied_at or now_iso
    streams_closed_at = streams_closed_at or now_iso
    if assertion_expires_at is None and activation is not None:
        assertion_expires_at = activation.expires_at

    # Step 2: Remote Cloudflare fail-closed teardown (never deletes borrowed tunnels).
    needs_cloudflare_destroy = bool(
        record is not None
        and record.provider == "cloudflare"
        and (
            (journal is not None and journal.get("phase") != "destroyed")
            or bool(record.resources)
        )
    )

    def _persist_cleanup_pending(
        err_code: str, err_msg: str, pending_steps: list[str]
    ) -> NoReturn:
        reconcile_hint = (
            f"'action-server expose reconcile --profile {profile_name}' or "
            if err_code != "local_secret_removal_failed"
            else ""
        )
        remediation = (
            f"Local exposure is denied and stopped, but cleanup failed ({err_msg}). "
            f"Resolve the cleanup failure and retry {reconcile_hint}"
            f"'action-server expose teardown --profile {profile_name}'."
        )
        pending_receipt = CleanupReceipt(
            local_denied_at=local_denied_at,
            streams_closed_at=streams_closed_at,
            assertion_expires_at=assertion_expires_at,
            connector_retired_at=connector_retired_at,
            app_tokens_revoked_at=app_tokens_revoked_at,
            secrets_removed_at=None,
            pending_steps=pending_steps,
            remediation=remediation,
        )
        base_act = activation or ActivationRecord(
            activation_id=uuid4().hex,
            profile=profile_name,
            generation=0,
            phase="cleanup_pending",
            listen_host=record.listen_host if record else "127.0.0.1",
            listen_port=record.listen_port if record else 8080,
        )
        save_activation(
            base_act.model_copy(
                update={
                    "phase": "cleanup_pending",
                    "pid": None,
                    "process_created": None,
                    "control_port": None,
                    "connector_pid": None,
                    "connector_created": None,
                    "readiness": ReadinessRecord(stage="stopped"),
                    "cleanup_receipt": pending_receipt,
                }
            )
        )
        raise ExposureCliError(
            err_code,
            err_msg,
            retryable=True,
            next_action=remediation,
            details={
                "profile": profile_name,
                "phase": "cleanup_pending",
                "cleanup_receipt": pending_receipt.model_dump(mode="json"),
            },
        )

    removed_secrets: list[str] = []

    def _forget_profile_secret() -> None:
        if record is not None and record.effective_connector_secret_ref:
            ref = record.effective_connector_secret_ref
            if _safe_delete_secret_ref(ref):
                removed_secrets.append(ref)

    if needs_cloudflare_destroy and record is not None:
        try:
            api_token, _cred_source = _resolve_cloudflare_token(
                token_file=token_file,
                token_env=token_env,
                credential_source=conn.credential_source if conn is not None else None,
            )
        except ExposureCliError as exc:
            pending = [f"{r['action']}:{r['role']}" for r in owned_remove] or [
                "remote_teardown"
            ]
            _persist_cleanup_pending(exc.error_code, exc.message, pending)

        _seed_journal_from_profile_if_missing(record)
        client_factory = (
            api_client_factory
            if api_client_factory is not None
            else CloudflareApiClient
        )

        async def _run_destroy() -> tuple[bool, bool]:
            client = client_factory(api_token)
            async with client:
                control = _build_control_plane(
                    client,
                    record,
                    conn,
                    on_forget_connector=_forget_profile_secret,
                )
                manager = TunnelManager(preferred_provider=TunnelProvider.CLOUDFLARE)
                session = ExposureSession(
                    manager,
                    control,
                    profile=record.profile,
                    endpoint=record.endpoint,
                    binding=record.binding,
                    port=record.listen_port,
                )
                current_journal = _read_journal_readonly(record.profile)
                if current_journal and current_journal.get("phase") in (
                    "active",
                    "stopping",
                ):
                    await session.reconcile_cleanup(destroy=True)
                else:
                    await session.destroy()
                tunnel_retired = bool(
                    any(control._tunnel_connector_forgotten.values())
                    or control.adopted_tunnel_id is not None
                )
                app_revoked = bool(any(control._app_tokens_revoked.values()))
                return tunnel_retired, app_revoked

        try:
            tunnel_retired, app_revoked = _run_async(_run_destroy())
            if tunnel_retired:
                connector_retired_at = _utc_now_iso()
            if app_revoked:
                app_tokens_revoked_at = _utc_now_iso()
        except (CloudflareApiError, RuntimeError, TimeoutError, ValueError) as exc:
            refreshed_journal = _read_journal_readonly(profile_name)
            rem_owned, _ = _collect_plan_resources(record, conn, refreshed_journal)
            pending = [f"{r['action']}:{r['role']}" for r in rem_owned] or [
                "remote_teardown"
            ]
            err_code = (
                str(exc.code or "cloudflare_teardown_failed")
                if isinstance(exc, CloudflareApiError)
                else "teardown_failed"
            )
            _persist_cleanup_pending(
                err_code,
                _scrub_text(str(exc), (api_token,)),
                pending,
            )

    # Step 3: Remove owned local secret files safely inside $ACTIONS_HOME/exposure/secrets/.
    for ref in local_secrets_to_remove:
        if ref not in removed_secrets:
            try:
                if delete_private_secret(Path(ref)):
                    removed_secrets.append(ref)
            except (ValueError, ExposureStoreError, OSError):
                _persist_cleanup_pending(
                    "local_secret_removal_failed",
                    "Could not safely remove a local exposure secret.",
                    ["local_secret_removal"],
                )
    try:
        enroll_file = _actions_home(create=False) / f"enrollment-{profile_name}.json"
        if enroll_file.parent.exists():
            _reject_reparse_ancestors(enroll_file.parent)
            meta = enroll_file.lstat()
            if not _is_reparse_point(meta) and stat.S_ISREG(meta.st_mode):
                enroll_file.unlink()
    except (FileNotFoundError, RuntimeError, OSError):
        pass
    secrets_removed_at = _utc_now_iso()

    # Step 4: Delete ProfileRecord and persist bounded nonsecret final ActivationRecord.
    if record is not None:
        delete_profile(profile_name)

    final_receipt = CleanupReceipt(
        local_denied_at=local_denied_at,
        streams_closed_at=streams_closed_at,
        assertion_expires_at=assertion_expires_at,
        connector_retired_at=connector_retired_at,
        app_tokens_revoked_at=app_tokens_revoked_at,
        secrets_removed_at=secrets_removed_at,
        pending_steps=[],
        remediation=None,
    )
    final_activation = ActivationRecord(
        activation_id=activation.activation_id if activation else uuid4().hex,
        profile=profile_name,
        generation=activation.generation if activation else 0,
        phase="destroyed",
        pid=None,
        process_created=None,
        listen_host=(
            activation.listen_host
            if activation is not None
            else (record.listen_host if record is not None else "127.0.0.1")
        ),
        listen_port=(
            activation.listen_port
            if activation is not None
            else (record.listen_port if record is not None else 8080)
        ),
        control_port=None,
        control_secret_ref=None,
        started_at=activation.started_at if activation else now_iso,
        expires_at=None,
        expires_epoch=None,
        persistent=False,
        connector_pid=None,
        connector_created=None,
        readiness=ReadinessRecord(stage="stopped"),
        cleanup_receipt=final_receipt,
    )
    save_activation(final_activation)

    return _sanitize_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "command": "expose teardown",
            "plan_only": False,
            "ok": True,
            "profile": profile_name,
            "state": "destroyed",
            "phase": "destroyed",
            "already_destroyed": False,
            "owned_resources_removed": owned_remove,
            "borrowed_resources_preserved": borrowed_preserve,
            "secrets_removed_count": len(removed_secrets),
            "cleanup_receipt": final_receipt.model_dump(mode="json"),
        }
    )


# ---------------------------------------------------------------------------
# Human & JSON Formatters
# ---------------------------------------------------------------------------


def _format_local_timestamp(iso_text: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone()
        return local_dt.strftime("%Y-%m-%d %H:%M:%S %Z")
    except ValueError:
        return iso_text


def format_receipt(receipt: dict[str, Any], *, as_json: bool) -> str:
    """Format any exposure receipt as redacted JSON or human-readable output."""
    safe = _sanitize_receipt(receipt)
    if as_json:
        return json.dumps(safe, indent=2, sort_keys=True)

    lines: list[str] = []
    command = safe.get("command")
    if command:
        lines.append(f"[{command}]")
    if safe.get("ok") is False:
        lines.append(
            f"Error ({safe.get('error_code', 'error')}): {safe.get('message', '')}"
        )
        if safe.get("retryable"):
            lines.append("Retryable: yes")
        if safe.get("next_action"):
            lines.append(f"Next action: {safe['next_action']}")
        return "\n".join(lines)

    for key, label in (
        ("connection", "Connection"),
        ("profile", "Profile"),
        ("provider", "Provider"),
        ("state", "State"),
        ("phase", "Phase"),
        ("endpoint", "Endpoint"),
        ("auth_mode", "Auth mode"),
        ("hostname_base", "Hostname base"),
        ("team_domain", "Team domain"),
        ("policy_revision", "Policy revision"),
        ("message", "Message"),
    ):
        val = safe.get(key)
        if val is not None:
            lines.append(f"{label}: {val}")

    if safe.get("expires_at"):
        lines.append(
            f"Expires (local): {_format_local_timestamp(str(safe['expires_at']))}"
        )
    elif safe.get("persistent"):
        lines.append("Lease: persistent")

    adopted = safe.get("adopted_tunnel")
    if isinstance(adopted, dict):
        lines.append(
            f"Adopted tunnel (borrowed): {adopted.get('name')} ({adopted.get('id')})"
        )
        hosts = adopted.get("existing_ingress_hostnames") or []
        if hosts:
            lines.append(f"Existing ingress hostnames: {', '.join(hosts)}")

    cloudflared = safe.get("cloudflared")
    if isinstance(cloudflared, dict):
        status_str = (
            f"supported ({cloudflared.get('version')})"
            if cloudflared.get("supported")
            else "unsupported/missing"
        )
        lines.append(f"cloudflared: {status_str}")
        if cloudflared.get("remediation"):
            lines.append(f"cloudflared remediation: {cloudflared['remediation']}")

    enrollment = safe.get("enrollment")
    if isinstance(enrollment, dict):
        lines.append(f"Enrollment phase: {enrollment.get('phase')}")
        if enrollment.get("subject"):
            lines.append(f"Enrolled subject: {enrollment['subject']}")
        if enrollment.get("pending_subject"):
            lines.append(f"Pending subject: {enrollment['pending_subject']}")

    recipe = safe.get("recipe")
    if isinstance(recipe, dict):
        lines.append(
            f"Client recipe: {recipe.get('client')} (v{recipe.get('recipe_version')})"
        )
        if recipe.get("supported") is False:
            lines.append(f"Unsupported: {recipe.get('auth_requirement')}")
        if recipe.get("mcp_url"):
            lines.append(f"MCP URL: {recipe['mcp_url']}")
        if recipe.get("discovery_url"):
            lines.append(f"Discovery URL: {recipe['discovery_url']}")
        for step in recipe.get("steps") or []:
            lines.append(f"  - {step}")
        for cmd in recipe.get("commands") or []:
            lines.append(f"  $ {cmd}")
        if recipe.get("config_toml"):
            lines.append(f"Config ({recipe.get('config_toml_path', 'config.toml')}):")
            lines.append(str(recipe["config_toml"]).rstrip())
        if recipe.get("callback_note"):
            lines.append(f"Callback note: {recipe['callback_note']}")
        if recipe.get("callback_and_rfc9207_note"):
            lines.append(f"OAuth note: {recipe['callback_and_rfc9207_note']}")
        if recipe.get("enrollment_reminder"):
            lines.append(f"Enrollment: {recipe['enrollment_reminder']}")

    diff = safe.get("diff")
    if isinstance(diff, dict):
        lines.append(
            "Capability diff: "
            f"+{len(diff.get('added') or [])} added, "
            f"-{len(diff.get('removed') or [])} removed, "
            f"~{len(diff.get('contract_changed') or [])} changed, "
            f"={len(diff.get('unchanged') or [])} unchanged"
        )
        if safe.get("client_refresh_required"):
            lines.append("Client refresh required: yes")

    plan = safe.get("plan")
    if isinstance(plan, dict):
        owned = plan.get("owned_resources_to_remove") or []
        borrowed = plan.get("borrowed_resources_preserved") or []
        lines.append(
            f"Teardown plan: {len(owned)} owned to remove, {len(borrowed)} borrowed preserved"
        )
        for item in owned:
            lines.append(
                f"  remove [{item.get('role')}]: {item.get('remote_id')} ({item.get('action')})"
            )
        for item in borrowed:
            lines.append(
                f"  preserve [{item.get('role')}]: {item.get('remote_id')} (borrowed)"
            )

    cleanup = safe.get("cleanup_receipt")
    if isinstance(cleanup, dict):
        pending = cleanup.get("pending_steps") or []
        lines.append(
            f"Cleanup: local_denied={bool(cleanup.get('local_denied_at'))}, "
            f"streams_closed={bool(cleanup.get('streams_closed_at'))}, "
            f"pending_steps={len(pending)}"
        )
        if cleanup.get("remediation"):
            lines.append(f"Remediation: {cleanup['remediation']}")

    if isinstance(safe.get("profiles"), list):
        lines.append(f"Profiles: {len(safe['profiles'])}")
        for item in safe["profiles"]:
            if isinstance(item, dict):
                lines.append(
                    f"  - {item.get('profile')}: phase={item.get('phase')} endpoint={item.get('endpoint')}"
                )

    for warning in safe.get("warnings") or []:
        lines.append(f"Warning: {warning}")

    if safe.get("remediation") and not (
        isinstance(cleanup, dict) and cleanup.get("remediation")
    ):
        lines.append(f"Remediation: {safe['remediation']}")

    if safe.get("next_action"):
        lines.append(f"Next action: {safe['next_action']}")

    return "\n".join(lines)

"""Production runtime dedicated listener, owner control channel, and profile controller."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
import os
import secrets
import socket
import time
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import httpx2
import psutil
import uvicorn
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from ._common.system_mutex import timed_acquire_mutex
from ._community_expose import TunnelInfo
from ._community_expose_lifecycle import _actions_home, _read_state, _write_state
from ._exposure_assertion import (
    AccessAssertionVerifier,
    OAuthBearerVerifier,
    make_https_jwks_fetcher,
)
from ._exposure_cloudflare import (
    DEFAULT_API_BASE_URL,
    CloudflareApiClient,
    CloudflareControlPlane,
    probe_public_endpoint,
)
from ._exposure_connector import ManagedCloudflareConnector
from ._exposure_reconcile import _CREATE, _Intent, _Journal
from ._exposure_store import (
    DEFAULT_OAUTH_CALLBACKS,
    AccessConfigRecord,
    ActivationRecord,
    CapabilityPin,
    CleanupReceipt,
    ConnectionRecord,
    CredentialSource,
    OAuthDiscoveryRecord,
    ProfileRecord,
    ProviderResourceRecord,
    ReadinessRecord,
    compute_profile_binding,
    delete_private_secret,
    exposure_root,
    generate_static_bearer_secret,
    list_connections,
    load_activation,
    load_connection,
    load_profile,
    parse_ttl_duration,
    read_private_secret,
    save_activation,
    save_profile,
    validate_name,
    write_private_secret,
)
from ._settings import Settings
from .mcp._exposure import (
    AccessEnrollment,
    Authenticator,
    ExposureView,
    OAuthResourceAuthenticator,
    StaticBearer,
    catalog_capability_pins,
)
from .mcp.setup_mcp_server_v2 import McpServerSetupHelper

log = logging.getLogger(__name__)

_DEFAULT_TTL_SECONDS = 7200.0
_MAX_TTL_SECONDS = 30.0 * 86400.0
_PERSISTENT_VIEW_TTL_SECONDS = 10.0 * 365.0 * 86400.0
_MAX_CONTROL_BODY_BYTES = 16_384
_SERVER_START_TIMEOUT_SECONDS = 10.0
_SERVER_STOP_TIMEOUT_SECONDS = 5.0
_VALID_AUTH_MODES = frozenset(
    {"cloudflare-access", "static-bearer", "oauth-resource-server"}
)
_VALID_CLEANUP_POLICIES = frozenset({"retain", "destroy"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _epoch_to_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _process_alive(pid: int | None, process_created: float | None) -> bool | None:
    """Return True if process is alive, False if proven dead, None if unrecorded."""
    if pid is None:
        return None
    try:
        process = psutil.Process(pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return False
        if process_created is not None:
            if abs(process.create_time() - process_created) >= 0.05:
                return False
        return process.is_running()
    except psutil.NoSuchProcess:
        return False
    except (psutil.AccessDenied, OSError):
        return True


def _resolve_lease(*, ttl: float | str | None, persistent: bool) -> float | None:
    """Validate and resolve lease TTL seconds, or None for explicit persistent mode."""
    if persistent:
        if ttl is not None:
            raise ValueError(
                "Cannot combine persistent exposure mode with a finite TTL lease."
            )
        return None
    if ttl is None:
        return _DEFAULT_TTL_SECONDS
    if isinstance(ttl, str):
        return parse_ttl_duration(ttl)
    if (
        isinstance(ttl, bool)
        or not isinstance(ttl, (int, float))
        or not math.isfinite(ttl)
        or float(ttl) <= 0.0
    ):
        raise ValueError("Exposure TTL must be a finite positive duration.")
    if float(ttl) > _MAX_TTL_SECONDS:
        raise ValueError("Exposure TTL must not exceed 30 days.")
    return float(ttl)


class _ExposureUvicornServer(uvicorn.Server):
    """Secondary Uvicorn server that never modifies process signal handlers."""

    def install_signal_handlers(self) -> None:
        return None

    @contextmanager
    def capture_signals(self):
        yield


def bind_loopback_socket(host: str, port: int) -> tuple[socket.socket, int]:
    """Bind a dedicated TCP loopback socket without SO_REUSEPORT.

    Strictly accepts only ``127.0.0.1`` (IPv4) or ``::1`` (IPv6 with
    ``IPV6_V6ONLY=1``). Active port collisions fail fast with ``OSError``.
    """
    if host not in ("127.0.0.1", "::1"):
        raise ValueError(
            f"Exposure listener host must be '127.0.0.1' or '::1', got {host!r}"
        )
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError(f"Exposure listener port must be 0..65535, got {port!r}")

    family = socket.AF_INET if host == "127.0.0.1" else socket.AF_INET6
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        if os.name == "nt":
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is not None:
                sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        else:
            # Allow rebind over TIME_WAIT without SO_REUSEPORT; active listeners
            # on the same loopback IP:port still fail immediately with EADDRINUSE.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError as exc:
            raise OSError(
                exc.errno,
                f"Cannot bind exposure listener on {host}:{port}: "
                f"{exc.strerror or exc}",
            ) from exc
        sock.listen(128)
        sock.setblocking(False)
        sockname = sock.getsockname()
        bound_host = str(sockname[0])
        bound_port = int(sockname[1])
        if bound_host != host or not 1 <= bound_port <= 65535:
            raise RuntimeError(
                f"Loopback socket bound to unexpected address {bound_host}:{bound_port}"
            )
        if port != 0 and bound_port != port:
            raise RuntimeError(
                f"Loopback socket bound to port {bound_port} instead of requested {port}"
            )
        return sock, bound_port
    except BaseException:
        try:
            sock.close()
        except OSError:
            pass
        raise


async def _start_uvicorn_server(
    server: _ExposureUvicornServer,
    sock: socket.socket,
    *,
    name: str,
    timeout: float = _SERVER_START_TIMEOUT_SECONDS,
) -> asyncio.Task[None]:
    """Run an ``_ExposureUvicornServer`` on an already-bound socket and await readiness."""
    task = asyncio.create_task(server.serve(sockets=[sock]), name=name)
    deadline = time.monotonic() + timeout
    while not server.started:
        if task.done():
            exc = task.exception() if not task.cancelled() else None
            if exc is not None:
                raise exc
            raise RuntimeError(f"{name} exited before finishing startup")
        if server.should_exit:
            try:
                await asyncio.wait_for(task, timeout=_SERVER_STOP_TIMEOUT_SECONDS)
            except BaseException:
                pass
            raise RuntimeError(f"{name} aborted during startup")
        if time.monotonic() >= deadline:
            server.should_exit = True
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except BaseException:
                pass
            raise TimeoutError(f"Timed out waiting for {name} to start")
        await asyncio.sleep(0.01)
    return task


async def _stop_uvicorn_server(
    server: _ExposureUvicornServer | None,
    task: asyncio.Task[None] | None,
    sock: socket.socket | None,
    *,
    timeout: float = _SERVER_STOP_TIMEOUT_SECONDS,
) -> None:
    """Gracefully stop an ``_ExposureUvicornServer`` and close its socket."""
    if server is not None:
        server.should_exit = True
    if task is not None and not task.done():
        try:
            await asyncio.wait_for(task, timeout=timeout)
        except asyncio.TimeoutError:
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=1.0)
            except BaseException:
                pass
        except asyncio.CancelledError:
            pass
        except Exception:
            log.debug("Secondary uvicorn task stopped with error", exc_info=True)
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass


def _json_response(payload: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        content=payload,
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


async def _read_control_json(
    receive: Receive,
) -> tuple[dict[str, Any] | None, int | None]:
    """Read an optional bounded JSON object body from ASGI receive."""
    buf = bytearray()
    while True:
        message = await receive()
        msg_type = message.get("type")
        if msg_type == "http.disconnect":
            return None, 400
        if msg_type != "http.request":
            continue
        chunk = message.get("body", b"")
        if chunk:
            buf.extend(chunk)
            if len(buf) > _MAX_CONTROL_BODY_BYTES:
                return None, 413
        if not message.get("more_body", False):
            break
    if not buf:
        return {}, None
    try:
        parsed = json.loads(bytes(buf).decode("utf-8"))
    except (UnicodeError, ValueError):
        return None, 400
    if not isinstance(parsed, dict):
        return None, 400
    return parsed, None


class _LocalControlServer:
    """Owner-private loopback HTTP control channel authenticated by per-activation secret."""

    def __init__(self, controller: ExposureRuntimeController) -> None:
        self._controller = controller
        self._profile = controller.profile.profile
        self._sock: socket.socket | None = None
        self._server: _ExposureUvicornServer | None = None
        self._task: asyncio.Task[None] | None = None
        self._expected_digest: bytes = b""
        self.port: int | None = None
        self.secret_path: Path | None = None

    async def start(self) -> tuple[int, Path]:
        secret = secrets.token_urlsafe(48)
        self._expected_digest = sha256(f"Bearer {secret}".encode("ascii")).digest()
        secret_path = write_private_secret(
            f"control-{self._profile}-{uuid4().hex}", secret
        )
        self.secret_path = secret_path

        try:
            sock, bound_port = bind_loopback_socket("127.0.0.1", 0)
            self._sock = sock
            self.port = bound_port
            config = uvicorn.Config(
                self._asgi_app,
                interface="asgi3",
                proxy_headers=False,
                log_config=None,
                lifespan="off",
                timeout_graceful_shutdown=2,
            )
            self._server = _ExposureUvicornServer(config)
            self._task = await _start_uvicorn_server(
                self._server,
                sock,
                name=f"exposure-control-{self._profile}",
            )
            return bound_port, secret_path
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        await _stop_uvicorn_server(self._server, self._task, self._sock, timeout=3.0)
        self._server = None
        self._task = None
        self._sock = None
        self.port = None
        if self.secret_path is not None:
            try:
                delete_private_secret(self.secret_path)
            except Exception:
                log.debug("Failed deleting control secret file", exc_info=True)
            self.secret_path = None

    def _authorized(self, headers: list[tuple[bytes, bytes]]) -> bool:
        auth_headers = [v for k, v in headers if k.lower() == b"authorization"]
        if len(auth_headers) != 1 or not self._expected_digest:
            return False
        provided_digest = sha256(auth_headers[0]).digest()
        return hmac.compare_digest(provided_digest, self._expected_digest)

    def _valid_host(self, headers: list[tuple[bytes, bytes]]) -> bool:
        if self.port is None:
            return False
        hosts = [v.lower() for k, v in headers if k.lower() == b"host"]
        allowed = {b"127.0.0.1", f"127.0.0.1:{self.port}".encode("ascii")}
        return len(hosts) == 1 and hosts[0] in allowed

    async def _asgi_app(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            return

        headers = list(scope.get("headers", ()))
        if not self._valid_host(headers):
            await _json_response({"error": "not_found"}, status_code=404)(
                scope, receive, send
            )
            return

        if not self._authorized(headers):
            await _json_response({"error": "unauthorized"}, status_code=401)(
                scope, receive, send
            )
            return

        method = str(scope.get("method", "")).upper()
        path = str(scope.get("path", ""))

        if method == "GET" and path == "/_control/status":
            snapshot = self._controller.status_snapshot()
            await _json_response(snapshot, status_code=200)(scope, receive, send)
            return

        if method == "POST" and path == "/_control/stop":
            body, err_status = await _read_control_json(receive)
            if err_status is not None or body is None:
                await _json_response(
                    {"error": "invalid_request"}, status_code=err_status or 400
                )(scope, receive, send)
                return
            # Only the lifespan owner may shut down the control server itself.
            receipt = await self._controller.stop_remote_exposure(reason="cli-stop")
            await _json_response(receipt, status_code=200)(scope, receive, send)
            return

        if method == "POST" and path == "/_control/enrollment/revoke":
            try:
                status = self._controller.revoke_enrollment()
            except ValueError as exc:
                await _json_response(
                    {"error": "enrollment_unavailable", "detail": str(exc)},
                    status_code=400,
                )(scope, receive, send)
                return
            except PermissionError as exc:
                await _json_response(
                    {"error": "enrollment_error", "detail": str(exc)},
                    status_code=409,
                )(scope, receive, send)
                return
            await _json_response(
                {"profile": self._profile, "enrollment_status": status},
                status_code=200,
            )(scope, receive, send)
            return

        if method == "POST" and path == "/_control/enrollment/open":
            body, err_status = await _read_control_json(receive)
            if err_status is not None or body is None:
                await _json_response(
                    {"error": "invalid_request"}, status_code=err_status or 400
                )(scope, receive, send)
                return
            raw_seconds = body.get("seconds", 300.0)
            if (
                isinstance(raw_seconds, bool)
                or not isinstance(raw_seconds, (int, float))
                or not math.isfinite(raw_seconds)
            ):
                await _json_response(
                    {
                        "error": "invalid_seconds",
                        "detail": "seconds must be a finite number",
                    },
                    status_code=400,
                )(scope, receive, send)
                return
            try:
                status = self._controller.open_enrollment_window(float(raw_seconds))
            except ValueError as exc:
                await _json_response(
                    {"error": "invalid_enrollment_window", "detail": str(exc)},
                    status_code=400,
                )(scope, receive, send)
                return
            except PermissionError as exc:
                await _json_response(
                    {"error": "enrollment_conflict", "detail": str(exc)},
                    status_code=409,
                )(scope, receive, send)
                return
            await _json_response(
                {"profile": self._profile, "enrollment_status": status},
                status_code=200,
            )(scope, receive, send)
            return

        await _json_response({"error": "not_found"}, status_code=404)(
            scope, receive, send
        )


def control_request(
    activation: ActivationRecord,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Send an authenticated local control-channel request via ``httpx2``."""
    if activation.control_port is None or not activation.control_secret_ref:
        raise RuntimeError(
            f"Exposure profile {activation.profile!r} has no active local control channel."
        )
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or any(ch.isspace() or ord(ch) < 32 for ch in path)
    ):
        raise ValueError(f"Invalid control request path: {path!r}")
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("timeout must be a positive finite number")

    try:
        secret = read_private_secret(Path(activation.control_secret_ref)).strip()
    except Exception as exc:
        raise RuntimeError(
            f"Unable to read control channel secret for profile {activation.profile!r}: "
            f"{type(exc).__name__}"
        ) from None
    if not secret:
        raise RuntimeError(
            f"Control channel secret for profile {activation.profile!r} is empty."
        )

    url = f"http://127.0.0.1:{activation.control_port}{path}"
    headers = {
        "Authorization": f"Bearer {secret}",
        "Accept": "application/json",
    }
    try:
        with httpx2.Client(
            follow_redirects=False,
            timeout=float(timeout),
            trust_env=False,
        ) as client:
            response = client.request(
                method.upper(),
                url,
                headers=headers,
                json=payload if payload is not None else None,
            )
    except httpx2.HTTPError as exc:
        raise RuntimeError(
            f"Exposure control channel unreachable for profile {activation.profile!r} "
            f"({type(exc).__name__})."
        ) from None

    if response.status_code in (401, 403):
        raise RuntimeError(
            f"Exposure control channel rejected credentials for profile {activation.profile!r}."
        )

    parsed: Any = None
    try:
        parsed = response.json()
    except ValueError:
        parsed = None

    if response.status_code >= 400:
        detail = ""
        if isinstance(parsed, dict):
            detail = str(parsed.get("detail") or parsed.get("error") or "")
        suffix = f": {detail}" if detail else ""
        raise RuntimeError(
            f"Exposure control channel request failed (HTTP {response.status_code}){suffix}"
        )

    if not isinstance(parsed, dict):
        raise RuntimeError("Exposure control channel returned non-object JSON payload.")
    return parsed


def _read_credential_source(source: CredentialSource) -> str:
    if source.kind == "file":
        assert source.path is not None
        value = read_private_secret(Path(source.path)).strip()
        if not value:
            raise RuntimeError("Configured credential file is empty.")
        return value
    assert source.env_var is not None
    value = os.environ.get(source.env_var, "").strip()
    if not value:
        raise RuntimeError(
            f"Environment variable {source.env_var!r} is not set or empty."
        )
    return value


def _parse_capability_selection(raw: Sequence[str] | None) -> list[str] | None:
    if raw is None:
        return None
    names: list[str] = []
    for entry in raw:
        for part in str(entry).split(","):
            cleaned = part.strip()
            if cleaned:
                names.append(cleaned)
    if not names:
        raise ValueError("Explicit capability selection must not be empty.")
    return names


async def _provision_cloudflare_resources(
    control: CloudflareControlPlane,
    record: ProfileRecord,
) -> None:
    """Keep an inactive recovery profile and journal through each remote write."""
    profile = record.profile
    binding = record.binding
    journal_path = _actions_home(create=True) / f"exposure-{profile}.json"
    journal = _Journal(
        binding=binding,
        endpoint=record.endpoint,
        port=record.listen_port,
        phase="preparing",
        disposable=record.disposable,
    )

    with timed_acquire_mutex(
        f"exposure-{profile}",
        timeout=5.0,
        raise_error_on_timeout=True,
        base_dir=_actions_home(create=True),
    ):
        prior = _read_state(path=journal_path)
        if load_profile(profile) is not None or (
            prior is not None and prior.get("phase") != "destroyed"
        ):
            raise RuntimeError(
                f"Existing exposure state for {profile!r}. Run expose reconcile --profile {profile}."
            )
        record.provisioning_pending = True
        save_profile(record)
        for role in _CREATE:
            intent_key = uuid4().hex
            owned = role not in control.borrowed_roles
            intent = _Intent(key=intent_key, owned=owned)
            journal.resources[role] = intent
            _write_state(journal.model_dump(), path=journal_path)

            resource = ProviderResourceRecord(
                role=role, intent_key=intent_key, owned=owned
            )
            if role == "application" and control.allow_any_on_loopback:
                resource.extra["allow_any_on_loopback"] = "true"
            record.resources[role] = resource
            save_profile(record)
            created = await control.create(role, intent_key, binding)
            hits = await control.find(role, intent_key)
            exact = await control.read(role, created.remote_id)
            if len(hits) != 1 or hits[0] != created or exact != created:
                raise RuntimeError(
                    f"Cloudflare provisioning confirmation failed for role {role!r}"
                )
            intent.remote_id = created.remote_id
            _write_state(journal.model_dump(), path=journal_path)
            resource.remote_id = created.remote_id
            save_profile(record)

        journal.phase = "inactive"
        _write_state(journal.model_dump(), path=journal_path)


def _warn_capability_drift(
    profile: ProfileRecord, helper: McpServerSetupHelper
) -> None:
    live_pins = catalog_capability_pins(helper, profile.package_name)
    live_by_key = {
        (pin["kind"], pin["name"]): pin["contract_sha256"] for pin in live_pins
    }
    for pinned in profile.capabilities:
        key = (pinned.kind, pinned.name)
        live_digest = live_by_key.get(key)
        if live_digest is None:
            log.warning(
                "Exposure profile %r pinned %s %r is no longer present in package %r "
                "and will not be exposed.",
                profile.profile,
                pinned.kind,
                pinned.name,
                profile.package_name,
            )
        elif live_digest != pinned.contract_sha256:
            log.warning(
                "Exposure profile %r pinned %s %r contract has drifted from approved "
                "digest and will remain excluded until explicitly re-approved.",
                profile.profile,
                pinned.kind,
                pinned.name,
                profile.package_name,
            )


async def prepare_profile_for_start(
    settings: Settings,
    action_routes: Any,
    *,
    api_base_url: str = DEFAULT_API_BASE_URL,
    allow_loopback_http: bool = False,
    cf_transport: Any = None,
    external_connector: bool = False,
) -> ProfileRecord:
    """Resolve an existing exposure profile or explicitly create a new one for startup."""
    if not settings.expose_profile:
        raise RuntimeError("settings.expose_profile must be set")
    profile_name = validate_name(settings.expose_profile)

    # Validate lease flags early so conflicting flags always fail before mutation.
    _resolve_lease(ttl=settings.expose_ttl, persistent=settings.expose_persistent)
    if settings.expose_cleanup not in _VALID_CLEANUP_POLICIES:
        raise ValueError(
            f"Invalid expose_cleanup policy {settings.expose_cleanup!r}; "
            "expected 'retain' or 'destroy'."
        )

    packages_by_name = {
        pkg.name: pkg
        for pkg in action_routes.action_package_id_to_action_package.values()
    }
    helper: McpServerSetupHelper = action_routes.mcp_server_setup_helper

    existing = load_profile(profile_name)
    if settings.expose_oauth_config is not None and (
        existing is not None or settings.expose_auth_mode != "oauth-resource-server"
    ):
        raise ValueError(
            "--expose-oauth-config requires a new oauth-resource-server profile."
        )
    if existing is not None:
        if existing.provisioning_pending:
            raise RuntimeError(
                f"Provisioning incomplete. Run action-server expose teardown --profile {profile_name} before retrying."
            )
        if existing.package_name not in packages_by_name:
            raise RuntimeError(
                f"Exposure profile {profile_name!r} targets package "
                f"{existing.package_name!r}, which is not loaded in this Action Server."
            )
        if existing.package_id is not None and existing.package_id != getattr(
            packages_by_name[existing.package_name], "id", None
        ):
            raise RuntimeError(
                f"Exposure profile {profile_name!r} package identity changed."
            )
        if settings.expose_hostname is not None:
            req_host = settings.expose_hostname.strip().rstrip(".").lower()
            if req_host != existing.hostname:
                raise RuntimeError(
                    f"Refusing to silently rebind profile {profile_name!r} hostname "
                    f"from {existing.hostname!r} to {req_host!r}."
                )
        if (
            settings.expose_connection is not None
            and settings.expose_connection != existing.connection
        ):
            raise RuntimeError(
                f"Refusing to silently rebind profile {profile_name!r} connection "
                f"from {existing.connection!r} to {settings.expose_connection!r}."
            )
        if (
            settings.expose_auth_mode is not None
            and settings.expose_auth_mode != existing.auth_mode
        ):
            raise RuntimeError(
                f"Refusing to silently rebind profile {profile_name!r} auth_mode "
                f"from {existing.auth_mode!r} to {settings.expose_auth_mode!r}."
            )
        if (
            settings.expose_package is not None
            and settings.expose_package != existing.package_name
        ):
            raise RuntimeError(
                f"Refusing to silently rebind profile {profile_name!r} package "
                f"from {existing.package_name!r} to {settings.expose_package!r}."
            )
        if (
            settings.expose_port is not None
            and settings.expose_port != existing.listen_port
        ):
            raise RuntimeError(
                f"Refusing to silently rebind profile {profile_name!r} listen_port "
                f"from {existing.listen_port} to {settings.expose_port}."
            )
        _warn_capability_drift(existing, helper)
        return existing

    # Profile does not exist yet: require explicit --create-profile.
    if not settings.expose_create_profile:
        connections = list_connections()
        conn_hint = connections[0].name if len(connections) == 1 else "<connection>"
        raise RuntimeError(
            f"Exposure profile {profile_name!r} does not exist. Create it explicitly:\n"
            f"  action-server start --expose --expose-profile {profile_name} "
            f"--create-profile --connection {conn_hint}"
        )

    # Resolve ConnectionRecord
    conn: ConnectionRecord | None
    if settings.expose_connection is not None:
        conn = load_connection(settings.expose_connection)
        if conn is None:
            raise RuntimeError(
                f"Exposure connection {settings.expose_connection!r} not found."
            )
    else:
        connections = list_connections()
        if len(connections) == 1:
            conn = connections[0]
        elif not connections:
            raise RuntimeError(
                "No exposure connections exist. Configure one first with "
                "'action-server expose setup personal --provider cloudflare'."
            )
        else:
            available = ", ".join(c.name for c in connections)
            raise RuntimeError(
                f"Multiple exposure connections exist ({available}); specify "
                "--connection explicitly."
            )

    # Select package
    if settings.expose_package is not None:
        selected_pkg = packages_by_name.get(settings.expose_package)
        if selected_pkg is None:
            raise RuntimeError(
                f"Action package {settings.expose_package!r} is not loaded in this Action Server."
            )
    elif len(packages_by_name) == 1:
        selected_pkg = next(iter(packages_by_name.values()))
    elif not packages_by_name:
        raise RuntimeError(
            "No action packages are loaded; cannot create an exposure profile."
        )
    else:
        available_pkgs = ", ".join(sorted(packages_by_name))
        raise RuntimeError(
            f"Multiple action packages are loaded ({available_pkgs}); specify "
            "--expose-package explicitly."
        )

    # Capture exact capability contract pins (never wildcard future tools)
    selected_names = _parse_capability_selection(settings.expose_capabilities)
    if not selected_names:
        raise ValueError("Profile creation requires explicit --expose-capabilities.")
    raw_pins = catalog_capability_pins(helper, selected_pkg.name, selected_names)
    if not raw_pins:
        raise RuntimeError(
            f"No MCP capabilities found for package {selected_pkg.name!r}; "
            "refusing to create an empty exposure profile."
        )
    capability_pins = [CapabilityPin.model_validate(pin) for pin in raw_pins]

    # Determine auth_mode
    auth_mode: Literal["cloudflare-access", "static-bearer", "oauth-resource-server"]
    if settings.expose_auth_mode is not None:
        if settings.expose_auth_mode not in _VALID_AUTH_MODES:
            raise ValueError(
                f"Unsupported auth mode {settings.expose_auth_mode!r}; "
                f"choose from {sorted(_VALID_AUTH_MODES)}."
            )
        auth_mode = settings.expose_auth_mode  # type: ignore[assignment]
    elif conn.provider == "cloudflare":
        auth_mode = "cloudflare-access"
    else:
        auth_mode = "static-bearer"

    if auth_mode == "cloudflare-access" and conn.provider != "cloudflare":
        raise RuntimeError(
            "auth_mode='cloudflare-access' requires a 'cloudflare' connection."
        )
    if conn.provider == "cloudflare" and auth_mode != "cloudflare-access":
        raise RuntimeError(
            "Cloudflare Managed OAuth requires cloudflare-access at the origin."
        )

    # Determine hostname
    if settings.expose_hostname:
        hostname = settings.expose_hostname.strip().rstrip(".").lower()
    elif conn.hostname_base:
        base = conn.hostname_base.strip().lstrip(".").rstrip(".").lower()
        hostname = f"{profile_name}.{base}"
    else:
        raise RuntimeError(
            "Exposure hostname is required: pass --expose-hostname or set "
            "hostname_base on the connection."
        )
    endpoint = f"https://{hostname}/mcp"

    # Determine explicit loopback listen_port (persisted in profile)
    listen_host: Literal["127.0.0.1", "::1"] = "127.0.0.1"
    if settings.expose_port is not None:
        if (
            isinstance(settings.expose_port, bool)
            or not isinstance(settings.expose_port, int)
            or not 1 <= settings.expose_port <= 65535
        ):
            raise ValueError(
                f"Invalid --expose-port {settings.expose_port!r}; expected 1..65535."
            )
        listen_port = settings.expose_port
    else:
        probe_sock, listen_port = bind_loopback_socket(listen_host, 0)
        probe_sock.close()

    binding = compute_profile_binding(
        profile_name, hostname, selected_pkg.name, conn.name
    )
    policy_revision = sha256(
        json.dumps(
            [pin.model_dump(mode="json") for pin in capability_pins],
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()[:16]
    disposable = settings.expose_cleanup == "destroy"

    record = ProfileRecord(
        profile=profile_name,
        connection=conn.name,
        provider=conn.provider,
        auth_mode=auth_mode,
        hostname=hostname,
        endpoint=endpoint,
        listen_host=listen_host,
        listen_port=listen_port,
        package_name=selected_pkg.name,
        package_id=getattr(selected_pkg, "id", None),
        capabilities=capability_pins,
        policy_revision=policy_revision,
        binding=binding,
        disposable=disposable,
        external_connector=external_connector or conn.external_connector,
    )
    if auth_mode == "oauth-resource-server":
        from ._exposure_oauth_config import load_oauth_config

        record.oauth_resource = load_oauth_config(
            settings.expose_oauth_config, endpoint
        )
    elif conn.provider == "static":
        record.bearer_secret_ref = str(
            write_private_secret(
                f"bearer-{profile_name}", generate_static_bearer_secret()
            )
        )
    else:
        # Cloudflare provisioning using transient management token from ConnectionRecord
        if (
            not conn.account_id
            or not conn.zone_id
            or not conn.approved_email
            or not conn.team_domain
            or conn.credential_source is None
        ):
            raise RuntimeError(
                f"Cloudflare connection {conn.name!r} is incomplete (requires "
                "account_id, zone_id, team_domain, approved_email, and credential_source)."
            )
        record.oauth_discovery = OAuthDiscoveryRecord(
            resource=endpoint,
            allowed_callbacks=list(
                conn.allowed_redirect_uris or DEFAULT_OAUTH_CALLBACKS
            ),
        )
        api_token = _read_credential_source(conn.credential_source)
        try:
            async with CloudflareApiClient(
                api_token,
                api_base_url=api_base_url,
                allow_loopback_http=allow_loopback_http,
                transport=cf_transport,
            ) as cf_client:
                control = CloudflareControlPlane(
                    cf_client,
                    account_id=conn.account_id,
                    zone_id=conn.zone_id,
                    profile=profile_name,
                    hostname=hostname,
                    listen_port=listen_port,
                    listen_host=listen_host,
                    approved_email=conn.approved_email,
                    adopted_tunnel_id=conn.adopted_tunnel_id,
                    fetch_token=not record.external_connector,
                    allowed_redirect_uris=record.oauth_discovery.allowed_callbacks,
                    allow_any_on_loopback=conn.allow_any_on_loopback,
                    binding=binding,
                )
                await _provision_cloudflare_resources(control, record)
                if not control.application_aud:
                    raise RuntimeError(
                        "Cloudflare Access application provisioning did not return an AUD tag."
                    )
                if not record.external_connector:
                    if not control.connector_token:
                        raise RuntimeError(
                            "Cloudflare tunnel provisioning did not return a connector token."
                        )
                    connector_secret_path = write_private_secret(
                        f"connector-{profile_name}", control.connector_token
                    )
                    record.connector_secret_ref = str(connector_secret_path)
                control.connector_token = None
                issuer = conn.team_domain.rstrip("/")
                record.access = AccessConfigRecord(
                    issuer=issuer,
                    audience=control.application_aud,
                    certs_url=f"{issuer}/cdn-cgi/access/certs",
                    approved_email=conn.approved_email,
                )
        finally:
            # Drop management token immediately after creation.
            api_token = ""

    record.provisioning_pending = False
    save_profile(record)
    return record


class ExposureRuntimeController:
    """Co-hosts the dedicated public MCP listener, local control channel, and connector."""

    def __init__(
        self,
        profile: ProfileRecord,
        helper: McpServerSetupHelper,
        *,
        ttl: float | str | None = None,
        persistent: bool = False,
        verify_public_edge: bool = False,
        external_connector: bool = False,
        cloudflared_binary: Path | None = None,
        connector_startup_timeout: float = 30.0,
        allow_loopback_jwks: bool = False,
        jwks_transport: Any = None,
        probe_transport: Any = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.profile = profile
        self.helper = helper
        self._ttl_seconds = _resolve_lease(ttl=ttl, persistent=persistent)
        self._persistent = bool(persistent)
        self._verify_public_edge = bool(verify_public_edge)
        self._external_connector = external_connector or profile.external_connector
        self._cloudflared_binary = cloudflared_binary
        self._connector_startup_timeout = float(connector_startup_timeout)
        self._allow_loopback_jwks = bool(allow_loopback_jwks)
        self._jwks_transport = jwks_transport
        self._probe_transport = probe_transport
        self._clock = clock
        self._monotonic = monotonic

        self.view: ExposureView | None = None
        self.enrollment: AccessEnrollment | None = None
        self.activation: ActivationRecord | None = None

        self._public_sock: socket.socket | None = None
        self._public_server: _ExposureUvicornServer | None = None
        self._public_task: asyncio.Task[None] | None = None
        self._control_server: _LocalControlServer | None = None
        self._connector: ManagedCloudflareConnector | None = None
        self._tunnel_info: TunnelInfo | None = None
        self._lease_watcher: asyncio.Task[None] | None = None

        self._expires_epoch: float | None = None
        self._expires_monotonic: float | None = None
        self._started = False
        self._remote_stopped = False
        self._last_stop_receipt: dict[str, Any] | None = None
        self._stop_lock = asyncio.Lock()

    @property
    def is_active(self) -> bool:
        return (
            self._started
            and not self._remote_stopped
            and self.view is not None
            and self.view.active()
        )

    @property
    def control_port(self) -> int | None:
        return self._control_server.port if self._control_server is not None else None

    def _connector_running(self) -> bool | None:
        if self._tunnel_info is None or self._tunnel_info.process is None:
            return None
        try:
            return self._tunnel_info.process.poll() is None
        except Exception:
            return None

    def _build_auth_and_metadata(
        self,
    ) -> tuple[Authenticator, dict[str, Any] | None, str | None]:
        mode = self.profile.auth_mode
        if mode == "static-bearer":
            bearer_ref = self.profile.effective_bearer_secret_ref
            if not bearer_ref:
                raise RuntimeError(
                    f"Static-bearer profile {self.profile.profile!r} is missing secret_ref."
                )
            secret = read_private_secret(Path(bearer_ref)).strip()
            return StaticBearer(secret), None, None

        if mode == "cloudflare-access":
            cfg = self.profile.access
            if cfg is None:
                raise RuntimeError(
                    f"Cloudflare Access profile {self.profile.profile!r} is missing access config."
                )
            verifier = AccessAssertionVerifier(
                issuer=cfg.issuer,
                audience=cfg.audience,
                fetch_jwks=make_https_jwks_fetcher(
                    cfg.certs_url,
                    allow_loopback_http=self._allow_loopback_jwks,
                    transport=self._jwks_transport,
                ),
                clock=self._clock,
                monotonic=self._monotonic,
                leeway=cfg.leeway_seconds,
            )
            enrollment = AccessEnrollment(
                verifier,
                profile=self.profile.profile,
                approved_email=cfg.approved_email,
                clock=self._clock,
                record_pending=True,
            )
            status = enrollment.status()
            if cfg.enrolled_subject:
                if (
                    status.get("phase") != "bound"
                    or status.get("subject") != cfg.enrolled_subject
                ):
                    enrollment.seed_subject(cfg.issuer, cfg.enrolled_subject)
            elif status.get("phase") in ("unconfigured", "pending"):
                now = self._clock()
                window = (
                    min(600.0, self._ttl_seconds)
                    if self._ttl_seconds is not None
                    else 600.0
                )
                lease_expires = (
                    now + self._ttl_seconds
                    if self._ttl_seconds is not None
                    else now + window
                )
                enrollment.open_window(seconds=window, lease_expires=lease_expires)
            self.enrollment = enrollment
            return enrollment, None, None

        if mode == "oauth-resource-server":
            oauth_cfg = self.profile.oauth_resource
            if oauth_cfg is None:
                raise RuntimeError(
                    f"OAuth resource-server profile {self.profile.profile!r} "
                    "is missing oauth_resource config."
                )
            oauth_verifier = OAuthBearerVerifier(
                issuer=oauth_cfg.issuer,
                audience=oauth_cfg.audience,
                resource=oauth_cfg.resource,
                required_scopes=oauth_cfg.required_scopes,
                fetch_jwks=make_https_jwks_fetcher(
                    oauth_cfg.jwks_url,
                    allow_loopback_http=self._allow_loopback_jwks,
                    transport=self._jwks_transport,
                ),
                clock=self._clock,
                monotonic=self._monotonic,
                leeway=oauth_cfg.leeway_seconds,
            )
            auth = OAuthResourceAuthenticator(
                oauth_verifier,
                profile=self.profile.profile,
                clock=self._clock,
            )
            prm: dict[str, Any] = {
                "resource": oauth_cfg.resource,
                "authorization_servers": list(oauth_cfg.authorization_servers),
                "bearer_methods_supported": ["header"],
            }
            if oauth_cfg.required_scopes:
                prm["scopes_supported"] = list(oauth_cfg.required_scopes)
            meta_url = f"https://{self.profile.hostname}/.well-known/oauth-protected-resource/mcp"
            return auth, prm, meta_url

        raise ValueError(f"Unsupported exposure auth mode: {mode!r}")

    def _on_first_observed(self, observed_epoch: float) -> None:
        if self.activation is None or self._remote_stopped:
            return
        if self.activation.readiness.stage in ("stopped", "failed"):
            return
        self.activation.readiness.stage = "ready"
        self.activation.readiness.ready_at = _epoch_to_iso(observed_epoch)
        save_activation(self.activation)

    def revoke_enrollment(self) -> dict[str, Any]:
        if self.enrollment is None:
            raise ValueError("Profile does not have active Access enrollment.")
        self.enrollment.revoke()
        if self.profile.access is not None and self.profile.access.enrolled_subject:
            self.profile.access.enrolled_subject = None
            if load_profile(self.profile.profile) is not None:
                save_profile(self.profile)
        return self.enrollment.status()

    def open_enrollment_window(self, seconds: float) -> dict[str, Any]:
        if self.enrollment is None:
            raise ValueError("Profile does not have active Access enrollment.")
        if not self.is_active:
            raise ValueError("Cannot open enrollment window when exposure is inactive.")
        now = self._clock()
        if self._persistent or self._expires_epoch is None:
            lease_expires = now + seconds
        else:
            lease_expires = self._expires_epoch
            if now >= lease_expires:
                raise ValueError("Exposure lease has already expired.")
        self.enrollment.open_window(seconds=seconds, lease_expires=lease_expires)
        return self.enrollment.status()

    def status_snapshot(self) -> dict[str, Any]:
        activation = self.activation
        return {
            "profile": self.profile.profile,
            "hostname": self.profile.hostname,
            "endpoint": self.profile.endpoint,
            "active": self.is_active,
            "phase": activation.phase if activation is not None else "inactive",
            "readiness": (
                activation.readiness.model_dump(mode="json")
                if activation is not None
                else ReadinessRecord(stage="stopped").model_dump(mode="json")
            ),
            "observed_at": self.view.observed_at if self.view is not None else None,
            "connector_running": self._connector_running(),
            "expires_at": activation.expires_at if activation is not None else None,
            "expires_epoch": (
                activation.expires_epoch if activation is not None else None
            ),
            "persistent": self._persistent,
            "enrollment_status": (
                self.enrollment.status() if self.enrollment is not None else None
            ),
            "listen_host": self.profile.listen_host,
            "listen_port": (
                activation.listen_port
                if activation is not None
                else self.profile.listen_port
            ),
            "pid": activation.pid if activation is not None else None,
            "activation_id": (
                activation.activation_id if activation is not None else None
            ),
            "generation": activation.generation if activation is not None else None,
            "cleanup_receipt": (
                activation.cleanup_receipt.model_dump(mode="json")
                if activation is not None and activation.cleanup_receipt is not None
                else None
            ),
        }

    def _claim_activation_generation(self) -> int:
        with timed_acquire_mutex(
            f"exposure-runtime-{self.profile.profile}",
            base_dir=exposure_root(create=True),
            timeout=5.0,
            raise_error_on_timeout=True,
        ):
            previous = load_activation(self.profile.profile)
            next_generation = (previous.generation + 1) if previous is not None else 1
            if previous is not None and previous.phase in (
                "starting",
                "active",
                "stopping",
            ):
                alive = _process_alive(previous.pid, previous.process_created)
                if alive is True:
                    raise RuntimeError(
                        f"Exposure profile {self.profile.profile!r} is already owned "
                        f"by running process {previous.pid}."
                    )
                log.warning(
                    "Recovering stale exposure activation for profile %r (dead pid=%s).",
                    self.profile.profile,
                    previous.pid,
                )
                if previous.control_secret_ref:
                    try:
                        delete_private_secret(Path(previous.control_secret_ref))
                    except Exception:
                        log.debug(
                            "Unable to remove stale control secret file", exc_info=True
                        )
                previous.phase = "inactive"
                previous.control_port = None
                previous.control_secret_ref = None
                previous.readiness.stage = "stopped"
                save_activation(previous)
            return next_generation

    async def _serve_public(self, scope: Scope, receive: Receive, send: Send) -> None:
        assert self.view is not None
        if scope["type"] == "http" and not self.is_active:
            await _json_response({"error": "unavailable"}, status_code=503)(
                scope, receive, send
            )
            return
        await self.view(scope, receive, send)

    async def start(
        self, *, reserved_socket: socket.socket | None = None
    ) -> ActivationRecord:
        if self._started:
            raise RuntimeError("ExposureRuntimeController is already started.")

        # 1. Re-validate lease configuration and claim generation atomically
        _resolve_lease(ttl=self._ttl_seconds, persistent=self._persistent)
        generation = self._claim_activation_generation()

        # 2. Bind dedicated loopback socket first (fails fast on port collision)
        if reserved_socket is None:
            public_sock, bound_port = bind_loopback_socket(
                self.profile.listen_host, self.profile.listen_port
            )
        else:
            public_sock = reserved_socket
            host, bound_port = public_sock.getsockname()[:2]
            if (host, bound_port) != (
                self.profile.listen_host,
                self.profile.listen_port,
            ):
                raise RuntimeError("Reserved listener does not match exposure profile")
        self._public_sock = public_sock

        try:
            # 3. Build authenticator & ExposureView
            auth, prm, meta_url = self._build_auth_and_metadata()
            approved_contracts: dict[tuple[str, str], str] = {
                (str(pin.kind), pin.name): pin.contract_sha256
                for pin in self.profile.capabilities
            }
            view_ttl = (
                _PERSISTENT_VIEW_TTL_SECONDS
                if self._persistent or self._ttl_seconds is None
                else self._ttl_seconds
            )
            now_epoch = self._clock()
            now_mono = self._monotonic()
            if self._persistent or self._ttl_seconds is None:
                self._expires_epoch = None
                self._expires_monotonic = None
                expires_at_iso = None
            else:
                self._expires_epoch = now_epoch + self._ttl_seconds
                self._expires_monotonic = now_mono + self._ttl_seconds
                expires_at_iso = _epoch_to_iso(self._expires_epoch)

            self.view = ExposureView(
                self.helper,
                package_name=self.profile.package_name,
                profile=self.profile.profile,
                hostname=self.profile.hostname,
                approved_contracts=approved_contracts,
                auth=auth,
                ttl=view_ttl,
                clock=self._clock,
                monotonic=self._monotonic,
                allow_default_https_port=True,
                protected_resource_metadata=prm,
                resource_metadata_url=meta_url,
                on_observed=self._on_first_observed,
            )

            # 4. Start secondary public uvicorn server on the bound loopback socket
            public_config = uvicorn.Config(
                self._serve_public,
                interface="asgi3",
                proxy_headers=False,
                log_config=None,
                lifespan="on",
                timeout_graceful_shutdown=5,
            )
            self._public_server = _ExposureUvicornServer(public_config)
            self._public_task = await _start_uvicorn_server(
                self._public_server,
                public_sock,
                name=f"exposure-public-{self.profile.profile}",
            )
            local_healthy_at = _utc_now_iso()

            # 5. Start owner-private local control server on 127.0.0.1:0
            self._control_server = _LocalControlServer(self)
            control_port, control_secret_path = await self._control_server.start()

            # 6. Persist active ActivationRecord
            pid = os.getpid()
            try:
                process_created: float | None = psutil.Process(pid).create_time()
            except (psutil.Error, OSError):
                process_created = None

            readiness = ReadinessRecord(
                stage="local_healthy",
                local_healthy_at=local_healthy_at,
            )
            self.activation = ActivationRecord(
                activation_id=uuid4().hex,
                profile=self.profile.profile,
                generation=generation,
                phase="active",
                pid=pid,
                process_created=process_created,
                listen_host=self.profile.listen_host,
                listen_port=bound_port,
                control_port=control_port,
                control_secret_ref=str(control_secret_path),
                started_at=_epoch_to_iso(now_epoch),
                expires_at=expires_at_iso,
                expires_epoch=self._expires_epoch,
                persistent=self._persistent,
                readiness=readiness,
            )
            save_activation(self.activation)

            # 7. Start managed cloudflared connector when provider is cloudflare
            if self.profile.provider == "cloudflare" and not self._external_connector:
                connector_ref = self.profile.effective_connector_secret_ref
                if not connector_ref:
                    raise RuntimeError("Missing Cloudflare connector token file.")
                connection = load_connection(self.profile.connection)
                if (
                    self._cloudflared_binary is None
                    and connection
                    and connection.cloudflared_path
                ):
                    self._cloudflared_binary = Path(connection.cloudflared_path)
                self._connector = ManagedCloudflareConnector(
                    binary_path=self._cloudflared_binary,
                    token_path=Path(connector_ref),
                    public_url=f"https://{self.profile.hostname}",
                    startup_timeout=self._connector_startup_timeout,
                )
                self._tunnel_info = await self._connector.start(bound_port)
                conn_pid: int | None = None
                conn_created: float | None = None
                if self._tunnel_info.process is not None:
                    conn_pid = self._tunnel_info.process.pid
                    try:
                        conn_created = psutil.Process(conn_pid).create_time()
                    except (psutil.Error, OSError):
                        conn_created = None
                self.activation.connector_pid = conn_pid
                self.activation.connector_created = conn_created
                self.activation.readiness.stage = "connector_connected"
                self.activation.readiness.connector_connected_at = _utc_now_iso()
                save_activation(self.activation)

            # 8. Optional public edge challenge/discovery probe
            if self._verify_public_edge:
                probe = await probe_public_endpoint(
                    self.profile.hostname,
                    verify_discovery=(self.profile.auth_mode != "static-bearer"),
                    transport=self._probe_transport,
                )
                if not probe.ok:
                    err_msg = (
                        "; ".join(probe.errors)
                        if probe.errors
                        else "Public endpoint did not reject unauthenticated /mcp request."
                    )
                    self.activation.readiness.stage = "failed"
                    self.activation.readiness.last_error_code = (
                        "public_edge_probe_failed"
                    )
                    self.activation.readiness.last_error_message = err_msg
                    save_activation(self.activation)
                    raise RuntimeError(err_msg)
                if self.profile.oauth_discovery is not None:
                    discovery = self.profile.oauth_discovery
                    discovery.resource = probe.prm_resource
                    discovery.authorization_server = probe.as_issuer
                    discovery.authorization_endpoint = probe.authorization_endpoint
                    discovery.token_endpoint = probe.token_endpoint
                    discovery.registration_mode = (
                        "dcr" if probe.registration_endpoint else None
                    )
                    save_profile(self.profile)
                self.activation.readiness.stage = "challenge_verified"
                self.activation.readiness.challenge_verified_at = _utc_now_iso()
                save_activation(self.activation)

            # 9. Mark connectable and start lease watcher
            self.activation.readiness.stage = "connectable"
            self.activation.readiness.connectable_at = _utc_now_iso()
            save_activation(self.activation)

            self._started = True
            self._remote_stopped = False

            if not self._persistent:
                self._lease_watcher = asyncio.create_task(
                    self._watch_lease_expiry(),
                    name=f"exposure-lease-{self.profile.profile}",
                )

            cap_names = ", ".join(pin.name for pin in self.profile.capabilities)
            lease_summary = (
                "persistent (no expiry)"
                if self._persistent
                else f"expires at {expires_at_iso}"
            )
            log.info(
                "Native MCP exposure active: profile=%s endpoint=%s auth=%s "
                "listener=%s:%d capabilities=[%s] lease=%s",
                self.profile.profile,
                self.profile.endpoint,
                self.profile.auth_mode,
                self.profile.listen_host,
                bound_port,
                cap_names,
                lease_summary,
            )
            return self.activation
        except BaseException:
            await self._rollback_failed_start()
            raise

    async def _rollback_failed_start(self) -> None:
        if self.view is not None:
            self.view.revoke()
        if self._connector is not None and self._tunnel_info is not None:
            try:
                await self._connector.stop(self._tunnel_info)
            except Exception:
                log.debug("Rollback connector stop failed", exc_info=True)
            self._tunnel_info = None
        await _stop_uvicorn_server(
            self._public_server, self._public_task, self._public_sock
        )
        self._public_server = None
        self._public_task = None
        self._public_sock = None
        if self._control_server is not None:
            await self._control_server.stop()
            self._control_server = None
        if self.activation is not None:
            self.activation.phase = "inactive"
            self.activation.control_port = None
            self.activation.control_secret_ref = None
            self.activation.connector_pid = None
            self.activation.connector_created = None
            if self.activation.readiness.stage != "failed":
                self.activation.readiness.stage = "failed"
            try:
                save_activation(self.activation)
            except Exception:
                log.debug("Rollback activation save failed", exc_info=True)

    async def _watch_lease_expiry(self) -> None:
        poll_cap = (
            0.05
            if (self._clock is not time.time or self._monotonic is not time.monotonic)
            else 1.0
        )
        try:
            while not self._remote_stopped:
                if self._expires_epoch is None or self._expires_monotonic is None:
                    return
                remaining = min(
                    self._expires_epoch - self._clock(),
                    self._expires_monotonic - self._monotonic(),
                )
                if remaining <= 0.0:
                    break
                await asyncio.sleep(max(0.01, min(poll_cap, remaining)))
            if not self._remote_stopped:
                await self.stop_remote_exposure(reason="lease-expired")
        except asyncio.CancelledError:
            return
        except Exception:
            log.exception(
                "Error while expiring exposure lease for profile %r",
                self.profile.profile,
            )

    async def stop_remote_exposure(self, reason: str = "shutdown") -> dict[str, Any]:
        """Idempotently revoke public exposure while keeping the main server running."""
        async with self._stop_lock:
            if self._remote_stopped and self._last_stop_receipt is not None:
                if reason == "shutdown":
                    await self._stop_control_channel()
                return dict(self._last_stop_receipt)

            local_denied_at: str | None = None
            streams_closed_at: str | None = None
            connector_retired_at: str | None = None
            closed_streams = 0

            # 1. Immediately revoke ExposureView admission
            if self.view is not None:
                self.view.revoke()
                local_denied_at = _utc_now_iso()

            # 2. Cancel lease watcher if running in another task
            current_task = asyncio.current_task()
            if (
                self._lease_watcher is not None
                and self._lease_watcher is not current_task
            ):
                self._lease_watcher.cancel()
                try:
                    await self._lease_watcher
                except asyncio.CancelledError:
                    pass
                self._lease_watcher = None

            # 3. Close any active public requests/streams
            if self.view is not None:
                closed_streams = await self.view.close_active_requests(timeout=2.0)
                streams_closed_at = _utc_now_iso()

            # 4. Stop managed cloudflared connector if running
            if self._connector is not None and self._tunnel_info is not None:
                try:
                    await self._connector.stop(self._tunnel_info)
                finally:
                    self._tunnel_info = None
                    connector_retired_at = _utc_now_iso()

            # 5. Stop secondary public uvicorn listener and close socket
            await _stop_uvicorn_server(
                self._public_server,
                self._public_task,
                self._public_sock,
                timeout=_SERVER_STOP_TIMEOUT_SECONDS,
            )
            self._public_server = None
            self._public_task = None
            self._public_sock = None

            # 6. Persist final ActivationRecord + CleanupReceipt
            pending_steps: list[str] = []
            remediation: str | None = None
            final_phase: Literal["inactive", "cleanup_pending"]
            if self.profile.disposable and self.profile.provider == "cloudflare":
                final_phase = "cleanup_pending"
                pending_steps.append("destroy-remote-resources")
                remediation = (
                    f"Run 'action-server expose teardown --profile {self.profile.profile}' "
                    "to remove remote Cloudflare resources."
                )
            else:
                final_phase = "inactive"

            receipt = CleanupReceipt(
                local_denied_at=local_denied_at,
                streams_closed_at=streams_closed_at,
                connector_retired_at=connector_retired_at,
                pending_steps=pending_steps,
                remediation=remediation,
            )

            if self.activation is not None:
                self.activation.phase = final_phase
                self.activation.connector_pid = None
                self.activation.connector_created = None
                self.activation.readiness.stage = "stopped"
                self.activation.cleanup_receipt = receipt
                if reason == "shutdown":
                    self.activation.control_port = None
                    self.activation.control_secret_ref = None
                save_activation(self.activation)

            self._remote_stopped = True
            self._last_stop_receipt = {
                "profile": self.profile.profile,
                "activation_id": (
                    self.activation.activation_id
                    if self.activation is not None
                    else None
                ),
                "reason": reason,
                "active": False,
                "phase": final_phase,
                "streams_closed": closed_streams,
                "cleanup_receipt": receipt.model_dump(mode="json"),
            }

            # 7. On full server shutdown, tear down control channel immediately.
            # On cli-stop / lease-expired, keep control channel alive so the HTTP
            # response completes and subsequent status checks succeed until shutdown.
            if reason == "shutdown":
                await self._stop_control_channel()

            return dict(self._last_stop_receipt)

    async def _stop_control_channel(self) -> None:
        if self._control_server is not None:
            await self._control_server.stop()
            self._control_server = None
        if self.activation is not None and (
            self.activation.control_port is not None
            or self.activation.control_secret_ref is not None
        ):
            self.activation.control_port = None
            self.activation.control_secret_ref = None
            try:
                current = load_activation(self.profile.profile)
                if (
                    current is not None
                    and current.activation_id == self.activation.activation_id
                    and current.phase != "destroyed"
                ):
                    current.control_port = None
                    current.control_secret_ref = None
                    save_activation(current)
            except Exception:
                log.debug(
                    "Unable to update activation after stopping control channel",
                    exc_info=True,
                )

    async def shutdown(self) -> None:
        """Full shutdown hook invoked when the main Action Server exits."""
        await self.stop_remote_exposure(reason="shutdown")
        await self._stop_control_channel()

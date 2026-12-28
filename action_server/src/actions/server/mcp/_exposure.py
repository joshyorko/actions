"""Private MCP surface for local feasibility checks and native exposure profiles."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
import re
import threading
import time
from collections.abc import Collection, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Any, Callable, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from actions.server._common.system_mutex import timed_acquire_mutex
from actions.server._community_expose_lifecycle import (
    _actions_home,
    _read_state,
    _write_state,
)
from actions.server._exposure_assertion import (
    AccessAssertionVerifier,
    AssertionDenied,
    InsufficientScopeError,
    OAuthBearerVerifier,
)

from .gateway_metadata import McpRequestMetadataMiddleware
from .resource_routing import ResourceRoutingProjection
from .server_extensions import admitted_extensions
from .setup_mcp_server_v2 import ActionInfo, McpServerSetupHelper, _McpCatalog

log = logging.getLogger(__name__)

_ALLOWED_HEADERS = frozenset(
    {
        b"host",
        b"origin",
        b"accept",
        b"content-type",
        b"content-length",
        b"mcp-protocol-version",
        b"mcp-method",
        b"mcp-name",
    }
)
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}\Z")
_VALID_KINDS = frozenset({"tool", "resource", "template", "prompt"})
_PRM_PATHS = (
    ("/.well-known/oauth-protected-resource", b"/.well-known/oauth-protected-resource"),
    (
        "/.well-known/oauth-protected-resource/mcp",
        b"/.well-known/oauth-protected-resource/mcp",
    ),
)


@dataclass(frozen=True, slots=True)
class Principal:
    profile: str
    revision: str
    kind: str
    issuer: str
    subject: str
    assertion_expires: int | None = None


_principal: ContextVar[Principal | None] = ContextVar(
    "exposure_principal", default=None
)


class Authenticator(Protocol):
    def authenticate(
        self, headers: list[tuple[bytes, bytes]]
    ) -> tuple[str, str, str] | tuple[str, str, str, int]:
        ...

    def current(self, principal: Principal) -> bool:
        ...


class StaticBearer:
    """An explicit per-profile secret, independent of Runtime owner credentials."""

    def __init__(self, secret: str):
        if not re.fullmatch(r"[A-Za-z0-9._~+/=-]{32,256}", secret):
            raise ValueError("Use a dedicated, high-entropy profile secret")
        self._digest = sha256(b"Bearer " + secret.encode("ascii")).digest()

    def authenticate(self, headers: list[tuple[bytes, bytes]]) -> tuple[str, str, str]:
        credentials = [v for k, v in headers if k.lower() == b"authorization"]
        if len(credentials) != 1 or not hmac.compare_digest(
            sha256(credentials[0]).digest(), self._digest
        ):
            raise AssertionDenied()
        return "static", "", "profile"

    def current(self, principal: Principal) -> bool:
        return principal.kind == "static"


class OAuthResourceAuthenticator:
    """External OAuth2 resource-server authenticator backed by OAuthBearerVerifier."""

    def __init__(
        self,
        verifier: OAuthBearerVerifier,
        *,
        profile: str,
        clock: Callable[[], float] = time.time,
    ):
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", profile):
            raise ValueError("Invalid OAuth authenticator profile")
        self.verifier = verifier
        self.profile = profile
        self.clock = clock

    def authenticate(
        self, headers: list[tuple[bytes, bytes]]
    ) -> tuple[str, str, str, int]:
        try:
            token = self.verifier.verify(headers)
        except InsufficientScopeError as exc:
            raise PermissionError(str(exc)) from None
        return "oauth", token.issuer, token.subject, token.expires

    def current(self, principal: Principal) -> bool:
        return (
            principal.assertion_expires is not None
            and self.clock() < principal.assertion_expires
            and principal.profile == self.profile
            and principal.kind == "oauth"
            and principal.issuer == self.verifier.binding[0]
        )


def _valid_subject(subject: Any) -> bool:
    return (
        isinstance(subject, str)
        and 0 < len(subject) <= 512
        and not any(ord(c) < 32 or ord(c) == 127 for c in subject)
    )


class AccessEnrollment:
    """Operator-opened, single-use enrollment. No OAuth or assertion bytes are persisted."""

    def __init__(
        self,
        verifier: AccessAssertionVerifier,
        *,
        profile: str,
        approved_email: str,
        clock: Callable[[], float] = time.time,
        record_pending: bool = False,
    ):
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", profile) or not re.fullmatch(
            r"[^@\s]+@[^@\s]+", approved_email
        ):
            raise ValueError("Invalid enrollment selector")
        self.verifier = verifier
        self.profile = profile
        self.email = approved_email
        self.clock = clock
        self.record_pending = bool(record_pending)
        self._binding = sha256(
            repr((verifier.binding, profile, approved_email)).encode()
        ).hexdigest()
        self._path = _actions_home(create=True) / f"enrollment-{profile}.json"

    @contextmanager
    def _locked(self):
        try:
            with timed_acquire_mutex(
                f"enroll-{self.profile}",
                base_dir=self._path.parent,
                timeout=0,
                raise_error_on_timeout=True,
            ):
                yield
        except (OSError, RuntimeError):
            raise PermissionError("Enrollment unavailable") from None

    def _read(self):
        state = _read_state(path=self._path)
        if state is not None and state.get("binding") != self._binding:
            raise PermissionError("Enrollment binding mismatch")
        return state

    def _write(self, **values):
        _write_state(
            {"schema_version": 1, "binding": self._binding, **values}, path=self._path
        )

    def open_window(self, *, seconds: float, lease_expires: float):
        now = self.clock()
        if not (0 < seconds <= 600 and now < lease_expires and math.isfinite(now)):
            raise ValueError("Enrollment must have a live bounded window")
        with self._locked():
            state = self._read()
            if state is not None and state.get("phase") not in (
                "revoked",
                "pending",
            ):
                raise PermissionError("Explicit local revocation is required")
            self._write(phase="enrolling", expires=min(now + seconds, lease_expires))

    def seed_subject(self, issuer: str, subject: str) -> None:
        """Explicitly seed a locally known Access subject during profile creation."""
        if issuer != self.verifier.binding[0]:
            raise ValueError("Issuer does not match configured Access verifier")
        if not _valid_subject(subject):
            raise ValueError("Invalid Access subject")
        with self._locked():
            self._read()
            self._write(phase="bound", subject=subject)

    def approve_pending(self, subject: str) -> None:
        """Approve a locally recorded pending Access subject (N1.6 fallback)."""
        if not _valid_subject(subject):
            raise ValueError("Invalid Access subject")
        with self._locked():
            state = self._read()
            if state is None:
                raise PermissionError("No pending identity recorded")
            if state.get("phase") == "bound" and state.get("subject") != subject:
                raise PermissionError("Explicit local revocation is required")
            if state.get("pending_subject") != subject:
                raise PermissionError("No matching pending identity to approve")
            values: dict[str, Any] = {"phase": "bound", "subject": subject}
            if state.get("pending_alternate_shape") is True:
                values["approved_alternate_shape"] = True
            self._write(**values)

    def revoke(self):
        with self._locked():
            self._read()
            self._write(phase="revoked")

    def reset(self) -> None:
        """Clear enrollment binding back to revoked state."""
        with self._locked():
            self._read()
            self._write(phase="revoked")

    def status(self) -> dict[str, Any]:
        """Return nonsecret enrollment state."""
        state = self._read()
        if state is None:
            return {
                "phase": "unconfigured",
                "approved_email": self.email,
                "subject": None,
                "pending_subject": None,
                "expires": None,
            }
        phase = state.get("phase", "unconfigured")
        expires = state.get("expires")
        if phase == "enrolling":
            if (
                isinstance(expires, bool)
                or not isinstance(expires, (float, int))
                or not self.clock() < expires
            ):
                phase = "expired"
        return {
            "phase": phase,
            "approved_email": self.email,
            "subject": state.get("subject") if phase == "bound" else None,
            "pending_subject": state.get("pending_subject"),
            "expires": expires,
        }

    def _record_pending_locked(
        self,
        state: dict[str, Any] | None,
        subject: str,
        *,
        alternate_shape: bool = False,
        fallback_phase: str = "pending",
    ) -> None:
        phase = state.get("phase", fallback_phase) if state else fallback_phase
        if phase == "bound":
            return
        values: dict[str, Any] = {
            "phase": phase,
            "pending_subject": subject,
        }
        if state and "expires" in state and phase == "enrolling":
            values["expires"] = state["expires"]
        if alternate_shape:
            values["pending_alternate_shape"] = True
        self._write(**values)

    def authenticate(
        self, headers: list[tuple[bytes, bytes]]
    ) -> tuple[str, str, str, int]:
        identity = self.verifier.verify(headers)
        if identity.email != self.email:
            raise PermissionError("Unapproved identity")
        # Bound requests are read-only. Mutations below re-read under the mutex.
        state = self._read()
        if state and state.get("phase") == "bound":
            if state.get("subject") != identity.subject or not (
                identity.human_shape
                or (
                    self.record_pending
                    and state.get("approved_alternate_shape") is True
                )
            ):
                raise PermissionError("Identity is not enrolled")
            return "access", identity.issuer, identity.subject, identity.expires
        if not identity.human_shape:
            if not self.record_pending:
                raise PermissionError("Unapproved identity")
            with self._locked():
                state = self._read()
                if (
                    state
                    and state.get("phase") == "bound"
                    and state.get("subject") == identity.subject
                    and state.get("approved_alternate_shape") is True
                ):
                    return "access", identity.issuer, identity.subject, identity.expires
                self._record_pending_locked(
                    state, identity.subject, alternate_shape=True
                )
            raise PermissionError("Unapproved identity")
        with self._locked():
            state = self._read()
            if not state:
                if self.record_pending:
                    self._record_pending_locked(None, identity.subject)
                raise PermissionError("Local approval required")
            if state.get("phase") == "enrolling":
                expiry = state.get("expires")
                if (
                    isinstance(expiry, bool)
                    or not isinstance(expiry, (float, int))
                    or not self.clock() < expiry
                ):
                    if self.record_pending:
                        self._write(phase="expired", pending_subject=identity.subject)
                    else:
                        self._write(phase="expired")
                    raise PermissionError("Enrollment expired")
                self._write(phase="bound", subject=identity.subject)
            elif (
                state.get("phase") != "bound"
                or state.get("subject") != identity.subject
            ):
                if self.record_pending and state.get("phase") != "bound":
                    self._record_pending_locked(state, identity.subject)
                raise PermissionError("Identity is not enrolled")
        return "access", identity.issuer, identity.subject, identity.expires

    def current(self, principal: Principal) -> bool:
        if (
            principal.assertion_expires is None
            or not self.clock() < principal.assertion_expires
        ):
            return False
        if (
            principal.profile != self.profile
            or principal.kind != "access"
            or principal.issuer != self.verifier.binding[0]
        ):
            return False
        try:
            state = self._read()
        except (PermissionError, OSError):
            return False
        return bool(
            state
            and state.get("phase") == "bound"
            and state.get("subject") == principal.subject
        )


def _contract_sha256(entry: Any) -> str:
    return sha256(
        entry.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8")
    ).hexdigest()


def _fingerprint(kind: str, entry: Any, info: ActionInfo) -> tuple[Any, ...]:
    return (
        kind,
        info.identity,
        info.action.id,
        info.action.action_package_id,
        sha256(
            entry.model_dump_json(by_alias=True, exclude_none=True).encode()
        ).digest(),
    )


def _entries(catalog: _McpCatalog):
    for t in catalog.tools:
        yield "tool", t, catalog.tool_name_to_action_info[t.name]
    for uri, r in catalog.resources.items():
        yield "resource", r, catalog.resource_to_action_info[uri]
    for tpl in catalog.resource_templates:
        yield (
            "template",
            tpl,
            catalog.resource_template_to_action_info[tpl.uri_template],
        )
    for p in catalog.prompts:
        yield "prompt", p, catalog.prompt_name_to_action_info[p.name]


def catalog_capability_pins(
    helper: McpServerSetupHelper,
    package_name: str,
    names: Collection[str] | None = None,
) -> list[dict[str, str]]:
    """Capture deterministic capability contract pins for a package in the catalog."""
    if not isinstance(package_name, str) or not package_name:
        raise ValueError("package_name is required")
    wanted = set(names) if names is not None else None
    pins: list[dict[str, str]] = []
    found_names: set[str] = set()
    for kind, entry, info in _entries(helper._catalog):
        if info.identity is None or info.identity[0] != package_name:
            continue
        action_name = info.identity[1]
        if wanted is not None and action_name not in wanted:
            continue
        found_names.add(action_name)
        pin: dict[str, str] = {
            "name": action_name,
            "kind": kind,
            "contract_sha256": _contract_sha256(entry),
        }
        action_id = getattr(info.action, "id", None)
        if isinstance(action_id, str) and action_id:
            pin["action_id"] = action_id
        pins.append(pin)
    if wanted is not None and found_names != wanted:
        missing = sorted(wanted - found_names)
        raise ValueError(
            f"Unknown capability selection for package {package_name!r}: {', '.join(missing)}"
        )
    pins.sort(key=lambda item: (item["kind"], item["name"]))
    return pins


def _validate_origin(origin: str) -> bytes:
    parsed = urlsplit(origin)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in origin)
    ):
        raise ValueError(f"Invalid allowed origin: {origin!r}")
    parsed.port
    return origin.encode("ascii")


def _validate_metadata_url(url: str) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(
            c in ('"', "\\", "\r", "\n") or c.isspace() or ord(c) < 32 or ord(c) == 127
            for c in url
        )
    ):
        raise ValueError("Invalid resource_metadata_url")
    parsed.port
    return url


class ExposureView:
    """Serve approved ordinary callbacks only, with a new lease for each activation."""

    def __init__(
        self,
        source: McpServerSetupHelper,
        *,
        source_id: str | None = None,
        package_name: str | None = None,
        profile: str,
        hostname: str,
        names: frozenset[str] | None = None,
        approved_contracts: Mapping[tuple[str, str], str] | None = None,
        auth: Authenticator,
        ttl: float = 7200,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        allow_default_https_port: bool = False,
        extra_allowed_origins: frozenset[str] = frozenset(),
        protected_resource_metadata: dict[str, Any] | None = None,
        resource_metadata_url: str | None = None,
        on_observed: Callable[[float], None] | None = None,
    ):
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", profile):
            raise ValueError("Explicit profile, package and capabilities required")
        if (
            not re.fullmatch(r"[a-z0-9.-]{1,253}", hostname)
            or not math.isfinite(ttl)
            or ttl <= 0
        ):
            raise ValueError("Invalid host or expiry")
        if resource_metadata_url is not None and protected_resource_metadata is None:
            raise ValueError(
                "resource_metadata_url requires protected_resource_metadata"
            )
        self._prm_body: bytes | None = None
        self._resource_metadata_url: str | None = None
        if protected_resource_metadata is not None:
            if not isinstance(protected_resource_metadata, dict):
                raise ValueError("protected_resource_metadata must be a JSON object")
            self._prm_body = json.dumps(
                protected_resource_metadata, sort_keys=True
            ).encode("utf-8")
            default_meta_url = (
                f"https://{hostname}/.well-known/oauth-protected-resource/mcp"
            )
            self._resource_metadata_url = _validate_metadata_url(
                resource_metadata_url or default_meta_url
            )

        self.source = source
        self.auth = auth
        self.profile = profile
        self.revision = uuid4().hex
        self.host = hostname.encode("ascii")
        self._allow_default_https_port = bool(allow_default_https_port)
        self._allowed_hosts = (
            frozenset({self.host, self.host + b":443"})
            if self._allow_default_https_port
            else frozenset({self.host})
        )
        self._allowed_origins = frozenset(
            {
                b"https://" + self.host,
                *(_validate_origin(origin) for origin in extra_allowed_origins),
            }
        )
        self.clock = clock
        self.monotonic = monotonic
        self.expires = clock() + ttl
        self._until = monotonic() + ttl
        self._closed = threading.Event()
        self._on_observed = on_observed
        self._inflight_tasks: set[asyncio.Task[Any]] = set()

        if package_name is not None:
            if not package_name:
                raise ValueError("Explicit profile, package and capabilities required")
            self._pin_mode = "contract"
            if approved_contracts is not None:
                if not approved_contracts:
                    raise ValueError(
                        "Explicit profile, package and capabilities required"
                    )
                pinned: set[tuple[Any, ...]] = set()
                for key_pair, digest in approved_contracts.items():
                    if (
                        not isinstance(key_pair, tuple)
                        or len(key_pair) != 2
                        or key_pair[0] not in _VALID_KINDS
                        or not isinstance(key_pair[1], str)
                        or not key_pair[1]
                        or not isinstance(digest, str)
                        or not _SHA256_HEX_RE.fullmatch(digest)
                    ):
                        raise ValueError("Invalid approved_contracts pin entry")
                    pinned.add((key_pair[0], package_name, key_pair[1], digest))
                self._approved = frozenset(pinned)
            elif names:
                pins = catalog_capability_pins(source, package_name, names)
                self._approved = frozenset(
                    (p["kind"], package_name, p["name"], p["contract_sha256"])
                    for p in pins
                )
            else:
                raise ValueError("Explicit profile, package and capabilities required")
        else:
            if not (source_id and names):
                raise ValueError("Explicit profile, package and capabilities required")
            self._pin_mode = "source_id"
            self._approved = frozenset(
                _fingerprint(kind, entry, info)
                for kind, entry, info in _entries(source._catalog)
                if info.identity is not None
                and info.action.action_package_id == source_id
                and info.action.name in names
            )
            if len(self._approved) != len(names):
                raise ValueError("Unknown or ambiguous capability selection")

        # Only the SDK adapter is scoped. Callbacks, catalog and process pool
        # are borrowed from the same Runtime; no native adapter is registered.
        self._view = McpServerSetupHelper(compact_discovery=source.compact_discovery)
        self._view.transport_security.allowed_hosts = (
            [hostname, f"{hostname}:443"]
            if self._allow_default_https_port
            else [hostname]
        )
        self._view.transport_security.allowed_origins = [
            "https://" + hostname,
            *sorted(extra_allowed_origins),
        ]
        sdk = self._view.server.streamable_http_app(
            streamable_http_path="/mcp",
            json_response=True,
            stateless_http=True,
            transport_security=self._view.transport_security,
        )
        self._app = McpRequestMetadataMiddleware(sdk)
        self._revision: tuple[Any, ...] | None = None
        self._generation: _McpCatalog | None = None
        self.observed_at: float | None = None

    def _entry_key(
        self, kind: str, entry: Any, info: ActionInfo
    ) -> tuple[Any, ...] | None:
        if self._pin_mode == "contract":
            if info.identity is None:
                return None
            return (kind, info.identity[0], info.identity[1], _contract_sha256(entry))
        return _fingerprint(kind, entry, info)

    def revoke(self):
        with self.source._admission_lock:
            self._closed.set()

    async def close_active_requests(self, timeout: float = 2.0) -> int:
        """Revoke admission and actively cancel/close any in-flight public requests."""
        self.revoke()
        current = asyncio.current_task()
        tasks = [
            task
            for task in list(self._inflight_tasks)
            if not task.done() and task is not current
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
        return len(tasks)

    def active(self) -> bool:
        if not (self.clock() < self.expires and self.monotonic() < self._until):
            self.revoke()
        return not self._closed.is_set()

    def _permitted(self, principal: Principal | None) -> bool:
        return (
            principal is not None
            and principal.profile == self.profile
            and principal.revision == self.revision
            and self.active()
            and self.auth.current(principal)
        )

    def _guard(
        self, info: ActionInfo, catalog: _McpCatalog, key: tuple[Any, ...]
    ) -> ActionInfo:
        from actions.server._actions_run import _run_admission

        @contextmanager
        def admission():
            with self.source._admission_lock:
                if (
                    not self._permitted(_principal.get())
                    or self.source._catalog is not catalog
                    or not any(
                        candidate is info
                        and self._entry_key(kind, entry, candidate) == key
                        for kind, entry, candidate in _entries(catalog)
                    )
                ):
                    raise PermissionError("Capability no longer admitted")
                yield

        def _check_exposed_oauth2_requirements() -> None:
            raw_schema = getattr(info.action, "managed_params_schema", None)
            if not raw_schema or not isinstance(raw_schema, str):
                return
            try:
                loaded = json.loads(raw_schema)
            except ValueError:
                return
            if not isinstance(loaded, dict):
                return
            oauth_params = [
                name
                for name, spec in loaded.items()
                if isinstance(spec, dict) and spec.get("type") == "OAuth2Secret"
            ]
            if not oauth_params:
                return
            from actions.server._api_secrets import IN_MEMORY_SECRETS

            configured: set[str] = set(IN_MEMORY_SECRETS._global_scope_secrets.keys())
            if info.identity is not None:
                configured.update(
                    IN_MEMORY_SECRETS._action_package_scope_secrets.get(
                        info.identity[0], {}
                    ).keys()
                )
            missing = [name for name in oauth_params if name not in configured]
            if missing:
                from mcp import MCPError

                raise MCPError(
                    -32602,
                    "Interactive browser OAuth2 credentials are not inherited on "
                    "exposed MCP endpoints; configure outbound credentials via "
                    f"server secrets for parameter '{missing[0]}'.",
                )

        async def invoke(**kwargs):
            with admission():
                _check_exposed_oauth2_requirements()
                kwargs["headers"] = {}
                kwargs["cookies"] = {}
            token = _run_admission.set(admission)
            try:
                return await info.func(**kwargs)
            finally:
                _run_admission.reset(token)

        return replace(info, func=invoke)

    def _refresh(self) -> None:
        catalog = self.source._catalog
        selected = [
            (kind, entry, info, key)
            for kind, entry, info in _entries(catalog)
            if (key := self._entry_key(kind, entry, info)) is not None
            and key in self._approved
        ]
        revision = (
            catalog.invocation_generation,
            catalog.discovery_tool_names,
            *(key for _, _, _, key in selected),
        )
        if self._revision == revision and self._generation is catalog:
            return
        subset = _McpCatalog(
            [],
            {},
            {},
            {},
            [],
            {},
            [],
            {},
            discovery_tool_names=catalog.discovery_tool_names,
        )
        for kind, entry, info, key in selected:
            guarded = self._guard(info, catalog, key)
            if kind == "tool":
                subset.tools.append(entry)
                subset.tool_name_to_action_info[entry.name] = guarded
            elif kind == "prompt":
                subset.prompts.append(entry)
                subset.prompt_name_to_action_info[entry.name] = guarded
            elif kind == "resource":
                subset.resources[str(entry.uri)] = entry
                subset.resource_to_action_info[str(entry.uri)] = guarded
            else:
                subset.resource_templates.append(entry)
                subset.resource_template_to_action_info[entry.uri_template] = guarded
        # Filtering cannot turn a reserved resource into a match on a wider template.
        routing = ResourceRoutingProjection(
            *(
                tuple(
                    (uri, *info.identity)
                    for uri, info in group.items()
                    if info.identity
                )
                for group in (
                    catalog.resource_to_action_info,
                    catalog.resource_template_to_action_info,
                )
            )
        )
        subset.resource_routing_history = (*catalog.resource_routing_history, routing)
        subset.extensions = admitted_extensions(subset.tool_name_to_action_info)
        self._view._catalog = subset
        self._revision = revision
        self._generation = catalog

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        headers = list(scope.get("headers", ()))

        async def deny(status: int, extra_headers: dict[str, str] | None = None):
            resp_headers = dict(extra_headers) if extra_headers else {}
            if status == 401 and self._resource_metadata_url is not None:
                resp_headers[
                    "WWW-Authenticate"
                ] = f'Bearer resource_metadata="{self._resource_metadata_url}"'
            await Response(status_code=status, headers=resp_headers)(
                scope, receive, send
            )

        hosts = [v for k, v in headers if k.lower() == b"host"]
        origins = [v for k, v in headers if k.lower() == b"origin"]
        valid_host = len(hosts) == 1 and hosts[0] in self._allowed_hosts
        valid_origin = origins == [] or (
            len(origins) == 1 and origins[0] in self._allowed_origins
        )
        if (
            scope["type"] != "http"
            or scope.get("root_path")
            or scope.get("query_string")
            or not valid_host
            or not valid_origin
        ):
            return await deny(404)

        if (
            self._prm_body is not None
            and (
                scope["path"],
                scope.get("raw_path"),
            )
            in _PRM_PATHS
        ):
            if scope["method"] != "GET":
                return await deny(405, {"Allow": "GET"})
            if not self.active():
                return await deny(403)
            await Response(
                content=self._prm_body,
                status_code=200,
                media_type="application/json",
                headers={"Cache-Control": "no-store"},
            )(scope, receive, send)
            return

        if scope["path"] != "/mcp" or scope.get("raw_path") != b"/mcp":
            return await deny(404)
        if scope["method"] != "POST":
            return await deny(405, {"Allow": "POST"})
        if not self.active():
            return await deny(403)
        if len(headers) > 100 or sum(len(k) + len(v) for k, v in headers) > 32768:
            return await deny(401)
        try:
            identity = await asyncio.to_thread(self.auth.authenticate, headers)
        except AssertionDenied:
            return await deny(401)
        except PermissionError:
            return await deny(403)
        principal = Principal(self.profile, self.revision, *identity)
        if not self._permitted(principal):
            return await deny(403)
        self._refresh()
        clean = dict(scope)
        clean["headers"] = [(k, v) for k, v in headers if k.lower() in _ALLOWED_HEADERS]
        for field in ("auth", "user", "session", "state"):
            clean.pop(field, None)
        denied = False

        async def authorized_send(message):
            nonlocal denied
            if denied:
                return
            if message["type"] == "http.response.start":
                if not self._permitted(principal):
                    denied = True
                    await deny(403)
                    return
                if message["status"] == 200:
                    now = self.clock()
                    first_observed = self.observed_at is None
                    self.observed_at = now
                    if first_observed and self._on_observed is not None:
                        try:
                            self._on_observed(now)
                        except Exception:
                            log.warning(
                                "Exposure observation callback failed", exc_info=True
                            )
            await send(message)

        current_task = asyncio.current_task()
        if current_task is not None:
            self._inflight_tasks.add(current_task)
        token = _principal.set(principal)
        try:
            await self._app(clean, receive, authorized_send)
        finally:
            _principal.reset(token)
            if current_task is not None:
                self._inflight_tasks.discard(current_task)

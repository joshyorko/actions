"""Private MCP surface for local feasibility checks. No listener is installed by default."""

from __future__ import annotations

import asyncio
import hmac
import json
import math
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Any, Callable, Protocol
from uuid import uuid4

from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from actions.server._common.system_mutex import timed_acquire_mutex
from actions.server._community_expose_lifecycle import (
    _actions_home,
    _read_state,
    _write_state,
)
from actions.server._exposure_assertion import AccessAssertionVerifier, AssertionDenied

from .gateway_metadata import McpRequestMetadataMiddleware
from .resource_routing import ResourceRoutingProjection
from .setup_mcp_server_v2 import ActionInfo, McpServerSetupHelper, _McpCatalog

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


class AccessEnrollment:
    """Operator-opened, single-use enrollment. No OAuth or assertion bytes are persisted."""

    def __init__(
        self,
        verifier: AccessAssertionVerifier,
        *,
        profile: str,
        approved_email: str,
        clock: Callable[[], float] = time.time,
    ):
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", profile) or not re.fullmatch(
            r"[^@\s]+@[^@\s]+", approved_email
        ):
            raise ValueError("Invalid enrollment selector")
        self.verifier = verifier
        self.profile = profile
        self.email = approved_email
        self.clock = clock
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
            if state is not None and state.get("phase") != "revoked":
                raise PermissionError("Explicit local revocation is required")
            self._write(phase="enrolling", expires=min(now + seconds, lease_expires))

    def revoke(self):
        with self._locked():
            self._read()
            self._write(phase="revoked")

    def authenticate(
        self, headers: list[tuple[bytes, bytes]]
    ) -> tuple[str, str, str, int]:
        identity = self.verifier.verify(headers)
        if not identity.human_shape or identity.email != self.email:
            raise PermissionError("Unapproved identity")
        with self._locked():
            state = self._read()
            if not state:
                raise PermissionError("Local approval required")
            if state.get("phase") == "enrolling":
                expiry = state.get("expires")
                if (
                    isinstance(expiry, bool)
                    or not isinstance(expiry, (float, int))
                    or not self.clock() < expiry
                ):
                    self._write(phase="expired")
                    raise PermissionError("Enrollment expired")
                self._write(phase="bound", subject=identity.subject)
            elif (
                state.get("phase") != "bound"
                or state.get("subject") != identity.subject
            ):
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


class ExposureView:
    """Serve approved ordinary callbacks only, with a new lease for each activation."""

    def __init__(
        self,
        source: McpServerSetupHelper,
        *,
        source_id: str,
        profile: str,
        hostname: str,
        names: frozenset[str],
        auth: Authenticator,
        ttl: float = 7200,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        if not (source_id and names and re.fullmatch(r"[a-z][a-z0-9-]{0,47}", profile)):
            raise ValueError("Explicit profile, package and capabilities required")
        if (
            not re.fullmatch(r"[a-z0-9.-]{1,253}", hostname)
            or not math.isfinite(ttl)
            or ttl <= 0
        ):
            raise ValueError("Invalid host or expiry")
        self.source = source
        self.auth = auth
        self.profile = profile
        self.revision = uuid4().hex
        self.host = hostname.encode("ascii")
        self.clock = clock
        self.monotonic = monotonic
        self.expires = clock() + ttl
        self._until = monotonic() + ttl
        self._closed = threading.Event()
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
        self._view.transport_security.allowed_hosts = [hostname]
        self._view.transport_security.allowed_origins = ["https://" + hostname]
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

    def revoke(self):
        with self.source._admission_lock:
            self._closed.set()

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
                        and _fingerprint(kind, entry, candidate) == key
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
            if (key := _fingerprint(kind, entry, info)) in self._approved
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

        async def deny(status: int):
            await Response(status_code=status)(scope, receive, send)

        hosts = [v for k, v in headers if k.lower() == b"host"]
        origins = [v for k, v in headers if k.lower() == b"origin"]
        if (
            scope["type"] != "http"
            or scope["path"] != "/mcp"
            or scope.get("raw_path") != b"/mcp"
            or scope.get("root_path")
            or scope.get("query_string")
            or hosts != [self.host]
            or origins not in ([], [b"https://" + self.host])
        ):
            return await deny(404)
        if scope["method"] != "POST":
            return await deny(405)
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
                    self.observed_at = self.clock()
            await send(message)

        token = _principal.set(principal)
        try:
            await self._app(clean, receive, authorized_send)
        finally:
            _principal.reset(token)

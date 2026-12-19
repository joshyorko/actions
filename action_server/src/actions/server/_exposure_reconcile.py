"""Private, injected exposure lifecycle for local feasibility checks.

There is deliberately no network implementation, default account or CLI.
Remote inspection must prove ownership independently of a name match. A
control plane that cannot provide this proof must refuse reconciliation.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

import psutil
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ._common.system_mutex import timed_acquire_mutex
from ._community_expose import TunnelManager, TunnelProvider
from ._community_expose_lifecycle import _actions_home, _read_state, _write_state

_CREATE = ("tunnel", "policy", "application", "ingress", "dns")
_REMOVE = ("dns", "ingress", "tunnel", "application", "policy")
_RETIRE = {
    "tunnel": ("invalidate-connector", "disconnect", "forget-connector"),
    "application": ("revoke-app",),
}


@dataclass(frozen=True)
class Resource:
    role: str
    intent: str
    remote_id: str
    binding: str
    owned: bool


class ControlPlane(Protocol):
    """A missing object is distinct from a denied or inconclusive lookup."""

    async def find(self, role: str, intent: str) -> tuple[Resource, ...]:
        ...

    async def read(self, role: str, remote_id: str) -> Resource | None:
        """Return None only for a verified absence at the exact provider ID."""
        ...

    async def create(self, role: str, intent: str, binding: str) -> Resource:
        ...

    async def retirement_pending(self, item: Resource, step: str) -> bool:
        """Prove pending or complete for this exact object. Refuse uncertain state."""
        ...

    async def retire(self, item: Resource, step: str) -> None:
        """Conditionally retire a dedicated capability without removing protection."""
        ...

    async def remove(self, item: Resource) -> None:
        """Conditionally remove an unchanged, dedicated, unshared object."""
        ...


_UNSET: Any = object()


class _Intent(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    key: str = Field(pattern=r"^[0-9a-f]{32}$")
    retired: bool = False
    owned: bool = True
    remote_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")


class _Journal(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    schema_version: Literal[1] = 1
    binding: str
    endpoint: str
    port: int
    phase: Literal[
        "preparing", "inactive", "active", "stopping", "destroying", "destroyed"
    ]
    owner: str | None = None
    owner_pid: int | None = Field(default=None, gt=0)
    owner_created: float | None = Field(default=None, allow_inf_nan=False)
    generation: int = Field(default=0, ge=0)
    expires: float | None = Field(default=None, allow_inf_nan=False)
    disposable: bool = False
    persistent: bool = False
    resources: dict[str, _Intent] = Field(default_factory=dict)


def _owner_process_alive(record: _Journal) -> bool | None:
    """Return True if recorded owner process is alive, False if proven dead, None if unrecorded."""
    if record.owner_pid is None:
        return None
    try:
        process = psutil.Process(record.owner_pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return False
        if record.owner_created is not None:
            if abs(process.create_time() - record.owner_created) >= 0.05:
                return False
        return process.is_running()
    except psutil.NoSuchProcess:
        return False
    except (psutil.AccessDenied, OSError):
        return True


class ExposureSession:
    """Persist intent before mutation. Never infer provider ownership from a prefix."""

    def __init__(
        self,
        manager: TunnelManager,
        control: ControlPlane,
        *,
        profile: str,
        endpoint: str,
        binding: str,
        port: int,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        operation_timeout: float = 15.0,
        borrowed_roles: Iterable[str] = (),
    ) -> None:
        parsed = urlsplit(endpoint)
        if (
            manager.preferred_provider == TunnelProvider.AUTO
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", profile)
            or not re.fullmatch(r"[a-f0-9]{64}", binding)
            or not isinstance(port, int)
            or isinstance(port, bool)
            or not 1 <= port <= 65535
            or not parsed.hostname
            or endpoint != f"https://{parsed.hostname}/mcp"
            or len(endpoint) > 265
        ):
            raise ValueError("Invalid exposure binding")
        if (
            isinstance(operation_timeout, bool)
            or not isinstance(operation_timeout, (int, float))
            or not math.isfinite(operation_timeout)
            or operation_timeout <= 0
        ):
            raise ValueError("operation_timeout must be a positive finite number")
        control_borrowed = getattr(control, "borrowed_roles", ())
        resolved_borrowed = frozenset(borrowed_roles) | frozenset(control_borrowed)
        if not resolved_borrowed <= set(_CREATE):
            raise ValueError("Unknown borrowed role")
        self.manager = manager
        self.control = control
        self.profile = profile
        self.endpoint = endpoint
        self.port = port
        self.binding = binding
        if (
            hasattr(control, "set_binding")
            and getattr(control, "_binding", None) is None
        ):
            control.set_binding(binding)
        self._owner: str | None = None
        self._clock = clock
        self._monotonic = monotonic
        self._operation_timeout = float(operation_timeout)
        self._borrowed_roles = resolved_borrowed
        self._expires = self._deadline = 0.0
        self._persistent = False
        self._open = False
        self._watcher: asyncio.Task[None] | None = None
        self._revocations: list[Callable[[], None]] = []

    def _lock(self):
        return timed_acquire_mutex(
            f"exposure-{self.profile}",
            timeout=0,
            raise_error_on_timeout=True,
            base_dir=_actions_home(create=True),
        )

    def _read(self, *, create: bool = False) -> _Journal:
        data = _read_state(
            path=_actions_home(create=False) / f"exposure-{self.profile}.json"
        )
        if data is None:
            if not create:
                raise RuntimeError(
                    "Exposure profile missing. Explicit creation required."
                )
            return _Journal(
                binding=self.binding,
                endpoint=self.endpoint,
                port=self.port,
                phase="preparing",
            )
        try:
            record = _Journal.model_validate(data)
        except ValidationError:
            raise RuntimeError("Unverifiable exposure record") from None
        if (record.binding, record.endpoint, record.port) != (
            self.binding,
            self.endpoint,
            self.port,
        ) or not record.resources.keys() <= set(_CREATE):
            raise RuntimeError("Exposure binding changed")
        return record

    def _save(self, record: _Journal) -> None:
        _write_state(
            record.model_dump(),
            path=_actions_home(create=True) / f"exposure-{self.profile}.json",
        )

    def _connector_running(self) -> bool | None:
        # Keep the manager's handle until owned cleanup, even after the child exits.
        tunnel = self.manager.active_tunnel
        if tunnel is None or tunnel.process is None:
            return None
        try:
            return tunnel.process.poll() is None
        except Exception:
            return None

    def status(self) -> dict[str, object]:
        """Local inspection only. Connector ownership is not public readiness."""
        record = self._read()
        local_owner = self._owner is not None and self._owner == record.owner
        owned_connector = local_owner and self.manager.is_active
        active = record.phase == "active"
        connector_running = self._connector_running() if local_owner else None
        expired = (
            active
            and not record.persistent
            and (
                record.expires is None
                or self._clock() >= record.expires
                or (local_owner and self._monotonic() >= self._deadline)
            )
        )
        return {
            "schema_version": 1,
            "profile": self.profile,
            "phase": record.phase,
            "activation": record.owner,
            "generation": record.generation,
            "expires": record.expires,
            "url": record.endpoint,
            "disposable": record.disposable,
            "persistent": record.persistent,
            "cleanup_pending": record.phase in ("stopping", "destroying")
            or expired
            or (active and local_owner and connector_running is not True),
            "owner_unverified": active and not owned_connector,
            "remaining": [name for name in _REMOVE if name in record.resources],
            "owned_connector": owned_connector,
            "connector_running": connector_running,
        }

    def plan(self) -> dict[str, object]:
        """Read a possible teardown without probing or writing provider state."""
        return self.status()

    def cleanup_receipt(self) -> dict[str, object]:
        """Return structured N2.18/N2.19 cleanup receipt from the local journal."""
        record = self._read()
        st = self.status()
        local_owner = self._owner is not None and self._owner == record.owner
        if local_owner:
            local_denied = not self.admitted() and not self.manager.is_active
        else:
            local_denied = (
                not self.admitted()
                and not self.manager.is_active
                and record.phase != "active"
            )
        tunnel_intent = record.resources.get("tunnel")
        if tunnel_intent is None or not tunnel_intent.owned:
            connector_retired = True
        else:
            connector_retired = bool(tunnel_intent.retired)
        app_intent = record.resources.get("application")
        if app_intent is None or not app_intent.owned:
            app_tokens_revoked = True
        else:
            app_tokens_revoked = bool(app_intent.retired)
        return {
            "profile": self.profile,
            "phase": record.phase,
            "local_denied": local_denied,
            "connector_retired": connector_retired,
            "app_tokens_revoked": app_tokens_revoked,
            "remaining": st["remaining"],
            "borrowed_remaining": [
                name
                for name in _REMOVE
                if name in record.resources and not record.resources[name].owned
            ],
            "cleanup_pending": bool(st["cleanup_pending"]),
        }

    def admitted(self) -> bool:
        if (
            self._open
            and not self._persistent
            and not (
                self._clock() < self._expires and self._monotonic() < self._deadline
            )
        ):
            self._open = False
        if self._open and self._connector_running() is not True:
            self._open = False
        return self._open and self.manager.is_active

    def on_revoke(self, close: Callable[[], None]) -> None:
        if self.admitted():
            self._revocations.append(close)
        else:
            close()

    async def expire(self) -> None:
        if not self.admitted():
            await self.stop()

    async def _watch(self, owner: str) -> None:
        while self._owner == owner and self.admitted():
            if self._persistent:
                delay = 1.0
            else:
                delay = max(
                    0.0,
                    min(
                        1.0,
                        self._expires - self._clock(),
                        self._deadline - self._monotonic(),
                    ),
                )
            await asyncio.sleep(delay)
        if self._owner == owner:
            try:
                await self.expire()
            except (OSError, RuntimeError):
                # Local closure stays effective. Incomplete cleanup remains
                # explicit in the private journal, never retried as a launch.
                return

    async def _resolve(self, role: str, intent: _Intent) -> Resource | None:
        hits = await self.control.find(role, intent.key)
        if intent.remote_id is not None:
            exact = await self.control.read(role, intent.remote_id)
            if not hits and exact is None:
                return None
            if not hits or exact != hits[0]:
                raise RuntimeError("Provider inventory and recorded identity disagree")
        if not hits:
            return None
        if len(hits) != 1:
            raise RuntimeError("Ambiguous resource ownership")
        (item,) = hits
        if (
            item.role != role
            or item.intent != intent.key
            or item.binding != self.binding
            or item.owned != intent.owned
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item.remote_id)
            or intent.remote_id not in (None, item.remote_id)
        ):
            raise RuntimeError("Unverified ownership or changed provider configuration")
        return item

    async def activate(
        self,
        *,
        create: bool = False,
        ttl: float | None = _UNSET,
        disposable: bool = False,
        persistent: bool = False,
    ) -> None:
        if persistent:
            if ttl is not _UNSET and ttl is not None:
                raise ValueError(
                    "Cannot combine persistent mode with a finite TTL lease"
                )
            lease_ttl: float | None = None
        else:
            lease_ttl = 7200 if ttl is _UNSET else ttl
            if (
                lease_ttl is None
                or isinstance(lease_ttl, bool)
                or not math.isfinite(lease_ttl)
                or lease_ttl <= 0
            ):
                raise ValueError("A positive, finite lease is required")
        with self._lock():
            record = self._read(create=create)
            if record.phase not in ("preparing", "inactive") or self.manager.is_active:
                raise RuntimeError("Profile unavailable for activation")
            async with asyncio.timeout(self._operation_timeout):
                if record.phase == "inactive":
                    if set(record.resources) != set(_CREATE) or any(
                        not item.remote_id for item in record.resources.values()
                    ):
                        raise RuntimeError("Profile inventory missing")
                    if disposable != record.disposable:
                        raise RuntimeError("Profile cleanup policy changed")
                elif record.resources and record.disposable != disposable:
                    raise RuntimeError("Profile cleanup policy changed")
                else:
                    record.disposable = disposable
                # Warm activation uses only the local connector credential.
                for role in _CREATE if record.phase == "preparing" else ():
                    intent = record.resources.get(role)
                    if intent is None:
                        if record.phase != "preparing":
                            raise RuntimeError("Profile inventory missing")
                        intent = record.resources[role] = _Intent(
                            key=uuid4().hex,
                            owned=role not in self._borrowed_roles,
                        )
                        self._save(record)
                        created = await self.control.create(
                            role, intent.key, self.binding
                        )
                        observed = await self._resolve(role, intent)
                        if observed != created:
                            raise RuntimeError("Provider creation unconfirmed")
                    else:
                        observed = await self._resolve(role, intent)
                    if observed is None:
                        raise RuntimeError(
                            "Missing or uncertain resource. Reconcile before reuse."
                        )
                    if intent.remote_id is None:
                        if (
                            await self.control.read(role, observed.remote_id)
                            != observed
                        ):
                            raise RuntimeError("Unverified resource identity")
                        intent.remote_id = observed.remote_id
                        self._save(record)
                self._owner = uuid4().hex
                self._persistent = persistent
                if lease_ttl is None:
                    self._expires = math.inf
                    self._deadline = math.inf
                    record.expires = None
                else:
                    self._expires = self._clock() + lease_ttl
                    self._deadline = self._monotonic() + lease_ttl
                    record.expires = self._expires
                record.phase, record.owner = "active", self._owner
                record.owner_pid = os.getpid()
                try:
                    record.owner_created = psutil.Process(
                        record.owner_pid
                    ).create_time()
                except (psutil.Error, OSError):
                    record.owner_created = None
                record.persistent = persistent
                record.generation += 1
                self._save(record)
                try:
                    tunnel = await self.manager.start(self.port)
                    if (
                        tunnel.public_url + "/mcp" != self.endpoint
                        or tunnel.local_port != self.port
                    ):
                        raise RuntimeError("Connector target changed")
                    self._open = True
                    if not self.admitted():
                        raise RuntimeError(
                            "Lease or connector unavailable during activation"
                        )
                    self._watcher = asyncio.create_task(self._watch(self._owner))
                except BaseException:
                    await self._stop(record)
                    raise

    async def _close_connector(self) -> bool:
        """Local close is mandatory even when durability or remote lookup fails."""
        self._open = False
        if self._watcher is not None and self._watcher is not asyncio.current_task():
            self._watcher.cancel()
        self._watcher = None
        callbacks, self._revocations = self._revocations, []
        failed = False
        for close in callbacks:
            try:
                close()
            except Exception:
                failed = True
        cleanup = asyncio.create_task(asyncio.wait_for(self.manager.stop(), timeout=5))
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        cleanup.result()
        if failed:
            raise RuntimeError("Listener closure unconfirmed")
        return cancelled

    async def _stop(self, record: _Journal) -> None:
        if record.phase not in ("active", "stopping"):
            return
        if self._owner is None or record.owner != self._owner:
            raise RuntimeError("Cannot confirm ownership of the active connector")
        record.phase = "stopping"
        try:
            self._save(record)
        finally:
            cancelled = await self._close_connector()
        record.phase, record.owner = (
            "destroying" if record.disposable else "inactive",
            None,
        )
        record.owner_pid = None
        record.owner_created = None
        self._save(record)
        if cancelled:
            raise asyncio.CancelledError()

    async def _close_owned(self) -> _Journal:
        try:
            record = self._read()
        except (OSError, RuntimeError):
            if self._owner is not None:
                await self._close_connector()
            raise
        await self._stop(record)
        return record

    async def stop(self) -> None:
        with self._lock():
            record = await self._close_owned()
        if record.disposable and record.phase == "destroying":
            await self.destroy()

    async def _retire(self, item: Resource, intent: _Intent) -> None:
        for step in _RETIRE.get(item.role, ()):
            if await self._resolve(item.role, intent) != item:
                raise RuntimeError("Unverified retirement target")
            pending = await self.control.retirement_pending(item, step)
            if pending is True:
                await self.control.retire(item, step)
                pending = await self.control.retirement_pending(item, step)
            if pending is not False:
                raise RuntimeError("Resource retirement unconfirmed")

    def recover_crashed_owner(self) -> dict[str, object]:
        """Transition an orphaned active/stopping journal when its owner PID is proven dead."""
        with self._lock():
            record = self._read()
            if record.phase not in ("active", "stopping"):
                return self.status()
            if self._owner is not None and self._owner == record.owner:
                raise RuntimeError(
                    "Current process owns the active session; call stop() instead"
                )
            alive = _owner_process_alive(record)
            if alive is True:
                raise RuntimeError(
                    "Recorded owner process is still running; refusing crash recovery"
                )
            if alive is None:
                raise RuntimeError(
                    "Cannot prove owner process exited (owner PID unrecorded)"
                )
            record.phase = "destroying" if record.disposable else "inactive"
            record.owner = None
            record.owner_pid = None
            record.owner_created = None
            self._save(record)
            return self.status()

    async def reconcile_cleanup(self, *, destroy: bool = False) -> dict[str, object]:
        """Recover a crashed owner if proven dead and optionally finish pending destruction."""
        record = self._read()
        if record.phase in ("active", "stopping") and (
            self._owner is None or self._owner != record.owner
        ):
            self.recover_crashed_owner()
            record = self._read()
        if destroy or record.phase == "destroying" or record.disposable:
            await self.destroy()
        return self.cleanup_receipt()

    async def destroy(self) -> None:
        with self._lock():
            record = await self._close_owned()
            if record.phase == "destroyed":
                return
            record.phase = "destroying"
            self._save(record)
            async with asyncio.timeout(self._operation_timeout):
                for role in _REMOVE:
                    intent = record.resources.get(role)
                    if intent is None:
                        continue
                    if not intent.owned:
                        # Borrowed/adopted resource: never retire or delete on teardown.
                        # Dependent owned resources (dns, ingress) are already removed above.
                        del record.resources[role]
                        self._save(record)
                        continue
                    item = await self._resolve(role, intent)
                    if item is not None:
                        if intent.remote_id is None:
                            if await self.control.read(role, item.remote_id) != item:
                                raise RuntimeError("Unverified retirement target")
                            intent.remote_id = item.remote_id
                            self._save(record)
                        await self._retire(item, intent)
                        if role in _RETIRE:
                            intent.retired = True
                            self._save(record)
                        await self.control.remove(item)
                        if await self._resolve(role, intent) is not None:
                            raise RuntimeError("Removal unconfirmed")
                    elif intent.remote_id is None:
                        raise RuntimeError("Unresolved create intent")
                    elif role in _RETIRE and not intent.retired:
                        raise RuntimeError("Resource missing, retirement unconfirmed")
                    del record.resources[role]
                    self._save(record)
            record.phase = "destroyed"
            self._save(record)

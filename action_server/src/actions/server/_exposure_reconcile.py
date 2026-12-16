"""Private, injected exposure lifecycle for local feasibility checks.

There is deliberately no network implementation, default account or CLI.
Remote inspection must prove ownership independently of a name match. A
control plane that cannot provide this proof must refuse reconciliation.
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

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


class _Intent(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    key: str = Field(pattern=r"^[0-9a-f]{32}$")
    retired: bool = False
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
    generation: int = Field(default=0, ge=0)
    expires: float | None = Field(default=None, allow_inf_nan=False)
    disposable: bool = False
    resources: dict[str, _Intent] = Field(default_factory=dict)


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
        self.manager = manager
        self.control = control
        self.profile = profile
        self.endpoint = endpoint
        self.port = port
        self.binding = binding
        self._owner: str | None = None
        self._clock = clock
        self._monotonic = monotonic
        self._expires = self._deadline = 0.0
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
        expired = active and (
            record.expires is None
            or self._clock() >= record.expires
            or (local_owner and self._monotonic() >= self._deadline)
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

    def admitted(self) -> bool:
        if self._open and not (
            self._clock() < self._expires and self._monotonic() < self._deadline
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
            await asyncio.sleep(
                max(
                    0.0,
                    min(
                        1.0,
                        self._expires - self._clock(),
                        self._deadline - self._monotonic(),
                    ),
                )
            )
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
            or not item.owned
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item.remote_id)
            or intent.remote_id not in (None, item.remote_id)
        ):
            raise RuntimeError("Unverified ownership or changed provider configuration")
        return item

    async def activate(
        self, *, create: bool = False, ttl: float = 7200, disposable: bool = False
    ) -> None:
        if isinstance(ttl, bool) or not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("A positive, finite lease is required")
        with self._lock():
            record = self._read(create=create)
            if record.phase not in ("preparing", "inactive") or self.manager.is_active:
                raise RuntimeError("Profile unavailable for activation")
            async with asyncio.timeout(15):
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
                        intent = record.resources[role] = _Intent(key=uuid4().hex)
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
                self._expires = self._clock() + ttl
                self._deadline = self._monotonic() + ttl
                record.phase, record.owner = "active", self._owner
                record.generation += 1
                record.expires = self._expires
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

    async def destroy(self) -> None:
        with self._lock():
            record = await self._close_owned()
            if record.phase == "destroyed":
                return
            record.phase = "destroying"
            self._save(record)
            async with asyncio.timeout(15):
                for role in _REMOVE:
                    intent = record.resources.get(role)
                    if intent is None:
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

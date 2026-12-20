"""Private, schema-versioned state store for native MCP exposure profiles."""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import stat
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ._common.system_mutex import timed_acquire_mutex
from ._community_expose_lifecycle import (
    _actions_home,
    _is_reparse_point,
    _posix_fchmod,
    _posix_getuid,
    _read_state,
    _reject_reparse_ancestors,
    _write_state,
)

_NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,47}\Z")
_SECRET_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\Z")
_ENV_VAR_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}\Z")
_HOSTNAME_RE = re.compile(r"[a-z0-9.-]{1,253}\Z")
_PLAIN_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?\Z")
_COMPOUND_TTL_RE = re.compile(
    r"(?:(?P<d>\d+(?:\.\d+)?)d)?"
    r"(?:(?P<h>\d+(?:\.\d+)?)h)?"
    r"(?:(?P<m>\d+(?:\.\d+)?)m)?"
    r"(?:(?P<s>\d+(?:\.\d+)?)s)?\Z"
)
_MAX_TTL_SECONDS = 30.0 * 86400.0
_MAX_SECRET_BYTES = 65_536

# Exact, non-wildcard OAuth client callbacks registered on a Cloudflare Access
# Managed OAuth application when the connection does not configure its own.
# ChatGPT uses the stable RFC 9207 callback; Codex uses an explicit loopback
# port that operators set with `mcp_oauth_callback_port = 8787`; Executor uses
# its platform callback. Broad localhost/loopback registration stays disabled.
DEFAULT_OAUTH_CALLBACKS: tuple[str, ...] = (
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "http://127.0.0.1:8787/callback",
    "https://platform.executor.sh/platform/connect/callback",
)

_REDACT_KEY_TOKENS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "assertion",
    "private_key",
    "bearer",
    "cookie",
)
_SAFE_METADATA_SUFFIXES = (
    "_at",
    "_endpoint",
    "_url",
    "_ref",
    "_source",
    "_mode",
    "_count",
    "_revoked",
    "_removed",
)

_ModelT = TypeVar("_ModelT", bound=BaseModel)


class ExposureStoreError(RuntimeError):
    """Raised when exposure state or secret storage fails safety checks."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_name(value: str) -> str:
    if not isinstance(value, str) or not _NAME_RE.fullmatch(value):
        raise ValueError("Exposure name must match [a-z][a-z0-9-]{0,47}")
    return value


def _validate_sha256_hex(value: str) -> str:
    if not isinstance(value, str) or not _SHA256_HEX_RE.fullmatch(value):
        raise ValueError("Expected 64-character lowercase hexadecimal SHA-256 digest")
    return value


def _validate_hostname(value: str) -> str:
    if not isinstance(value, str) or not _HOSTNAME_RE.fullmatch(value):
        raise ValueError("Invalid exposure hostname")
    return value


def _validate_port(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 65535:
        raise ValueError("Port must be between 0 and 65535")
    return value


def _validate_leeway(value: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not 0.0 <= float(value) <= 30.0
    ):
        raise ValueError("leeway_seconds must be finite and between 0 and 30")
    return float(value)


def parse_ttl_duration(raw: str) -> float:
    """Parse a bounded TTL duration string (e.g. '30m', '2h', '1h30m', '3600s', '3600')."""
    if isinstance(raw, bool) or not isinstance(raw, str):
        raise ValueError("TTL duration must be a string")
    text = raw.strip().lower()
    if not text:
        raise ValueError("TTL duration must not be empty")
    if _PLAIN_NUMBER_RE.fullmatch(text):
        seconds = float(text)
    else:
        match = _COMPOUND_TTL_RE.fullmatch(text)
        if not match or not any(
            match.group(k) is not None for k in ("d", "h", "m", "s")
        ):
            raise ValueError(f"Invalid TTL duration: {raw!r}")
        seconds = (
            float(match.group("d") or 0) * 86400.0
            + float(match.group("h") or 0) * 3600.0
            + float(match.group("m") or 0) * 60.0
            + float(match.group("s") or 0)
        )
    if not math.isfinite(seconds) or seconds <= 0.0:
        raise ValueError("TTL duration must be finite and greater than zero")
    if seconds > _MAX_TTL_SECONDS:
        raise ValueError("TTL duration must not exceed 30 days")
    return seconds


def compute_profile_binding(
    profile: str, hostname: str, package_name: str, connection: str
) -> str:
    """Compute a deterministic 64-hex SHA-256 binding for an exposure profile."""
    validate_name(profile)
    validate_name(connection)
    _validate_hostname(hostname)
    if not isinstance(package_name, str) or not package_name.strip():
        raise ValueError("package_name must be a non-empty string")
    payload = json.dumps(
        ["exposure-profile-v1", profile, hostname, package_name, connection],
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(payload).hexdigest()


class CredentialSource(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    kind: Literal["file", "env"]
    path: str | None = None
    env_var: str | None = None

    @model_validator(mode="after")
    def _validate_source(self) -> CredentialSource:
        if self.kind == "file":
            if not self.path or not self.path.strip() or self.env_var is not None:
                raise ValueError(
                    "File credential source requires 'path' and forbids 'env_var'"
                )
        else:
            if (
                not self.env_var
                or not _ENV_VAR_RE.fullmatch(self.env_var)
                or self.path is not None
            ):
                raise ValueError(
                    "Env credential source requires valid 'env_var' and forbids 'path'"
                )
        return self


class ConnectionRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    schema_version: Literal[1] = 1
    name: str
    provider: Literal["cloudflare", "static"]
    account_id: str | None = None
    zone_id: str | None = None
    zone_name: str | None = None
    hostname_base: str | None = None
    team_domain: str | None = None
    approved_email: str | None = None
    credential_source: CredentialSource | None = None
    adopted_tunnel_id: str | None = None
    adopted_tunnel_name: str | None = None
    cloudflared_path: str | None = None
    external_connector: bool = False
    allowed_redirect_uris: list[str] = Field(default_factory=list)
    allow_any_on_loopback: bool = False
    capabilities: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=_utc_now_iso)
    updated_at: str = Field(default_factory=_utc_now_iso)

    @model_validator(mode="before")
    @classmethod
    def _default_adopted_connector(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("adopted_tunnel_id"):
            return {"external_connector": True, **data}
        return data

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return validate_name(value)


class CapabilityPin(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    name: str
    kind: Literal["tool", "resource", "template", "prompt"]
    contract_sha256: str
    action_id: str | None = None

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("Capability name must be non-empty")
        return value

    @field_validator("contract_sha256")
    @classmethod
    def _check_sha(cls, value: str) -> str:
        return _validate_sha256_hex(value)


class OAuthDiscoveryRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    resource: str | None = None
    authorization_server: str | None = None
    authorization_endpoint: str | None = None
    token_endpoint: str | None = None
    registration_mode: str | None = None
    allowed_callbacks: list[str] = Field(default_factory=list)


class AccessConfigRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    issuer: str
    audience: str
    certs_url: str
    approved_email: str
    enrolled_subject: str | None = None
    leeway_seconds: float = 0.0

    @field_validator("leeway_seconds")
    @classmethod
    def _check_leeway(cls, value: float) -> float:
        return _validate_leeway(value)


class OAuthResourceServerConfig(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    issuer: str
    jwks_url: str
    audience: str
    resource: str
    authorization_servers: list[str]
    required_scopes: list[str] = Field(default_factory=list)
    leeway_seconds: float = 0.0

    @field_validator("leeway_seconds")
    @classmethod
    def _check_leeway(cls, value: float) -> float:
        return _validate_leeway(value)


class ProviderResourceRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    role: str
    intent_key: str
    remote_id: str | None = None
    owned: bool = True
    retired: bool = False
    extra: dict[str, str] = Field(default_factory=dict)


class ProfileRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    schema_version: Literal[1] = 1
    profile: str
    connection: str
    provider: Literal["cloudflare", "static"]
    auth_mode: Literal["cloudflare-access", "static-bearer", "oauth-resource-server"]
    hostname: str
    endpoint: str
    listen_host: Literal["127.0.0.1", "::1"] = "127.0.0.1"
    listen_port: int
    package_name: str
    package_id: str | None = None
    capabilities: list[CapabilityPin] = Field(default_factory=list)
    policy_revision: str
    binding: str
    disposable: bool = False
    provisioning_pending: bool = False
    oauth_discovery: OAuthDiscoveryRecord | None = None
    access: AccessConfigRecord | None = None
    oauth_resource: OAuthResourceServerConfig | None = None
    secret_ref: str | None = None
    bearer_secret_ref: str | None = None
    connector_secret_ref: str | None = None
    external_connector: bool = False
    resources: dict[str, ProviderResourceRecord] = Field(default_factory=dict)
    created_at: str = Field(default_factory=_utc_now_iso)
    updated_at: str = Field(default_factory=_utc_now_iso)

    @property
    def effective_bearer_secret_ref(self) -> str | None:
        if self.bearer_secret_ref:
            return self.bearer_secret_ref
        if self.auth_mode == "static-bearer" and self.provider == "static":
            return self.secret_ref
        return None

    @property
    def effective_connector_secret_ref(self) -> str | None:
        if self.connector_secret_ref:
            return self.connector_secret_ref
        if self.provider == "cloudflare" and self.auth_mode != "static-bearer":
            return self.secret_ref
        return None

    def all_secret_refs(self) -> list[str]:
        refs: list[str] = []
        for candidate in (
            self.bearer_secret_ref,
            self.connector_secret_ref,
            self.secret_ref,
        ):
            if candidate and candidate not in refs:
                refs.append(candidate)
        return refs

    @field_validator("profile", "connection")
    @classmethod
    def _check_names(cls, value: str) -> str:
        return validate_name(value)

    @field_validator("hostname")
    @classmethod
    def _check_hostname(cls, value: str) -> str:
        return _validate_hostname(value)

    @field_validator("listen_port")
    @classmethod
    def _check_port(cls, value: int) -> int:
        return _validate_port(value)

    @field_validator("binding")
    @classmethod
    def _check_binding(cls, value: str) -> str:
        return _validate_sha256_hex(value)


class ReadinessRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    stage: Literal[
        "starting",
        "local_healthy",
        "connector_connected",
        "challenge_verified",
        "connectable",
        "ready",
        "stopped",
        "failed",
    ] = "starting"
    local_healthy_at: str | None = None
    connector_connected_at: str | None = None
    challenge_verified_at: str | None = None
    connectable_at: str | None = None
    ready_at: str | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None


class CleanupReceipt(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    local_denied_at: str | None = None
    streams_closed_at: str | None = None
    assertion_expires_at: str | None = None
    connector_retired_at: str | None = None
    app_tokens_revoked_at: str | None = None
    secrets_removed_at: str | None = None
    pending_steps: list[str] = Field(default_factory=list)
    remediation: str | None = None


class ActivationRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    schema_version: Literal[1] = 1
    activation_id: str
    profile: str
    generation: int
    phase: Literal[
        "starting",
        "active",
        "stopping",
        "inactive",
        "destroying",
        "destroyed",
        "cleanup_pending",
    ]
    pid: int | None = None
    process_created: float | None = None
    listen_host: Literal["127.0.0.1", "::1"] = "127.0.0.1"
    listen_port: int
    control_port: int | None = None
    control_secret_ref: str | None = None
    started_at: str = Field(default_factory=_utc_now_iso)
    expires_at: str | None = None
    expires_epoch: float | None = None
    persistent: bool = False
    connector_pid: int | None = None
    connector_created: float | None = None
    readiness: ReadinessRecord = Field(default_factory=ReadinessRecord)
    cleanup_receipt: CleanupReceipt | None = None

    @field_validator("profile")
    @classmethod
    def _check_profile(cls, value: str) -> str:
        return validate_name(value)

    @field_validator("generation")
    @classmethod
    def _check_generation(cls, value: int) -> int:
        if isinstance(value, bool) or value < 0:
            raise ValueError("generation must be a non-negative integer")
        return value

    @field_validator("listen_port")
    @classmethod
    def _check_listen_port(cls, value: int) -> int:
        return _validate_port(value)

    @field_validator("control_port")
    @classmethod
    def _check_control_port(cls, value: int | None) -> int | None:
        if value is None:
            return None
        return _validate_port(value)


def _ensure_private_dir(path: Path, *, create: bool) -> Path:
    _reject_reparse_ancestors(path)
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists():
        metadata = path.lstat()
        if _is_reparse_point(metadata) or not stat.S_ISDIR(metadata.st_mode):
            raise ExposureStoreError(
                f"Exposure directory must be a real directory: {path}"
            )
        if os.name != "nt" and (
            metadata.st_uid != _posix_getuid() or metadata.st_mode & 0o077
        ):
            raise ExposureStoreError(
                f"Exposure directory must be owned and private (0700): {path}"
            )
    return path


def exposure_root(*, create: bool = False) -> Path:
    """Return the private $ACTIONS_HOME/exposure directory."""
    home = _actions_home(create=create)
    return _ensure_private_dir(home / "exposure", create=create)


def _section_dir(section: str, *, create: bool = False) -> Path:
    root = exposure_root(create=create)
    return _ensure_private_dir(root / section, create=create)


@contextmanager
def _store_lock(lock_name: str):
    root = exposure_root(create=True)
    with timed_acquire_mutex(
        lock_name,
        base_dir=root,
        timeout=5.0,
        raise_error_on_timeout=True,
    ):
        yield


def _reject_symlink_target(path: Path) -> None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    if _is_reparse_point(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise ExposureStoreError(f"Exposure state file must be a regular file: {path}")


def _save_record(section: str, name: str, record: BaseModel) -> Path:
    validate_name(name)
    with _store_lock(f"exposure-{section}-{name}"):
        directory = _section_dir(section, create=True)
        target = directory / f"{name}.json"
        _reject_symlink_target(target)
        _write_state(record.model_dump(mode="json"), path=target)
        return target


def _load_record(section: str, name: str, model_cls: type[_ModelT]) -> _ModelT | None:
    validate_name(name)
    directory = _section_dir(section, create=False)
    if not directory.exists():
        return None
    target = directory / f"{name}.json"
    raw = _read_state(path=target)
    if raw is None:
        return None
    if (
        raw.get("status") == "failed"
        and "reason" in raw
        and "schema_version" not in raw
    ):
        raise ExposureStoreError(
            f"Unsafe or invalid exposure state for {section}/{name}: {raw['reason']}"
        )
    return model_cls.model_validate(raw)


def _list_records(section: str, model_cls: type[_ModelT]) -> list[_ModelT]:
    directory = _section_dir(section, create=False)
    if not directory.exists():
        return []
    records: list[_ModelT] = []
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if not entry.name.endswith(".json"):
            continue
        stem = entry.name[: -len(".json")]
        if not _NAME_RE.fullmatch(stem):
            continue
        loaded = _load_record(section, stem, model_cls)
        if loaded is not None:
            records.append(loaded)
    return records


def _delete_record(section: str, name: str) -> bool:
    validate_name(name)
    directory = _section_dir(section, create=False)
    if not directory.exists():
        return False
    with _store_lock(f"exposure-{section}-{name}"):
        target = directory / f"{name}.json"
        try:
            metadata = target.lstat()
        except FileNotFoundError:
            return False
        if _is_reparse_point(metadata) or not stat.S_ISREG(metadata.st_mode):
            raise ExposureStoreError(
                f"Refusing to delete non-regular exposure state file: {target}"
            )
        target.unlink()
        return True


def save_connection(record: ConnectionRecord) -> Path:
    return _save_record("connections", record.name, record)


def load_connection(name: str) -> ConnectionRecord | None:
    return _load_record("connections", name, ConnectionRecord)


def list_connections() -> list[ConnectionRecord]:
    return _list_records("connections", ConnectionRecord)


def delete_connection(name: str) -> bool:
    return _delete_record("connections", name)


def save_profile(record: ProfileRecord) -> Path:
    return _save_record("profiles", record.profile, record)


def load_profile(profile: str) -> ProfileRecord | None:
    return _load_record("profiles", profile, ProfileRecord)


def list_profiles() -> list[ProfileRecord]:
    return _list_records("profiles", ProfileRecord)


def delete_profile(profile: str) -> bool:
    return _delete_record("profiles", profile)


def save_activation(record: ActivationRecord) -> Path:
    return _save_record("activations", record.profile, record)


def load_activation(profile: str) -> ActivationRecord | None:
    return _load_record("activations", profile, ActivationRecord)


def list_activations() -> list[ActivationRecord]:
    return _list_records("activations", ActivationRecord)


def delete_activation(profile: str) -> bool:
    return _delete_record("activations", profile)


def write_private_secret(name: str, secret: str) -> Path:
    """Atomically write a private 0o600 secret inside $ACTIONS_HOME/exposure/secrets/."""
    if not isinstance(name, str) or not _SECRET_NAME_RE.fullmatch(name) or ".." in name:
        raise ValueError("Invalid secret name")
    if not isinstance(secret, str) or not secret:
        raise ValueError("Secret must be a non-empty string")
    encoded = secret.encode("utf-8")
    if len(encoded) > _MAX_SECRET_BYTES:
        raise ValueError("Secret exceeds maximum allowed size")

    secrets_dir = _section_dir("secrets", create=True)
    target = secrets_dir / f"{name}.secret"
    _reject_reparse_ancestors(target.parent)
    _reject_symlink_target(target)

    fd, temporary = tempfile.mkstemp(prefix=f"{name}.", dir=secrets_dir)
    try:
        if os.name != "nt":
            _posix_fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        if os.name == "posix":
            dir_fd = os.open(secrets_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return target


def read_private_secret(path: Path) -> str:
    """Bounded read of a private regular secret file (owner-only 0o600/0o400, no symlinks)."""
    target = Path(os.path.abspath(Path(path).expanduser()))
    try:
        _reject_reparse_ancestors(target.parent)
    except RuntimeError as exc:
        raise ExposureStoreError(str(exc)) from exc
    try:
        named_metadata = target.lstat()
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Secret file not found: {target}") from exc
    if _is_reparse_point(named_metadata) or not stat.S_ISREG(named_metadata.st_mode):
        raise ExposureStoreError(f"Secret file must be a regular file: {target}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(target, flags)
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or not os.path.samestat(named_metadata, metadata)
        ):
            raise ExposureStoreError(f"Secret file failed identity check: {target}")
        if metadata.st_size > _MAX_SECRET_BYTES:
            raise ExposureStoreError(
                f"Secret file exceeds maximum allowed size: {target}"
            )
        if os.name != "nt":
            mode = stat.S_IMODE(metadata.st_mode)
            if metadata.st_uid != _posix_getuid() or mode not in (0o600, 0o400):
                raise ExposureStoreError(
                    f"Secret file must be owned by current user with 0600 permissions: {target}"
                )
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            raw = stream.read(_MAX_SECRET_BYTES + 1)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(raw) > _MAX_SECRET_BYTES:
        raise ExposureStoreError(f"Secret file exceeds maximum allowed size: {target}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ExposureStoreError(f"Secret file is not valid UTF-8: {target}") from exc


def delete_private_secret(path: Path) -> bool:
    """Safely unlink a private secret file ONLY if it is strictly inside $ACTIONS_HOME/exposure/secrets/."""
    secrets_dir = exposure_root(create=False) / "secrets"
    secrets_abs = Path(os.path.abspath(secrets_dir))
    raw_path = Path(path).expanduser()
    # Reject explicit traversal segments before normalization.
    if ".." in raw_path.parts:
        raise ValueError("Refusing to delete secret path containing traversal segments")
    target = Path(os.path.abspath(raw_path))
    try:
        target.relative_to(secrets_abs)
    except ValueError as exc:
        raise ValueError(
            "Refusing to delete secret outside exposure secrets directory"
        ) from exc
    if target == secrets_abs:
        raise ValueError("Refusing to delete exposure secrets directory itself")
    if not secrets_abs.exists():
        return False
    _ensure_private_dir(secrets_abs, create=False)
    try:
        _reject_reparse_ancestors(target.parent)
    except RuntimeError as exc:
        raise ExposureStoreError(str(exc)) from exc
    try:
        metadata = target.lstat()
    except FileNotFoundError:
        return False
    if _is_reparse_point(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise ExposureStoreError(
            f"Refusing to delete non-regular secret file: {target}"
        )
    resolved_secrets = secrets_abs.resolve(strict=True)
    resolved_parent = target.parent.resolve(strict=True)
    if not resolved_parent.is_relative_to(resolved_secrets):
        raise ValueError("Refusing to delete secret outside exposure secrets directory")
    target.unlink()
    return True


def generate_static_bearer_secret() -> str:
    """Generate a dedicated high-entropy secret valid for StaticBearer."""
    return secrets.token_urlsafe(48)


def _is_secret_key(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    normalized = key.strip().lower().replace("-", "_")
    if not normalized:
        return False
    if normalized.endswith(_SAFE_METADATA_SUFFIXES):
        return False
    return any(token in normalized for token in _REDACT_KEY_TOKENS)


def redact_secret_values(data: Any) -> Any:
    """Recursively copy nested dicts/lists, redacting values under secret-like keys."""
    if isinstance(data, dict):
        result: dict[Any, Any] = {}
        for key, value in data.items():
            if _is_secret_key(key) and not isinstance(value, (dict, list, tuple)):
                result[key] = "[REDACTED]" if value is not None else None
            elif _is_secret_key(key) and isinstance(value, (list, tuple)):
                redacted_items = [
                    "[REDACTED]"
                    if not isinstance(item, (dict, list, tuple))
                    else redact_secret_values(item)
                    for item in value
                ]
                result[key] = (
                    tuple(redacted_items)
                    if isinstance(value, tuple)
                    else redacted_items
                )
            else:
                result[key] = redact_secret_values(value)
        return result
    if isinstance(data, list):
        return [redact_secret_values(item) for item in data]
    if isinstance(data, tuple):
        return tuple(redact_secret_values(item) for item in data)
    return data

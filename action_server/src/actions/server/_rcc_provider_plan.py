"""Validation for RCC's guarded package-provider schema."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import urlsplit

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

PROVIDER_PLAN_GUARD = "rcc-provider-plan-v1"
_PROVIDERS = {"micromamba", "rattler", "uv-runtime", "uv", "pip"}
_CHANNEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
_UV_TARGETS = {
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "x86_64-apple-darwin",
    "aarch64-apple-darwin",
    "x86_64-pc-windows-msvc",
}
_NATIVE_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?")
_NATIVE_TARGETS = {
    "linux_amd64",
    "linux_arm64",
    "darwin_amd64",
    "darwin_arm64",
    "windows_amd64",
}
_CONDA_PIN_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9_.-]*)=(?P<version>[0-9]+(?:\.[0-9]+)*(?:[A-Za-z][0-9A-Za-z]*(?:[.+_-][0-9A-Za-z]+)*)?)$"
)
_PYPI_PIN_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9_.-]*)==(?P<version>[^\s]+)$"
)


def _is_pypi_version(version: str) -> bool:
    try:
        Version(version)
    except InvalidVersion:
        return False
    return True


def validate_operator_channel_endpoint(value: str) -> str:
    """Accept a channel alias or credential-free HTTPS RCC endpoint."""

    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        raise ValueError("RCC_ENDPOINT_CONDA must be a channel alias or HTTPS URL")
    if _CHANNEL_RE.fullmatch(value):
        return value
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        raise ValueError("RCC_ENDPOINT_CONDA is invalid") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("RCC_ENDPOINT_CONDA must be credential-free HTTPS")
    return value


def is_provider_plan(package: object) -> bool:
    return (
        isinstance(package, dict) and package.get("dependencies") == PROVIDER_PLAN_GUARD
    )


def _reject_embedded_credentials(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and any(
                marker in key.casefold()
                for marker in (
                    "password",
                    "secret",
                    "credential",
                    "token",
                    "authorization",
                )
            ):
                raise ValueError("provider plans must not embed credentials")
            _reject_embedded_credentials(item)
    elif isinstance(value, list):
        for item in value:
            _reject_embedded_credentials(item)
    elif isinstance(value, str) and "://" in value:
        try:
            parsed = urlsplit(value)
            _ = parsed.port
        except ValueError:
            raise ValueError("provider plan URL is invalid") from None
        if parsed.username is not None or parsed.password is not None or parsed.query:
            raise ValueError("provider plans must not embed credentials or signed URLs")


def validate_provider_plan(
    package: object, *, devenv: bool = False
) -> tuple[dict[str, Any], ...]:
    """Validate the supported RCC plan envelope and return cache-visible pins."""

    if (
        not isinstance(package, dict)
        or package.get("dependencies") != PROVIDER_PLAN_GUARD
    ):
        raise ValueError("provider plan requires dependencies: rcc-provider-plan-v1")
    if package.get("spec-version") != "v2":
        raise ValueError("RCC provider plans require spec-version: v2")
    plan = package.get("rcc")
    if (
        not isinstance(plan, dict)
        or isinstance(plan.get("schema-version"), bool)
        or plan.get("schema-version") != 1
    ):
        raise ValueError("RCC provider plan requires rcc.schema-version: 1")
    if {"prefix", "channels", "dev-dependencies", "rccPostInstall"} & package.keys():
        raise ValueError("provider plans reject top-level provider configuration")
    _reject_embedded_credentials(plan)

    if "layers" in plan:
        if set(plan) != {"schema-version", "layers"}:
            raise ValueError("RCC layered plans contain unsupported fields")
        layers = plan["layers"]
        if not isinstance(layers, list) or not 1 <= len(layers) <= 16:
            raise ValueError("RCC provider plan layers must contain 1 to 16 entries")
    else:
        if set(plan) - {
            "schema-version",
            "package-managers",
            "channels",
            "dependencies",
            "dev-dependencies",
        }:
            raise ValueError("RCC provider shorthand contains unsupported fields")
        managers = plan.get("package-managers")
        dependencies = plan.get("dependencies")
        channels = plan.get("channels", [])
        if (
            not isinstance(managers, dict)
            or set(managers) - {"conda", "pypi"}
            or not isinstance(dependencies, dict)
            or set(dependencies) - {"conda-forge", "pypi"}
            or not isinstance(channels, list)
        ):
            raise ValueError(
                "RCC provider shorthand has invalid managers, channels, or dependencies"
            )
        if not channels and managers.get("conda") != "uv-runtime":
            channels = ["conda-forge"]
        dev = plan.get("dev-dependencies", {})
        if not isinstance(dev, dict) or set(dev) - {"conda-forge", "pypi"}:
            raise ValueError("RCC provider shorthand dev dependencies are invalid")

        def shorthand_packages(kind: str) -> list:
            runtime = dependencies.get(kind, [])
            development = dev.get(kind, [])
            if not isinstance(runtime, list) or not isinstance(development, list):
                raise ValueError("RCC provider dependencies must be lists")
            return runtime + development if devenv else runtime

        if "conda" not in managers:
            raise ValueError(
                "RCC shorthand requires a Conda manager for its first layer"
            )
        layers = [
            {
                "provider": managers["conda"],
                "channels": channels,
                "packages": shorthand_packages("conda-forge"),
            }
        ]
        if shorthand_packages("pypi") and "pypi" not in managers:
            raise ValueError("RCC shorthand PyPI dependencies require a PyPI manager")
        if "pypi" in managers:
            layers.append(
                {
                    "provider": managers["pypi"],
                    "packages": shorthand_packages("pypi"),
                }
            )
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    python_provider = False
    uv_runtime_lock_version: str | None = None
    for index, layer in enumerate(layers):
        if not isinstance(layer, dict) or set(layer) - {
            "provider",
            "packages",
            "channels",
            "tool-lock",
            "native-tool-pin",
            "version",
        }:
            raise ValueError("RCC provider layer contains unsupported fields")
        provider = layer.get("provider")
        if not isinstance(provider, str) or provider not in _PROVIDERS:
            raise ValueError("RCC provider layer selects an unsupported provider")
        if provider in {"micromamba", "rattler", "uv-runtime"}:
            if index != 0 or python_provider:
                raise ValueError("RCC Python provider must be the first layer")
            python_provider = True
        elif not python_provider:
            raise ValueError("RCC uv/pip layers require an earlier Python provider")

        packages = layer.get("packages")
        if not isinstance(packages, list) or not 1 <= len(packages) <= 128:
            raise ValueError("RCC provider packages must be a bounded list")
        channels = layer.get("channels", [])
        if provider in {"rattler", "micromamba"} and not channels:
            raise ValueError("RCC Conda providers must name an approved channel")
        if provider in {"uv", "uv-runtime", "pip"} and channels:
            raise ValueError("RCC UV and PyPI layers cannot own Conda channels")
        if provider == "uv-runtime" and (
            len(packages) != 1
            or not isinstance(packages[0], str)
            or not re.fullmatch(r"python=[0-9]+\.[0-9]+\.[0-9]+", packages[0])
        ):
            raise ValueError("RCC uv-runtime requires one exact Python pin")
        if not isinstance(channels, list) or len(channels) > 32:
            raise ValueError("RCC provider channels must be a bounded list")
        for channel in channels:
            if not isinstance(channel, str) or not _CHANNEL_RE.fullmatch(channel):
                raise ValueError(
                    "RCC channels must use named operator-configured aliases"
                )
        if len(set(channels)) != len(channels):
            raise ValueError("RCC provider channels must not contain duplicates")

        pin_pattern = (
            _CONDA_PIN_RE
            if provider in {"micromamba", "rattler", "uv-runtime"}
            else _PYPI_PIN_RE
        )
        for package_spec in packages:
            if not isinstance(package_spec, str) or len(package_spec) > 256:
                raise ValueError("RCC provider package pin is invalid")
            match = pin_pattern.fullmatch(package_spec)
            if match is None or (
                pin_pattern is _PYPI_PIN_RE
                and not _is_pypi_version(match.group("version"))
            ):
                operator = (
                    "name=version" if pin_pattern is _CONDA_PIN_RE else "name==version"
                )
                raise ValueError(
                    f"RCC {provider} packages require exact {operator} pins"
                )
            name = match.group("name").lower()
            if pin_pattern is _PYPI_PIN_RE:
                name = canonicalize_name(name)
            identity = ("pypi" if pin_pattern is _PYPI_PIN_RE else provider, name)
            if identity in seen:
                raise ValueError("RCC provider plan contains duplicate package pins")
            seen.add(identity)
            item = {
                "kind": (
                    "python-version"
                    if name == "python" and index == 0
                    else (
                        "system-package"
                        if provider in {"micromamba", "rattler"}
                        else "python-package"
                    )
                ),
                "name": name,
                "constraint": "==" + match.group("version"),
                "provider": provider,
            }
            if channels:
                item["channels"] = list(channels)
            normalized.append(item)

        version = layer.get("version", "")
        default_version = {
            "micromamba": "2.10.0",
            "rattler": "0.1.0",
            "uv-runtime": "0.9.26",
            "uv": "0.9.26",
            "pip": "25.0.1",
        }[provider]
        tool_lock = layer.get("tool-lock")
        native_pin = layer.get("native-tool-pin")
        if not isinstance(version, str):
            raise ValueError("RCC provider version must be a string")
        if version:
            if isinstance(tool_lock, dict):
                expected_version = tool_lock.get("version")
            elif provider == "uv" and uv_runtime_lock_version is not None:
                expected_version = uv_runtime_lock_version
            elif isinstance(native_pin, dict):
                expected_version = native_pin.get("version")
            elif provider == "uv" and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
                expected_version = version
            else:
                expected_version = default_version
            if version != expected_version:
                raise ValueError("unsupported RCC provider version or pin conflict")
            normalized.append(
                {
                    "kind": "feature",
                    "name": provider + "-version",
                    "constraint": "==" + version,
                    "provider": provider,
                }
            )
        if tool_lock is not None:
            if provider not in {"uv-runtime", "uv"} or not isinstance(tool_lock, dict):
                raise ValueError("RCC tool-lock is supported only as a UV lock object")
            if (
                set(tool_lock) != {"version", "target", "archiveSHA256", "binarySHA256"}
                or not all(isinstance(tool_lock[key], str) for key in tool_lock)
                or tool_lock["target"] not in _UV_TARGETS
                or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", tool_lock["version"])
                or not all(
                    re.fullmatch(r"[a-f0-9]{64}", tool_lock[key])
                    for key in ("archiveSHA256", "binarySHA256")
                )
            ):
                raise ValueError(
                    "RCC UV tool-lock has an invalid version, target or digest"
                )
            try:
                encoded_lock = json.dumps(
                    tool_lock, sort_keys=True, separators=(",", ":")
                )
            except (TypeError, ValueError) as exc:
                raise ValueError("RCC tool-lock must be JSON data") from exc
            if len(encoded_lock.encode("utf-8")) > 64 * 1024:
                raise ValueError("RCC tool-lock exceeds its size limit")
            if provider == "uv-runtime":
                uv_runtime_lock_version = tool_lock["version"]
            normalized.append(
                {
                    "kind": "feature",
                    "name": "uv",
                    "constraint": "sha256:"
                    + hashlib.sha256(encoded_lock.encode("utf-8")).hexdigest(),
                    "provider": provider,
                }
            )

        native_tool_pin = layer.get("native-tool-pin")
        if native_tool_pin is not None:
            if provider not in {"micromamba", "rattler"} or not isinstance(
                native_tool_pin, dict
            ):
                raise ValueError(
                    "RCC native-tool-pin is supported only for Conda providers"
                )
            required = {"version", "target", "sha256"}
            if set(native_tool_pin) - (required | {"protocol"}) or not required <= set(
                native_tool_pin
            ):
                raise ValueError(
                    "RCC native-tool-pin must name version, target and sha256"
                )
            if (
                not isinstance(native_tool_pin["version"], str)
                or not _NATIVE_VERSION_RE.fullmatch(native_tool_pin["version"])
                or not isinstance(native_tool_pin["target"], str)
                or native_tool_pin["target"] not in _NATIVE_TARGETS
                or not isinstance(native_tool_pin["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", native_tool_pin["sha256"])
            ):
                raise ValueError(
                    "RCC native-tool-pin requires a valid version, target and lowercase SHA-256 digest"
                )
            if provider == "rattler" and native_tool_pin.get("protocol") != "1":
                raise ValueError("RCC Rattler native-tool-pin requires protocol 1")
            if provider == "micromamba" and native_tool_pin.get("protocol", "") != "":
                raise ValueError("RCC micromamba does not support a protocol pin")
            normalized.append(
                {
                    "kind": "feature",
                    "name": provider,
                    "constraint": "sha256:"
                    + hashlib.sha256(
                        json.dumps(
                            native_tool_pin, sort_keys=True, separators=(",", ":")
                        ).encode()
                    ).hexdigest(),
                    "provider": provider,
                }
            )

    if not python_provider:
        raise ValueError("RCC provider plan must begin with a Python provider")
    if not any(item["kind"] == "python-version" for item in normalized):
        raise ValueError("RCC provider plan first layer must pin a Python version")
    return tuple(
        sorted(
            normalized,
            key=lambda item: (
                item.get("kind", ""),
                item.get("name", ""),
                item.get("provider", ""),
                ",".join(item.get("channels", [])),
                item.get("constraint", ""),
            ),
        )
    )

"""Offline feasibility checks; no network client or provider capability claim.

Provider wire facts are recorded separately in the pinned subset. This seam's
stricter requirements are local fixture policy, never implied Cloudflare API
requirements. Real metadata, callback registration, ingress and entitlement
remain to be verified by authorized Gate 0.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit


class WireDenied(ValueError):
    pass


class WireUnproven(WireDenied):
    pass


def _deny() -> None:
    raise WireDenied("fixture evidence does not meet the local contract")


def _https(value: object) -> bool:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or any(c.isspace() or ord(c) < 32 for c in value)
    ):
        return False
    try:
        parsed = urlsplit(value)
        parsed.port
        return bool(
            parsed.scheme == "https"
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and "*" not in value
        )
    except ValueError:
        return False


def check_discovery(data: dict, expected: dict) -> None:
    try:
        endpoint, resource, authorization_server, assertion_issuer, audience = (
            expected[key]
            for key in (
                "endpoint",
                "resource",
                "authorization_server",
                "assertion_issuer",
                "audience",
            )
        )
        if (
            not all(
                _https(url)
                for url in (endpoint, resource, authorization_server, assertion_issuer)
            )
            or not isinstance(audience, str)
            or not audience
            or len(audience) > 512
        ):
            _deny()
        resource_metadata = data["resource_metadata"]
        server_metadata = data["authorization_metadata"]
        if (
            data["endpoint"] != endpoint
            or resource_metadata["resource"] != resource
            or resource_metadata["authorization_servers"] != [authorization_server]
            or server_metadata["issuer"] != authorization_server
            or data["assertion_issuer"] != assertion_issuer
            or data["app"]["aud"] != audience
        ):
            _deny()
        for name in ("authorization_endpoint", "token_endpoint"):
            if (
                not _https(server_metadata[name])
                or server_metadata[name] != expected[name]
            ):
                _deny()
    except (KeyError, TypeError, AttributeError):
        _deny()


def check_preflight(
    groups: list[dict],
    required: list[tuple[str, str]],
    effective: dict,
    entitlement: str,
) -> None:
    if (
        not isinstance(groups, list)
        or len(groups) > 1000
        or not required
        or entitlement != "supported"
    ):
        _deny()
    for name, scope in required:
        matches = [
            group
            for group in groups
            if isinstance(group, dict) and group.get("name") == name
        ]
        if len(matches) != 1:
            _deny()
        group = matches[0]
        if (
            not isinstance(group.get("id"), str)
            or not group["id"]
            or group.get("is_selectable") is not True
            or not isinstance(group.get("scopes"), list)
            or scope not in group["scopes"]
            or effective.get(name) != "granted"
        ):
            _deny()


def _callback_uri(value: object) -> bool:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or "*" in value
        or any(c.isspace() or ord(c) < 32 for c in value)
    ):
        return False
    try:
        parsed = urlsplit(value)
        parsed.port
        if (
            parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
        ):
            return False
        if parsed.scheme == "https":
            return bool(parsed.hostname)
        if parsed.scheme == "http":
            return (
                parsed.hostname in ("localhost", "127.0.0.1", "::1")
                and parsed.port is not None
            )
        return bool(
            re.fullmatch(r"[a-z][a-z0-9+.-]*", parsed.scheme)
            and not parsed.netloc
            and parsed.path.startswith("/")
        )
    except ValueError:
        return False


def check_callback(config: dict, candidate: str, approved: list[str]) -> None:
    try:
        dynamic = config["dynamic_client_registration"]
        allowed = dynamic["allowed_uris"]
        if (
            config.get("enabled") is not True
            or dynamic.get("enabled") is not True
            or dynamic.get("allow_any_on_localhost") is not False
            or dynamic.get("allow_any_on_loopback") is not False
            or not isinstance(approved, list)
            or not approved
            or len(approved) > 32
            or any(not _callback_uri(item) for item in approved)
            or len(set(approved)) != len(approved)
            or not isinstance(allowed, list)
            or len(set(allowed)) != len(allowed)
            or set(allowed) != set(approved)
            or candidate not in approved
        ):
            _deny()
    except (KeyError, TypeError, AttributeError):
        _deny()


def check_ingress(routes: list[dict], host: str, path: str, origin: str) -> None:
    """Check exact local fixture intent; do not assert provider path semantics."""
    if routes != [
        {"hostname": host, "path": path, "service": origin},
        {"service": "http_status:404"},
    ]:
        _deny()
    # The pinned ingressRule schema requires hostname; a hostname-less terminal
    # catch-all cannot be asserted schema-valid without upstream clarification.
    raise WireUnproven("catch-all rule is not supported by the pinned schema subset")

"""Cloudflare REST API v4 control plane, safe tunnel adoption, and discovery probes.

Uses ``httpx2`` (production runtime dependency) with strict TLS verification,
no redirect following, bounded response reads, and strict secret redaction.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import re
import secrets
import time
import weakref
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx2
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ._common.system_mutex import timed_acquire_mutex
from ._community_expose_lifecycle import _actions_home
from ._exposure_connector import CloudflaredInfo, detect_cloudflared
from ._exposure_reconcile import Resource

DEFAULT_API_BASE_URL = "https://api.cloudflare.com/client/v4"
DEFAULT_MAX_RESPONSE_BYTES = 1024 * 1024  # 1 MiB
_PROBE_MAX_RESPONSE_BYTES = 256 * 1024  # 256 KiB

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)
_DNS_COMMENT_RE = re.compile(r"^actions-runtime:([0-9a-f]{32}):([0-9a-f]{16})$")
_FORBIDDEN_PLAN_KEY_FRAGMENTS = (
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "private_key",
    "cookie",
    "jwt",
    "bearer",
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class CloudflareApiError(RuntimeError):
    """Structured Cloudflare API failure that never echoes credentials."""

    def __init__(
        self,
        *,
        code: int | str | None,
        message: str,
        status_code: int | None = None,
        retryable: bool = False,
        remediation: str | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.remediation = remediation
        parts = [message]
        if code is not None:
            parts.append(f"[code={code}]")
        if status_code is not None:
            parts.append(f"[http={status_code}]")
        if remediation:
            parts.append(f"Remediation: {remediation}")
        super().__init__(" ".join(parts))


def _redact(text: str, *secrets_to_strip: str | None) -> str:
    result = text
    for secret in secrets_to_strip:
        if secret:
            result = result.replace(secret, "[REDACTED]")
    result = re.sub(
        r"(?i)(authorization\s*:\s*bearer\s+)\S+",
        r"\1[REDACTED]",
        result,
    )
    return result


def _validate_https_url(
    url: str, *, allow_loopback_http: bool = False, allow_path: bool = True
) -> str:
    if not isinstance(url, str) or not url:
        raise ValueError("URL must be a non-empty string")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("URL contains control characters or whitespace")
    parsed = urlsplit(url)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("URL must not contain query or fragment")
    if not parsed.hostname:
        raise ValueError("URL must include a hostname")
    parsed.port  # validate explicit port if present
    if not allow_path and parsed.path not in ("", "/"):
        raise ValueError("URL must not include a path")
    if parsed.scheme == "https":
        return url.rstrip("/")
    if (
        allow_loopback_http
        and parsed.scheme == "http"
        and parsed.hostname.lower() in _LOOPBACK_HOSTS
    ):
        return url.rstrip("/")
    raise ValueError("URL must use HTTPS")


def _normalize_hostname(hostname: str) -> str:
    if not isinstance(hostname, str):
        raise ValueError("Hostname must be a string")
    normalized = hostname.strip().rstrip(".").lower()
    if not _HOSTNAME_RE.fullmatch(normalized):
        raise ValueError(f"Invalid hostname: {hostname!r}")
    return normalized


def _normalize_team_domain(auth_domain: str) -> str:
    raw = auth_domain.strip().rstrip("/")
    if not raw:
        raise ValueError("Access organization auth_domain is empty")
    if not raw.startswith("https://") and not raw.startswith("http://"):
        raw = f"https://{raw}"
    return _validate_https_url(raw, allow_loopback_http=False, allow_path=False)


def _default_remediation(status_code: int | None) -> str | None:
    if status_code == 401:
        return (
            "Verify that your Cloudflare API token is active, not expired, and has "
            "no unintended IP restrictions."
        )
    if status_code == 403:
        return (
            "Check Cloudflare API token permissions: Account:Cloudflare Tunnel:Edit, "
            "Account:Access: Apps and Policies:Edit, Account:Access: Organizations Read, "
            "and Zone:DNS:Edit."
        )
    if status_code == 429:
        return "Cloudflare API rate limit reached; retry after a brief backoff."
    if status_code is not None and status_code >= 500:
        return "Cloudflare API reported a server error; retry shortly."
    return None


@dataclass(frozen=True)
class PreflightResult:
    """Structured read-only Cloudflare preflight result (N2.2)."""

    ok: bool
    token_status: str
    account_id: str | None
    account_name: str | None
    zone_id: str | None
    zone_name: str | None
    team_domain: str | None
    entitlement_status: str
    missing_permissions: tuple[str, ...]
    cloudflared_status: CloudflaredInfo
    remediation: tuple[str, ...] = ()
    permission_groups: tuple[str, ...] = ()


@dataclass(frozen=True)
class TunnelInspection:
    """Result of inspecting an existing Cloudflare Tunnel for safe adoption."""

    tunnel_id: str
    name: str
    config_src: str
    status: str | None
    ingress: tuple[dict[str, Any], ...]
    raw_config: dict[str, Any]
    hostname_conflict: bool
    conflicting_rule: dict[str, Any] | None
    connector_token: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class DiscoveryProbeResult:
    """Structured unauthenticated challenge and OAuth discovery readiness result."""

    ok: bool
    canonical_endpoint: str
    challenge_status: int | None
    www_authenticate: str | None
    redirect_location: str | None
    unauthenticated_rejected: bool
    prm_url: str | None
    prm_resource: str | None
    as_metadata_url: str | None
    as_issuer: str | None
    authorization_endpoint: str | None
    token_endpoint: str | None
    registration_endpoint: str | None
    distinct_identities_ok: bool
    errors: tuple[str, ...] = ()


class CloudflareApiClient:
    """Production Cloudflare REST API v4 client built on ``httpx2``."""

    def __init__(
        self,
        api_token: str,
        *,
        api_base_url: str = DEFAULT_API_BASE_URL,
        allow_loopback_http: bool = False,
        timeout: float = 30.0,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        if (
            not isinstance(api_token, str)
            or not api_token
            or any(ch.isspace() or ord(ch) < 32 for ch in api_token)
        ):
            raise ValueError("Cloudflare API token must be a non-empty token string")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout must be a positive finite number")
        if (
            isinstance(max_response_bytes, bool)
            or not isinstance(max_response_bytes, int)
            or max_response_bytes <= 0
        ):
            raise ValueError("max_response_bytes must be a positive integer")
        self._api_token = api_token
        self._api_base_url = _validate_https_url(
            api_base_url, allow_loopback_http=allow_loopback_http, allow_path=True
        )
        self._timeout = float(timeout)
        self._max_response_bytes = max_response_bytes
        self._client = httpx2.AsyncClient(
            verify=True,
            follow_redirects=False,
            timeout=self._timeout,
            transport=transport,
        )

    def __repr__(self) -> str:
        return f"CloudflareApiClient(api_base_url={self._api_base_url!r})"

    async def __aenter__(self) -> CloudflareApiClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    def _headers(self, *, has_body: bool) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._api_token}",
            "Accept": "application/json",
        }
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    async def _request_envelope(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> dict[str, Any]:
        url = f"{self._api_base_url}/{path.lstrip('/')}"
        try:
            async with self._client.stream(
                method,
                url,
                params=params,
                json=json_body,
                headers=self._headers(has_body=json_body is not None),
            ) as response:
                status_code = response.status_code
                if 300 <= status_code < 400:
                    raise CloudflareApiError(
                        code="unexpected_redirect",
                        message="Cloudflare API returned an unexpected redirect",
                        status_code=status_code,
                        retryable=False,
                        remediation="Verify api_base_url points directly to https://api.cloudflare.com/client/v4.",
                    )
                buf = bytearray()
                async for chunk in response.aiter_bytes():
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > self._max_response_bytes:
                        raise CloudflareApiError(
                            code="response_too_large",
                            message="Cloudflare API response exceeded maximum allowed size",
                            status_code=status_code,
                            retryable=False,
                            remediation="Narrow the API query or inspect account/zone object count.",
                        )
        except CloudflareApiError:
            raise
        except httpx2.TimeoutException:
            raise CloudflareApiError(
                code="timeout",
                message=f"Cloudflare API request timed out ({method} {path})",
                status_code=None,
                retryable=True,
                remediation="Check network connectivity to api.cloudflare.com and retry.",
            ) from None
        except httpx2.HTTPError as exc:
            raise CloudflareApiError(
                code="transport_error",
                message=_redact(
                    f"Cloudflare API transport error ({type(exc).__name__})",
                    self._api_token,
                ),
                status_code=None,
                retryable=True,
                remediation="Check network/TLS connectivity to api.cloudflare.com.",
            ) from None

        try:
            payload = json.loads(bytes(buf).decode("utf-8"))
        except (UnicodeError, ValueError):
            raise CloudflareApiError(
                code="invalid_json",
                message=f"Cloudflare API returned non-JSON response ({method} {path})",
                status_code=status_code,
                retryable=status_code >= 500 or status_code == 429,
                remediation=_default_remediation(status_code),
            ) from None

        if not isinstance(payload, dict):
            raise CloudflareApiError(
                code="invalid_envelope",
                message="Cloudflare API response was not a JSON object",
                status_code=status_code,
                retryable=status_code >= 500,
            )

        success = payload.get("success")
        errors = payload.get("errors")
        if status_code >= 400 or success is not True:
            first_code: int | str | None = None
            first_msg = f"Cloudflare API request failed ({method} {path})"
            if isinstance(errors, list) and errors:
                first = errors[0]
                if isinstance(first, dict):
                    first_code = first.get("code")
                    if isinstance(first.get("message"), str) and first["message"]:
                        first_msg = first["message"]
            safe_msg = _redact(first_msg, self._api_token)
            retryable = status_code == 429 or status_code >= 500
            raise CloudflareApiError(
                code=first_code,
                message=safe_msg,
                status_code=status_code,
                retryable=retryable,
                remediation=_default_remediation(status_code),
            )

        return payload

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> Any:
        payload = await self._request_envelope(
            method, path, params=params, json_body=json_body
        )
        return payload.get("result")

    async def _request_paginated(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        max_pages: int = 20,
        per_page: int = 100,
    ) -> list[dict[str, Any]]:
        if (
            isinstance(max_pages, bool)
            or not isinstance(max_pages, int)
            or max_pages <= 0
        ):
            raise ValueError("max_pages must be a positive integer")
        if isinstance(per_page, bool) or not isinstance(per_page, int) or per_page <= 0:
            raise ValueError("per_page must be a positive integer")
        items: list[dict[str, Any]] = []
        base_params = dict(params) if params else {}
        for page in range(1, max_pages + 1):
            page_params = {**base_params, "page": page, "per_page": per_page}
            payload = await self._request_envelope("GET", path, params=page_params)
            result = payload.get("result")
            if not isinstance(result, list):
                break
            page_items = [item for item in result if isinstance(item, dict)]
            items.extend(page_items)
            result_info = payload.get("result_info")
            if not isinstance(result_info, dict):
                break
            raw_total_pages = result_info.get("total_pages")
            if isinstance(raw_total_pages, int) and not isinstance(
                raw_total_pages, bool
            ):
                if page >= raw_total_pages:
                    break
                continue
            raw_per_page = result_info.get("per_page")
            effective_per_page = (
                raw_per_page
                if isinstance(raw_per_page, int)
                and not isinstance(raw_per_page, bool)
                and raw_per_page > 0
                else per_page
            )
            raw_total_count = result_info.get("total_count")
            if (
                isinstance(raw_total_count, int)
                and not isinstance(raw_total_count, bool)
                and raw_total_count >= 0
            ):
                if len(items) >= raw_total_count or not page_items:
                    break
                continue
            raw_count = result_info.get("count")
            if (
                isinstance(raw_count, int)
                and not isinstance(raw_count, bool)
                and raw_count < effective_per_page
            ):
                break
            if len(result) < effective_per_page or not result:
                break
        return items

    async def preflight(
        self,
        *,
        hostname_base: str,
        account_id: str | None = None,
        zone_id: str | None = None,
        cloudflared_path: Path | None = None,
    ) -> PreflightResult:
        """Read-only N2.2 preflight checks. Never mutates resources or enrolls paid plans."""
        normalized_host = _normalize_hostname(hostname_base)
        remediations: list[str] = []
        missing_permissions: list[str] = []

        # 1. Verify token
        token_result = await self._request("GET", "/user/tokens/verify")
        token_status = (
            str(token_result.get("status", "unknown"))
            if isinstance(token_result, dict)
            else "unknown"
        )
        if token_status.lower() != "active":
            raise CloudflareApiError(
                code="token_inactive",
                message=f"Cloudflare API token status is '{token_status}', expected 'active'",
                status_code=401,
                retryable=False,
                remediation="Create or activate a scoped Cloudflare API token.",
            )

        # 2. Verify or select account
        resolved_account_id: str
        resolved_account_name: str | None = None
        if account_id is not None:
            if not _SAFE_ID_RE.fullmatch(account_id):
                raise ValueError("Invalid account_id format")
            acct = await self._request("GET", f"/accounts/{account_id}")
            if not isinstance(acct, dict) or not acct.get("id"):
                raise CloudflareApiError(
                    code="account_not_found",
                    message=f"Cloudflare account '{account_id}' could not be verified",
                    status_code=404,
                    retryable=False,
                    remediation="Verify the account ID and token scope.",
                )
            resolved_account_id = str(acct["id"])
            resolved_account_name = (
                str(acct["name"]) if acct.get("name") is not None else None
            )
        else:
            accounts = await self._request_paginated("/accounts")
            if not accounts:
                raise CloudflareApiError(
                    code="no_accounts",
                    message="No Cloudflare accounts are accessible with this API token",
                    status_code=403,
                    retryable=False,
                    remediation="Grant Account Settings:Read (or specify --account-id with a scoped token).",
                )
            if len(accounts) > 1:
                choices = ", ".join(
                    f"{a.get('name', 'unnamed')} ({a.get('id', '?')})"
                    for a in accounts[:10]
                    if isinstance(a, dict)
                )
                raise CloudflareApiError(
                    code="multiple_accounts",
                    message=(
                        f"Multiple Cloudflare accounts ({len(accounts)}) are accessible; "
                        "explicit account selection is required"
                    ),
                    status_code=None,
                    retryable=False,
                    remediation=f"Specify account_id explicitly. Available accounts: {choices}",
                )
            only = accounts[0]
            resolved_account_id = str(only["id"])
            resolved_account_name = (
                str(only["name"]) if only.get("name") is not None else None
            )

        # 3. Verify or resolve zone matching hostname_base suffix
        resolved_zone_id: str
        resolved_zone_name: str
        if zone_id is not None:
            if not _SAFE_ID_RE.fullmatch(zone_id):
                raise ValueError("Invalid zone_id format")
            zone = await self._request("GET", f"/zones/{zone_id}")
            if not isinstance(zone, dict) or not zone.get("name"):
                raise CloudflareApiError(
                    code="zone_not_found",
                    message=f"Cloudflare zone '{zone_id}' could not be verified",
                    status_code=404,
                    retryable=False,
                    remediation="Verify the zone ID and Zone:Read permission.",
                )
            zname = _normalize_hostname(str(zone["name"]))
            if normalized_host != zname and not normalized_host.endswith(f".{zname}"):
                raise CloudflareApiError(
                    code="zone_hostname_mismatch",
                    message=f"Hostname '{normalized_host}' is not within zone '{zname}'",
                    status_code=None,
                    retryable=False,
                    remediation=f"Use a hostname under '{zname}' or select the matching zone.",
                )
            resolved_zone_id = str(zone["id"])
            resolved_zone_name = zname
        else:
            matched_zone: dict[str, Any] | None = None
            labels = normalized_host.split(".")
            for idx in range(0, max(1, len(labels) - 1)):
                candidate = ".".join(labels[idx:])
                if "." not in candidate:
                    break
                zones = await self._request_paginated(
                    "/zones",
                    params={"name": candidate, "account.id": resolved_account_id},
                )
                for z in zones:
                    if not z.get("name"):
                        continue
                    zname = _normalize_hostname(str(z["name"]))
                    if normalized_host == zname or normalized_host.endswith(
                        f".{zname}"
                    ):
                        matched_zone = z
                        break
                if matched_zone is not None:
                    break
            if matched_zone is None:
                raise CloudflareApiError(
                    code="zone_not_found",
                    message=f"No Cloudflare zone matching '{normalized_host}' was found",
                    status_code=404,
                    retryable=False,
                    remediation="Ensure the DNS zone exists in this Cloudflare account and the token has Zone:Read.",
                )
            resolved_zone_id = str(matched_zone["id"])
            resolved_zone_name = _normalize_hostname(str(matched_zone["name"]))

        # 4. Read Access organization (strictly GET; NEVER auto-enrolls Zero Trust!)
        team_domain: str | None = None
        entitlement_status = "ready"
        try:
            org = await self._request(
                "GET", f"/accounts/{resolved_account_id}/access/organizations"
            )
            auth_domain = org.get("auth_domain") if isinstance(org, dict) else None
            if isinstance(auth_domain, str) and auth_domain.strip():
                team_domain = _normalize_team_domain(auth_domain)
                entitlement_status = "ready"
            else:
                entitlement_status = "access_org_not_configured"
                remediations.append(
                    "Configure a Cloudflare Zero Trust team (Free plan) in the Cloudflare "
                    "dashboard before enabling native MCP exposure; Actions Runtime will not "
                    "auto-enroll paid plans."
                )
        except CloudflareApiError as exc:
            if exc.status_code == 403:
                entitlement_status = "permission_denied"
                missing_permissions.append(
                    "Account:Access: Organizations, Identity Providers, and Groups:Read"
                )
                remediations.append(
                    "Grant 'Access: Organizations, Identity Providers, and Groups:Read' to the API token."
                )
            elif exc.status_code == 404:
                entitlement_status = "access_org_not_configured"
                remediations.append(
                    "No Cloudflare Zero Trust organization exists on this account. Create a "
                    "Zero Trust Free team manually in the Cloudflare dashboard (never auto-enrolled)."
                )
            else:
                raise

        # 5. Inspect permission groups (best-effort GET) + non-mutating capability probes
        permission_groups: list[str] = []
        try:
            groups = await self._request("GET", "/user/tokens/permission_groups")
            if isinstance(groups, list):
                for group in groups:
                    if isinstance(group, dict) and isinstance(group.get("name"), str):
                        permission_groups.append(group["name"])
        except CloudflareApiError as exc:
            if exc.status_code not in (403, 404) and exc.code != "response_too_large":
                raise

        probes = (
            (
                f"/accounts/{resolved_account_id}/cfd_tunnel",
                {"per_page": 1, "is_deleted": "false"},
                "Account:Cloudflare Tunnel:Edit",
            ),
            (
                f"/accounts/{resolved_account_id}/access/apps",
                {"per_page": 1},
                "Account:Access: Apps and Policies:Edit",
            ),
            (
                f"/accounts/{resolved_account_id}/access/policies",
                {"per_page": 1},
                "Account:Access: Apps and Policies:Edit",
            ),
            (
                f"/zones/{resolved_zone_id}/dns_records",
                {"per_page": 1},
                "Zone:DNS:Edit",
            ),
        )
        for probe_path, probe_params, perm_name in probes:
            try:
                await self._request("GET", probe_path, params=probe_params)
            except CloudflareApiError as exc:
                if exc.status_code == 403:
                    if perm_name not in missing_permissions:
                        missing_permissions.append(perm_name)
                        remediations.append(
                            f"Grant '{perm_name}' permission to your Cloudflare API token."
                        )
                elif exc.status_code == 404:
                    # Access endpoints can 404 if Zero Trust org is not configured yet.
                    continue
                else:
                    raise

        # 6. Passive local cloudflared check
        cloudflared_status = detect_cloudflared(cloudflared_path)
        if not cloudflared_status.supported and cloudflared_status.remediation:
            remediations.append(cloudflared_status.remediation)

        ok = (
            entitlement_status == "ready"
            and not missing_permissions
            and cloudflared_status.supported
        )
        return PreflightResult(
            ok=ok,
            token_status=token_status,
            account_id=resolved_account_id,
            account_name=resolved_account_name,
            zone_id=resolved_zone_id,
            zone_name=resolved_zone_name,
            team_domain=team_domain,
            entitlement_status=entitlement_status,
            missing_permissions=tuple(missing_permissions),
            cloudflared_status=cloudflared_status,
            remediation=tuple(remediations),
            permission_groups=tuple(permission_groups),
        )

    async def inspect_tunnel(
        self,
        account_id: str,
        name_or_id: str,
        *,
        hostname: str | None = None,
        fetch_token: bool = False,
    ) -> TunnelInspection:
        """Inspect an existing tunnel by UUID or exact name for safe adoption."""
        if not _SAFE_ID_RE.fullmatch(account_id):
            raise ValueError("Invalid account_id format")
        if not isinstance(name_or_id, str) or not name_or_id.strip():
            raise ValueError("Tunnel name or ID must be a non-empty string")
        target = name_or_id.strip()
        target_host = _normalize_hostname(hostname) if hostname is not None else None

        tunnel_obj: dict[str, Any]
        if _UUID_RE.fullmatch(target):
            res = await self._request(
                "GET", f"/accounts/{account_id}/cfd_tunnel/{target}"
            )
            if not isinstance(res, dict) or not res.get("id") or res.get("deleted_at"):
                raise CloudflareApiError(
                    code="tunnel_not_found",
                    message=f"Cloudflare tunnel '{target}' was not found",
                    status_code=404,
                    retryable=False,
                    remediation="Verify the tunnel UUID exists and has not been deleted.",
                )
            tunnel_obj = res
        else:
            res_list = await self._request(
                "GET",
                f"/accounts/{account_id}/cfd_tunnel",
                params={"name": target, "is_deleted": "false"},
            )
            matches = [
                item
                for item in (res_list if isinstance(res_list, list) else [])
                if isinstance(item, dict)
                and item.get("name") == target
                and not item.get("deleted_at")
            ]
            if not matches:
                raise CloudflareApiError(
                    code="tunnel_not_found",
                    message=f"Cloudflare tunnel named '{target}' was not found",
                    status_code=404,
                    retryable=False,
                    remediation="Verify the tunnel name or pass its tunnel UUID.",
                )
            if len(matches) > 1:
                raise CloudflareApiError(
                    code="ambiguous_tunnel",
                    message=f"Multiple active Cloudflare tunnels matched '{target}'",
                    status_code=None,
                    retryable=False,
                    remediation="Specify the tunnel UUID instead of its name.",
                )
            tunnel_obj = matches[0]

        tunnel_id = str(tunnel_obj["id"])
        tunnel_name = str(tunnel_obj.get("name") or target)
        config_src = str(tunnel_obj.get("config_src") or "local").lower()
        if config_src != "cloudflare":
            raise CloudflareApiError(
                code="local_managed_tunnel",
                message=(
                    f"Tunnel '{tunnel_name}' ({tunnel_id}) has config_src='{config_src}', "
                    "not 'cloudflare'"
                ),
                status_code=None,
                retryable=False,
                remediation=(
                    "Remote ingress reconciliation requires a remotely-managed tunnel "
                    "(config_src='cloudflare'). Migrate the tunnel in Cloudflare Zero Trust "
                    "or provision a dedicated tunnel instead."
                ),
            )

        cfg_res = await self._request(
            "GET", f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations"
        )
        raw_config: dict[str, Any] = {}
        if isinstance(cfg_res, dict) and isinstance(cfg_res.get("config"), dict):
            raw_config = dict(cfg_res["config"])
        ingress_list = raw_config.get("ingress")
        ingress_rules: tuple[dict[str, Any], ...] = tuple(
            dict(rule)
            for rule in (ingress_list if isinstance(ingress_list, list) else [])
            if isinstance(rule, dict)
        )

        hostname_conflict = False
        conflicting_rule: dict[str, Any] | None = None
        if target_host is not None:
            for rule in ingress_rules:
                rule_host = rule.get("hostname")
                if (
                    isinstance(rule_host, str)
                    and rule_host.strip().rstrip(".").lower() == target_host
                ):
                    hostname_conflict = True
                    conflicting_rule = dict(rule)
                    break

        connector_token: str | None = None
        if fetch_token:
            token_res = await self._request(
                "GET", f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/token"
            )
            if not isinstance(token_res, str) or not token_res.strip():
                raise CloudflareApiError(
                    code="missing_tunnel_token",
                    message="Cloudflare did not return a connector token for the tunnel",
                    status_code=None,
                    retryable=False,
                    remediation="Ensure the API token has Account:Cloudflare Tunnel:Edit permission.",
                )
            connector_token = token_res.strip()

        return TunnelInspection(
            tunnel_id=tunnel_id,
            name=tunnel_name,
            config_src=config_src,
            status=(
                str(tunnel_obj["status"])
                if tunnel_obj.get("status") is not None
                else None
            ),
            ingress=ingress_rules,
            raw_config=raw_config,
            hostname_conflict=hostname_conflict,
            conflicting_rule=conflicting_rule,
            connector_token=connector_token,
        )


def _is_catchall_rule(rule: dict[str, Any]) -> bool:
    return not rule.get("hostname") and not rule.get("path")


_LOOP_TUNNEL_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, asyncio.Lock]
] = weakref.WeakKeyDictionary()


def _get_loop_tunnel_lock(tunnel_id: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = _LOOP_TUNNEL_LOCKS.setdefault(loop, {})
    lock = locks.get(tunnel_id)
    if lock is None:
        lock = asyncio.Lock()
        locks[tunnel_id] = lock
    return lock


def _extract_policy_ids(raw_policies: Any) -> list[str]:
    if not isinstance(raw_policies, list):
        return []
    ids: list[str] = []
    for pol in raw_policies:
        if isinstance(pol, dict):
            pid = pol.get("id")
            if isinstance(pid, str) and pid:
                ids.append(pid)
        elif isinstance(pol, str) and pol:
            ids.append(pol)
    return ids


def _verify_unrelated_rules_preserved(
    expected_unrelated: list[dict[str, Any]],
    observed_ingress: list[dict[str, Any]],
) -> None:
    remaining = list(observed_ingress)
    for rule in expected_unrelated:
        try:
            idx = remaining.index(rule)
        except ValueError:
            raise CloudflareApiError(
                code="ingress_readback_mismatch",
                message=(
                    "Post-PUT tunnel configuration readback failed to preserve "
                    "pre-existing unrelated ingress rules verbatim"
                ),
                status_code=409,
                retryable=False,
                remediation=(
                    "Inspect the Cloudflare tunnel ingress configuration immediately "
                    "for concurrent modifications before retrying."
                ),
            ) from None
        remaining.pop(idx)


class CloudflareControlPlane:
    """Production ``ControlPlane`` backed by Cloudflare REST API v4.

    Supports both dedicated tunnels (``adopted_tunnel_id=None``) and safe
    existing-tunnel adoption (``adopted_tunnel_id=<uuid>``, where the tunnel
    is strictly borrowed/unowned and never deleted or disconnected on teardown).
    """

    def __init__(
        self,
        client: CloudflareApiClient,
        *,
        account_id: str,
        zone_id: str,
        profile: str,
        hostname: str,
        listen_port: int,
        approved_email: str,
        listen_host: str = "127.0.0.1",
        allowed_redirect_uris: Sequence[str] = (),
        allow_any_on_loopback: bool = False,
        app_domain_include_path: bool = False,
        adopted_tunnel_id: str | None = None,
        fetch_token: bool = True,
        disconnect_poll_timeout: float = 5.0,
        disconnect_poll_interval: float = 0.2,
        binding: str | None = None,
        on_forget_connector: Callable[[], None] | None = None,
    ) -> None:
        if not _SAFE_ID_RE.fullmatch(account_id):
            raise ValueError("Invalid account_id")
        if not _SAFE_ID_RE.fullmatch(zone_id):
            raise ValueError("Invalid zone_id")
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", profile):
            raise ValueError("Invalid profile name")
        if (
            isinstance(listen_port, bool)
            or not isinstance(listen_port, int)
            or not 1 <= listen_port <= 65535
        ):
            raise ValueError("Invalid listen_port")
        if not isinstance(approved_email, str) or "@" not in approved_email:
            raise ValueError("approved_email must be a valid email address")
        if adopted_tunnel_id is not None and not _SAFE_ID_RE.fullmatch(
            adopted_tunnel_id
        ):
            raise ValueError("Invalid adopted_tunnel_id")
        if (
            isinstance(disconnect_poll_timeout, bool)
            or not isinstance(disconnect_poll_timeout, (int, float))
            or not math.isfinite(disconnect_poll_timeout)
            or disconnect_poll_timeout < 0.0
        ):
            raise ValueError(
                "disconnect_poll_timeout must be a non-negative finite number"
            )
        if (
            isinstance(disconnect_poll_interval, bool)
            or not isinstance(disconnect_poll_interval, (int, float))
            or not math.isfinite(disconnect_poll_interval)
            or disconnect_poll_interval <= 0.0
        ):
            raise ValueError(
                "disconnect_poll_interval must be a positive finite number"
            )

        self.client = client
        self.account_id = account_id
        self.zone_id = zone_id
        self.profile = profile
        self.hostname = _normalize_hostname(hostname)
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.approved_email = approved_email.strip()
        self.allowed_redirect_uris = tuple(allowed_redirect_uris)
        self.allow_any_on_loopback = bool(allow_any_on_loopback)
        self.app_domain_include_path = bool(app_domain_include_path)
        self.adopted_tunnel_id = adopted_tunnel_id
        self.fetch_token = bool(fetch_token)
        self._disconnect_poll_timeout = float(disconnect_poll_timeout)
        self._disconnect_poll_interval = float(disconnect_poll_interval)
        self._on_forget_connector = on_forget_connector

        self.tunnel_id: str | None = adopted_tunnel_id
        self.policy_id: str | None = None
        self.application_id: str | None = None
        self.application_aud: str | None = None
        self.dns_record_id: str | None = None
        self.connector_token: str | None = None

        self._binding: str | None = None
        if binding is not None:
            self.set_binding(binding)
        self._verified_intents: dict[tuple[str, str], str] = {}
        self._tunnel_secret_invalidated: dict[str, bool] = {}
        self._tunnel_connector_forgotten: dict[str, bool] = {}
        self._app_tokens_revoked: dict[str, bool] = {}

    def __repr__(self) -> str:
        return (
            f"CloudflareControlPlane(profile={self.profile!r}, "
            f"hostname={self.hostname!r}, adopted={self.adopted_tunnel_id is not None})"
        )

    @property
    def borrowed_roles(self) -> frozenset[str]:
        return (
            frozenset({"tunnel"}) if self.adopted_tunnel_id is not None else frozenset()
        )

    @property
    def expected_service(self) -> str:
        return f"http://{self.listen_host}:{self.listen_port}"

    @property
    def expected_app_domain(self) -> str:
        if self.app_domain_include_path:
            return f"{self.hostname}/mcp"
        return self.hostname

    def _resource_name(self, intent: str) -> str:
        return f"actions-mcp-{self.profile}-{intent[:8]}"

    def _expected_ingress_rule(self) -> dict[str, str]:
        return {
            "hostname": self.hostname,
            "path": "^/mcp$",
            "service": self.expected_service,
        }

    def _ingress_remote_id(self, tunnel_id: str, intent: str) -> str:
        return f"ingress-{tunnel_id}-{intent[:8]}"

    def _parse_ingress_remote_id(self, remote_id: str) -> tuple[str, str] | None:
        if not remote_id.startswith("ingress-"):
            return None
        body = remote_id[len("ingress-") :]
        if "-" not in body:
            return None
        tunnel_part, intent8 = body.rsplit("-", 1)
        if not tunnel_part or not re.fullmatch(r"[0-9a-f]{8}", intent8):
            return None
        return tunnel_part, intent8

    def _dns_comment(self, intent: str, binding: str) -> str:
        return f"actions-runtime:{intent}:{binding[:16]}"

    def _effective_binding(self) -> str:
        return self._binding or ""

    def set_binding(self, binding: str) -> None:
        """Optionally pre-bind the expected 64-hex profile binding for recovery."""
        if not re.fullmatch(r"[a-f0-9]{64}", binding):
            raise ValueError("binding must be a 64-character lowercase hex string")
        self._binding = binding

    @asynccontextmanager
    async def _tunnel_config_lock(self, tunnel_id: str) -> AsyncIterator[None]:
        if self.adopted_tunnel_id is None:
            yield
            return
        async with _get_loop_tunnel_lock(tunnel_id):
            with timed_acquire_mutex(
                f"exposure-tunnel-{tunnel_id}",
                timeout=10,
                raise_error_on_timeout=True,
                base_dir=_actions_home(create=True),
            ):
                yield

    async def _resolve_tunnel_id_for_ingress(self) -> str | None:
        if self.tunnel_id is not None:
            return self.tunnel_id
        if self.adopted_tunnel_id is not None:
            self.tunnel_id = self.adopted_tunnel_id
            return self.tunnel_id
        tunnels = await self.client._request_paginated(
            f"/accounts/{self.account_id}/cfd_tunnel",
            params={"is_deleted": "false"},
        )
        prefix = f"actions-mcp-{self.profile}-"
        candidates = []
        for t in tunnels:
            if t.get("deleted_at"):
                continue
            name = str(t.get("name") or "")
            raw_meta = t.get("metadata")
            meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            if name.startswith(prefix):
                if self._binding and meta.get("actions_runtime_binding"):
                    if meta["actions_runtime_binding"] != self._binding:
                        continue
                candidates.append(t)
        if len(candidates) == 1 and candidates[0].get("id"):
            self.tunnel_id = str(candidates[0]["id"])
            return self.tunnel_id
        return None

    # ---- ControlPlane.find ----

    async def find(self, role: str, intent: str) -> tuple[Resource, ...]:
        if role == "tunnel":
            return await self._find_tunnel(intent)
        if role == "policy":
            return await self._find_policy(intent)
        if role == "application":
            return await self._find_application(intent)
        if role == "ingress":
            return await self._find_ingress(intent)
        if role == "dns":
            return await self._find_dns(intent)
        raise ValueError(f"Unknown exposure role: {role}")

    async def _find_tunnel(self, intent: str) -> tuple[Resource, ...]:
        if self.adopted_tunnel_id is not None:
            try:
                res = await self.client._request(
                    "GET",
                    f"/accounts/{self.account_id}/cfd_tunnel/{self.adopted_tunnel_id}",
                )
            except CloudflareApiError as exc:
                if exc.status_code == 404:
                    return ()
                raise
            if not isinstance(res, dict) or res.get("deleted_at"):
                return ()
            if str(res.get("config_src") or "local").lower() != "cloudflare":
                return (
                    Resource(
                        role="tunnel",
                        intent=intent,
                        remote_id=str(res["id"]),
                        binding="drifted-config-src",
                        owned=False,
                    ),
                )
            tid = str(res["id"])
            self.tunnel_id = tid
            self._verified_intents[("tunnel", tid)] = intent
            return (
                Resource(
                    role="tunnel",
                    intent=intent,
                    remote_id=tid,
                    binding=self._effective_binding(),
                    owned=False,
                ),
            )

        expected_name = self._resource_name(intent)
        results = await self.client._request(
            "GET",
            f"/accounts/{self.account_id}/cfd_tunnel",
            params={"name": expected_name, "is_deleted": "false"},
        )
        hits: list[Resource] = []
        if isinstance(results, list):
            for obj in results:
                if not isinstance(obj, dict) or obj.get("deleted_at"):
                    continue
                if obj.get("name") != expected_name:
                    continue
                resource = self._tunnel_to_resource(obj, expected_intent=intent)
                if resource is not None:
                    hits.append(resource)
        if len(hits) == 1:
            self.tunnel_id = hits[0].remote_id
            self._verified_intents[("tunnel", hits[0].remote_id)] = hits[0].intent
        return tuple(hits)

    def _tunnel_to_resource(
        self, obj: dict[str, Any], *, expected_intent: str | None
    ) -> Resource | None:
        tid = str(obj.get("id") or "")
        if not tid:
            return None
        raw_meta = obj.get("metadata")
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        config_src = str(obj.get("config_src") or "local").lower()

        observed_intent = meta.get("actions_runtime_intent")
        if not isinstance(observed_intent, str):
            observed_intent = (
                expected_intent or self._verified_intents.get(("tunnel", tid)) or ""
            )

        observed_binding = meta.get("actions_runtime_binding")
        if not isinstance(observed_binding, str):
            observed_binding = self._effective_binding()
        if config_src != "cloudflare":
            observed_binding = "drifted-config-src"
        if isinstance(observed_intent, str) and expected_intent is not None:
            if observed_intent != expected_intent:
                return Resource(
                    role="tunnel",
                    intent=observed_intent,
                    remote_id=tid,
                    binding=observed_binding,
                    owned=True,
                )
        if (
            self._binding is None
            and isinstance(observed_binding, str)
            and re.fullmatch(r"[a-f0-9]{64}", observed_binding)
        ):
            self._binding = observed_binding
        return Resource(
            role="tunnel",
            intent=observed_intent,
            remote_id=tid,
            binding=observed_binding,
            owned=True,
        )

    async def _find_policy(self, intent: str) -> tuple[Resource, ...]:
        expected_name = self._resource_name(intent)
        results = await self.client._request_paginated(
            f"/accounts/{self.account_id}/access/policies"
        )
        hits: list[Resource] = []
        for obj in results:
            if obj.get("name") != expected_name:
                continue
            resource = self._policy_to_resource(obj, expected_intent=intent)
            if resource is not None:
                hits.append(resource)
        if len(hits) == 1:
            self.policy_id = hits[0].remote_id
            self._verified_intents[("policy", hits[0].remote_id)] = hits[0].intent
        return tuple(hits)

    def _policy_to_resource(
        self, obj: dict[str, Any], *, expected_intent: str | None
    ) -> Resource | None:
        pid = str(obj.get("id") or "")
        if not pid:
            return None
        name = str(obj.get("name") or "")
        resolved_intent = (
            expected_intent or self._verified_intents.get(("policy", pid)) or ""
        )
        expected_name = self._resource_name(resolved_intent) if resolved_intent else ""
        decision = obj.get("decision")
        include = obj.get("include")
        expected_include = [{"email": {"email": self.approved_email}}]
        drifted = (
            (bool(expected_name) and name != expected_name)
            or decision != "allow"
            or include != expected_include
        )
        binding = "drifted-policy" if drifted else self._effective_binding()
        return Resource(
            role="policy",
            intent=resolved_intent,
            remote_id=pid,
            binding=binding,
            owned=True,
        )

    async def _find_application(self, intent: str) -> tuple[Resource, ...]:
        expected_name = self._resource_name(intent)
        results = await self.client._request_paginated(
            f"/accounts/{self.account_id}/access/apps"
        )
        hits: list[Resource] = []
        for obj in results:
            if obj.get("name") != expected_name:
                continue
            resource = self._app_to_resource(obj, expected_intent=intent)
            if resource is not None:
                hits.append(resource)
        if len(hits) == 1:
            self.application_id = hits[0].remote_id
            self._verified_intents[("application", hits[0].remote_id)] = hits[0].intent
        return tuple(hits)

    def _app_to_resource(
        self, obj: dict[str, Any], *, expected_intent: str | None
    ) -> Resource | None:
        aid = str(obj.get("id") or "")
        if not aid:
            return None
        if isinstance(obj.get("aud"), str) and obj["aud"]:
            self.application_aud = obj["aud"]
        name = str(obj.get("name") or "")
        resolved_intent = (
            expected_intent or self._verified_intents.get(("application", aid)) or ""
        )
        expected_name = self._resource_name(resolved_intent) if resolved_intent else ""
        oauth_cfg = obj.get("oauth_configuration")
        dcr_cfg = (
            oauth_cfg.get("dynamic_client_registration")
            if isinstance(oauth_cfg, dict)
            else None
        )
        raw_localhost = (
            dcr_cfg.get("allow_any_on_localhost", False)
            if isinstance(dcr_cfg, dict)
            else None
        )
        raw_loopback = (
            dcr_cfg.get("allow_any_on_loopback", False)
            if isinstance(dcr_cfg, dict)
            else None
        )
        raw_allowed_uris = (
            dcr_cfg.get("allowed_uris") if isinstance(dcr_cfg, dict) else None
        )
        uris_ok = (raw_allowed_uris is None and not self.allowed_redirect_uris) or (
            isinstance(raw_allowed_uris, list)
            and raw_allowed_uris == list(self.allowed_redirect_uris)
        )
        oauth_ok = (
            isinstance(oauth_cfg, dict)
            and oauth_cfg.get("enabled") is True
            and isinstance(dcr_cfg, dict)
            and dcr_cfg.get("enabled") is True
            and isinstance(raw_localhost, bool)
            and raw_localhost is False
            and isinstance(raw_loopback, bool)
            and raw_loopback is self.allow_any_on_loopback
            and uris_ok
        )
        policies_ok = True
        if self.policy_id is not None and "policies" in obj:
            policies_ok = self.policy_id in _extract_policy_ids(obj.get("policies"))
        drifted = (
            (bool(expected_name) and name != expected_name)
            or obj.get("type") != "self_hosted"
            or obj.get("domain") != self.expected_app_domain
            or not oauth_ok
            or not policies_ok
        )
        binding = "drifted-application" if drifted else self._effective_binding()
        return Resource(
            role="application",
            intent=resolved_intent,
            remote_id=aid,
            binding=binding,
            owned=True,
        )

    async def _find_ingress(self, intent: str) -> tuple[Resource, ...]:
        tunnel_id = await self._resolve_tunnel_id_for_ingress()
        if tunnel_id is None:
            return ()
        try:
            cfg_res = await self.client._request(
                "GET",
                f"/accounts/{self.account_id}/cfd_tunnel/{tunnel_id}/configurations",
            )
        except CloudflareApiError as exc:
            if exc.status_code == 404:
                return ()
            raise
        raw_cfg_val = cfg_res.get("config") if isinstance(cfg_res, dict) else None
        raw_config: dict[str, Any] = (
            raw_cfg_val if isinstance(raw_cfg_val, dict) else {}
        )
        ingress = raw_config.get("ingress")
        if not isinstance(ingress, list):
            return ()
        matches = [
            rule
            for rule in ingress
            if isinstance(rule, dict)
            and isinstance(rule.get("hostname"), str)
            and rule["hostname"].strip().rstrip(".").lower() == self.hostname
        ]
        if not matches:
            return ()
        remote_id = self._ingress_remote_id(tunnel_id, intent)
        resources: list[Resource] = []
        for idx, rule in enumerate(matches):
            exact = (
                rule.get("path") == "^/mcp$"
                and rule.get("service") == self.expected_service
            )
            rid = remote_id if idx == 0 else f"{remote_id}_{idx}"
            resources.append(
                Resource(
                    role="ingress",
                    intent=intent,
                    remote_id=rid,
                    binding=self._effective_binding() if exact else "drifted-ingress",
                    owned=True,
                )
            )
        if len(resources) == 1:
            self._verified_intents[("ingress", remote_id)] = intent
        return tuple(resources)

    async def _find_dns(self, intent: str) -> tuple[Resource, ...]:
        results = await self.client._request(
            "GET",
            f"/zones/{self.zone_id}/dns_records",
            params={"name": self.hostname},
        )
        hits: list[Resource] = []
        if isinstance(results, list):
            for obj in results:
                if not isinstance(obj, dict):
                    continue
                comment = str(obj.get("comment") or "")
                match = _DNS_COMMENT_RE.fullmatch(comment)
                if not match or match.group(1) != intent:
                    continue
                resource = self._dns_to_resource(obj)
                if resource is not None:
                    hits.append(resource)
        if len(hits) == 1:
            self.dns_record_id = hits[0].remote_id
            self._verified_intents[("dns", hits[0].remote_id)] = hits[0].intent
        return tuple(hits)

    def _dns_to_resource(self, obj: dict[str, Any]) -> Resource | None:
        rid = str(obj.get("id") or "")
        if not rid:
            return None
        comment = str(obj.get("comment") or "")
        match = _DNS_COMMENT_RE.fullmatch(comment)
        if not match:
            return Resource(
                role="dns",
                intent="untagged",
                remote_id=rid,
                binding="drifted-dns",
                owned=False,
            )
        intent_hex, binding16 = match.group(1), match.group(2)
        content = str(obj.get("content") or "")
        if (
            self.tunnel_id is None
            and content.endswith(".cfargotunnel.com")
            and len(content) > len(".cfargotunnel.com")
        ):
            self.tunnel_id = content[: -len(".cfargotunnel.com")]
        expected_content = (
            f"{self.tunnel_id}.cfargotunnel.com" if self.tunnel_id else content
        )
        record_name = str(obj.get("name") or "").strip().rstrip(".").lower()
        expected_binding = self._binding
        drifted = (
            obj.get("type") != "CNAME"
            or obj.get("proxied") is not True
            or record_name != self.hostname
            or not content.endswith(".cfargotunnel.com")
            or content != expected_content
            or (expected_binding is not None and binding16 != expected_binding[:16])
        )
        binding = "drifted-dns" if drifted else self._effective_binding()
        return Resource(
            role="dns",
            intent=intent_hex,
            remote_id=rid,
            binding=binding,
            owned=True,
        )

    # ---- ControlPlane.read ----

    async def read(self, role: str, remote_id: str) -> Resource | None:
        if role == "tunnel":
            try:
                obj = await self.client._request(
                    "GET", f"/accounts/{self.account_id}/cfd_tunnel/{remote_id}"
                )
            except CloudflareApiError as exc:
                if exc.status_code == 404:
                    return None
                raise
            if not isinstance(obj, dict) or obj.get("deleted_at"):
                return None
            if self.adopted_tunnel_id is not None:
                if str(obj.get("id")) != self.adopted_tunnel_id:
                    return None
                tid = str(obj["id"])
                self.tunnel_id = tid
                config_ok = (
                    str(obj.get("config_src") or "local").lower() == "cloudflare"
                )
                return Resource(
                    role="tunnel",
                    intent=self._verified_intents.get(("tunnel", tid), ""),
                    remote_id=tid,
                    binding=self._effective_binding()
                    if config_ok
                    else "drifted-config-src",
                    owned=False,
                )
            res = self._tunnel_to_resource(obj, expected_intent=None)
            if res is not None:
                self.tunnel_id = res.remote_id
            return res

        if role == "policy":
            try:
                obj = await self.client._request(
                    "GET", f"/accounts/{self.account_id}/access/policies/{remote_id}"
                )
            except CloudflareApiError as exc:
                if exc.status_code == 404:
                    return None
                raise
            if not isinstance(obj, dict):
                return None
            res = self._policy_to_resource(obj, expected_intent=None)
            if res is not None:
                self.policy_id = res.remote_id
            return res

        if role == "application":
            try:
                obj = await self.client._request(
                    "GET", f"/accounts/{self.account_id}/access/apps/{remote_id}"
                )
            except CloudflareApiError as exc:
                if exc.status_code == 404:
                    return None
                raise
            if not isinstance(obj, dict):
                return None
            res = self._app_to_resource(obj, expected_intent=None)
            if res is not None:
                self.application_id = res.remote_id
            return res

        if role == "ingress":
            parsed = self._parse_ingress_remote_id(remote_id)
            if parsed is None:
                return None
            tunnel_id, _ = parsed
            self.tunnel_id = self.tunnel_id or tunnel_id
            resolved_intent = self._verified_intents.get(("ingress", remote_id), "")
            if not resolved_intent:
                return None
            hits = await self._find_ingress(resolved_intent)
            for item in hits:
                if item.remote_id == remote_id:
                    return item
            return None

        if role == "dns":
            try:
                obj = await self.client._request(
                    "GET", f"/zones/{self.zone_id}/dns_records/{remote_id}"
                )
            except CloudflareApiError as exc:
                if exc.status_code == 404:
                    return None
                raise
            if not isinstance(obj, dict):
                return None
            res = self._dns_to_resource(obj)
            if res is not None:
                self.dns_record_id = res.remote_id
            return res

        raise ValueError(f"Unknown exposure role: {role}")

    # ---- ControlPlane.create ----

    async def create(self, role: str, intent: str, binding: str) -> Resource:
        self._binding = binding
        if role == "tunnel":
            return await self._create_tunnel(intent, binding)
        if role == "policy":
            return await self._create_policy(intent, binding)
        if role == "application":
            return await self._create_application(intent, binding)
        if role == "ingress":
            return await self._create_ingress(intent, binding)
        if role == "dns":
            return await self._create_dns(intent, binding)
        raise ValueError(f"Unknown exposure role: {role}")

    async def _create_tunnel(self, intent: str, binding: str) -> Resource:
        if self.adopted_tunnel_id is not None:
            inspection = await self.client.inspect_tunnel(
                self.account_id,
                self.adopted_tunnel_id,
                hostname=self.hostname,
                fetch_token=self.fetch_token,
            )
            if inspection.hostname_conflict:
                rule = inspection.conflicting_rule or {}
                if not (
                    rule.get("path") == "^/mcp$"
                    and rule.get("service") == self.expected_service
                ):
                    raise CloudflareApiError(
                        code="ingress_hostname_conflict",
                        message=(
                            f"Refusing to adopt tunnel '{inspection.name}': hostname "
                            f"'{self.hostname}' is already routed to another service"
                        ),
                        status_code=409,
                        retryable=False,
                        remediation="Choose a dedicated unused hostname for MCP exposure.",
                    )
            self.tunnel_id = inspection.tunnel_id
            self.connector_token = (
                inspection.connector_token if self.fetch_token else None
            )
            self._verified_intents[("tunnel", inspection.tunnel_id)] = intent
            return Resource(
                role="tunnel",
                intent=intent,
                remote_id=inspection.tunnel_id,
                binding=binding,
                owned=False,
            )

        tunnel_secret = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
        payload = {
            "name": self._resource_name(intent),
            "config_src": "cloudflare",
            "tunnel_secret": tunnel_secret,
            "metadata": {
                "actions_runtime_managed": True,
                "actions_runtime_profile": self.profile,
                "actions_runtime_intent": intent,
                "actions_runtime_binding": binding,
            },
        }
        created = await self.client._request(
            "POST", f"/accounts/{self.account_id}/cfd_tunnel", json_body=payload
        )
        if not isinstance(created, dict) or not created.get("id"):
            raise CloudflareApiError(
                code="invalid_tunnel_response",
                message="Cloudflare did not return a tunnel ID",
                status_code=None,
                retryable=False,
            )
        tid = str(created["id"])
        self.tunnel_id = tid
        self._verified_intents[("tunnel", tid)] = intent
        if isinstance(created.get("token"), str) and created["token"].strip():
            self.connector_token = created["token"].strip()
        else:
            tok = await self.client._request(
                "GET", f"/accounts/{self.account_id}/cfd_tunnel/{tid}/token"
            )
            if isinstance(tok, str) and tok.strip():
                self.connector_token = tok.strip()
        return Resource(
            role="tunnel",
            intent=intent,
            remote_id=tid,
            binding=binding,
            owned=True,
        )

    async def _create_policy(self, intent: str, binding: str) -> Resource:
        payload = {
            "name": self._resource_name(intent),
            "decision": "allow",
            "include": [{"email": {"email": self.approved_email}}],
        }
        created = await self.client._request(
            "POST",
            f"/accounts/{self.account_id}/access/policies",
            json_body=payload,
        )
        if not isinstance(created, dict) or not created.get("id"):
            raise CloudflareApiError(
                code="invalid_policy_response",
                message="Cloudflare did not return an Access policy ID",
                status_code=None,
                retryable=False,
            )
        pid = str(created["id"])
        self.policy_id = pid
        self._verified_intents[("policy", pid)] = intent
        return Resource(
            role="policy",
            intent=intent,
            remote_id=pid,
            binding=binding,
            owned=True,
        )

    async def _create_application(self, intent: str, binding: str) -> Resource:
        if not self.policy_id:
            raise RuntimeError("Access policy must be created before application")
        payload = {
            "type": "self_hosted",
            "name": self._resource_name(intent),
            "domain": self.expected_app_domain,
            "policies": [{"id": self.policy_id, "precedence": 1}],
            "oauth_configuration": {
                "enabled": True,
                "dynamic_client_registration": {
                    "enabled": True,
                    "allow_any_on_localhost": False,
                    "allow_any_on_loopback": self.allow_any_on_loopback,
                    "allowed_uris": list(self.allowed_redirect_uris),
                },
            },
        }
        created = await self.client._request(
            "POST",
            f"/accounts/{self.account_id}/access/apps",
            json_body=payload,
        )
        if not isinstance(created, dict) or not created.get("id"):
            raise CloudflareApiError(
                code="invalid_application_response",
                message="Cloudflare did not return an Access application ID",
                status_code=None,
                retryable=False,
            )
        aid = str(created["id"])
        self.application_id = aid
        if isinstance(created.get("aud"), str) and created["aud"]:
            self.application_aud = created["aud"]
        self._verified_intents[("application", aid)] = intent
        return Resource(
            role="application",
            intent=intent,
            remote_id=aid,
            binding=binding,
            owned=True,
        )

    async def _create_ingress(self, intent: str, binding: str) -> Resource:
        tunnel_id = await self._resolve_tunnel_id_for_ingress()
        if not tunnel_id:
            raise RuntimeError("Tunnel must exist before configuring ingress")

        async with self._tunnel_config_lock(tunnel_id):
            # Read-before-write compare
            cfg_res = await self.client._request(
                "GET",
                f"/accounts/{self.account_id}/cfd_tunnel/{tunnel_id}/configurations",
            )
            current_config: dict[str, Any] = {}
            if isinstance(cfg_res, dict) and isinstance(cfg_res.get("config"), dict):
                current_config = dict(cfg_res["config"])
            raw_existing_ingress = current_config.get("ingress")
            existing_ingress = [
                dict(rule)
                for rule in (
                    raw_existing_ingress
                    if isinstance(raw_existing_ingress, list)
                    else []
                )
                if isinstance(rule, dict)
            ]

            expected_rule = self._expected_ingress_rule()
            already_present = False
            for rule in existing_ingress:
                rhost = rule.get("hostname")
                if (
                    isinstance(rhost, str)
                    and rhost.strip().rstrip(".").lower() == self.hostname
                ):
                    if (
                        rule.get("path") == expected_rule["path"]
                        and rule.get("service") == expected_rule["service"]
                    ):
                        already_present = True
                    else:
                        raise CloudflareApiError(
                            code="ingress_hostname_conflict",
                            message=(
                                f"Refusing to overwrite existing ingress rule for "
                                f"'{self.hostname}' on tunnel {tunnel_id}"
                            ),
                            status_code=409,
                            retryable=False,
                            remediation="Choose an unused hostname so existing tunnel routes remain untouched.",
                        )

            pre_existing_unrelated = [
                rule
                for rule in existing_ingress
                if not (
                    isinstance(rule.get("hostname"), str)
                    and rule["hostname"].strip().rstrip(".").lower() == self.hostname
                )
            ]

            if self.adopted_tunnel_id is None:
                new_ingress = [expected_rule, {"service": "http_status:404"}]
            else:
                non_catchall = [r for r in existing_ingress if not _is_catchall_rule(r)]
                catchall = [r for r in existing_ingress if _is_catchall_rule(r)]
                if not catchall:
                    catchall = [{"service": "http_status:404"}]
                if not already_present:
                    non_catchall.append(expected_rule)
                new_ingress = non_catchall + catchall

            updated_config = {**current_config, "ingress": new_ingress}
            await self.client._request(
                "PUT",
                f"/accounts/{self.account_id}/cfd_tunnel/{tunnel_id}/configurations",
                json_body={"config": updated_config},
            )
            if self.adopted_tunnel_id is not None:
                readback_res = await self.client._request(
                    "GET",
                    f"/accounts/{self.account_id}/cfd_tunnel/{tunnel_id}/configurations",
                )
                raw_readback_cfg = (
                    readback_res.get("config")
                    if isinstance(readback_res, dict)
                    else None
                )
                readback_cfg: dict[str, Any] = (
                    raw_readback_cfg if isinstance(raw_readback_cfg, dict) else {}
                )
                raw_readback_ingress = readback_cfg.get("ingress")
                readback_ingress = [
                    dict(rule)
                    for rule in (
                        raw_readback_ingress
                        if isinstance(raw_readback_ingress, list)
                        else []
                    )
                    if isinstance(rule, dict)
                ]
                _verify_unrelated_rules_preserved(
                    pre_existing_unrelated, readback_ingress
                )
        remote_id = self._ingress_remote_id(tunnel_id, intent)
        self._verified_intents[("ingress", remote_id)] = intent
        return Resource(
            role="ingress",
            intent=intent,
            remote_id=remote_id,
            binding=binding,
            owned=True,
        )

    async def _create_dns(self, intent: str, binding: str) -> Resource:
        tunnel_id = await self._resolve_tunnel_id_for_ingress()
        if not tunnel_id:
            raise RuntimeError("Tunnel must exist before creating DNS record")

        comment = self._dns_comment(intent, binding)
        expected_content = f"{tunnel_id}.cfargotunnel.com"

        # Read-before-write conflict check
        existing = await self.client._request(
            "GET",
            f"/zones/{self.zone_id}/dns_records",
            params={"name": self.hostname},
        )
        if isinstance(existing, list):
            for rec in existing:
                if not isinstance(rec, dict):
                    continue
                if rec.get("comment") == comment:
                    rid = str(rec["id"])
                    self.dns_record_id = rid
                    self._verified_intents[("dns", rid)] = intent
                    return Resource(
                        role="dns",
                        intent=intent,
                        remote_id=rid,
                        binding=binding,
                        owned=True,
                    )
                raise CloudflareApiError(
                    code="dns_conflict",
                    message=(
                        f"Refusing to overwrite unrelated DNS record for '{self.hostname}'"
                    ),
                    status_code=409,
                    retryable=False,
                    remediation="Choose a hostname without an existing DNS record.",
                )

        payload = {
            "type": "CNAME",
            "proxied": True,
            "name": self.hostname,
            "content": expected_content,
            "comment": comment,
        }
        created = await self.client._request(
            "POST", f"/zones/{self.zone_id}/dns_records", json_body=payload
        )
        if not isinstance(created, dict) or not created.get("id"):
            raise CloudflareApiError(
                code="invalid_dns_response",
                message="Cloudflare did not return a DNS record ID",
                status_code=None,
                retryable=False,
            )
        rid = str(created["id"])
        self.dns_record_id = rid
        self._verified_intents[("dns", rid)] = intent
        return Resource(
            role="dns",
            intent=intent,
            remote_id=rid,
            binding=binding,
            owned=True,
        )

    # ---- ControlPlane retirement & removal ----

    async def retirement_pending(self, item: Resource, step: str) -> bool:
        if not item.owned:
            raise RuntimeError("Refusing to retire a borrowed/unowned resource")
        if item.role == "tunnel":
            if step == "invalidate-connector":
                return not self._tunnel_secret_invalidated.get(item.remote_id, False)
            if step == "disconnect":
                obj = await self.client._request(
                    "GET",
                    f"/accounts/{self.account_id}/cfd_tunnel/{item.remote_id}",
                )
                if not isinstance(obj, dict):
                    raise RuntimeError("Unable to verify tunnel connection state")
                connections = obj.get("connections")
                if connections is None:
                    return False
                if not isinstance(connections, list):
                    raise RuntimeError("Invalid tunnel connection list from Cloudflare")
                return len(connections) > 0
            if step == "forget-connector":
                return (
                    self.connector_token is not None
                    or not self._tunnel_connector_forgotten.get(item.remote_id, False)
                )
            raise ValueError(f"Unknown tunnel retirement step: {step}")

        if item.role == "application":
            if step == "revoke-app":
                return not self._app_tokens_revoked.get(item.remote_id, False)
            raise ValueError(f"Unknown application retirement step: {step}")

        return False

    async def retire(self, item: Resource, step: str) -> None:
        if not item.owned:
            raise RuntimeError("Refusing to retire a borrowed/unowned resource")
        if item.role == "tunnel":
            if step == "invalidate-connector":
                rotated_secret = base64.b64encode(secrets.token_bytes(32)).decode(
                    "ascii"
                )
                await self.client._request(
                    "PATCH",
                    f"/accounts/{self.account_id}/cfd_tunnel/{item.remote_id}",
                    json_body={"tunnel_secret": rotated_secret},
                )
                self._tunnel_secret_invalidated[item.remote_id] = True
                return
            if step == "disconnect":
                await self.client._request(
                    "DELETE",
                    f"/accounts/{self.account_id}/cfd_tunnel/{item.remote_id}/connections",
                )
                deadline = time.monotonic() + self._disconnect_poll_timeout
                while await self.retirement_pending(item, "disconnect"):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(self._disconnect_poll_interval, remaining))
                return
            if step == "forget-connector":
                self.connector_token = None
                if self._on_forget_connector is not None:
                    self._on_forget_connector()
                self._tunnel_connector_forgotten[item.remote_id] = True
                return
            raise ValueError(f"Unknown tunnel retirement step: {step}")

        if item.role == "application":
            if step == "revoke-app":
                await self.client._request(
                    "POST",
                    f"/accounts/{self.account_id}/access/apps/{item.remote_id}/revoke_tokens",
                    json_body={},
                )
                self._app_tokens_revoked[item.remote_id] = True
                return
            raise ValueError(f"Unknown application retirement step: {step}")

        raise ValueError(f"Unsupported retirement for role {item.role}")

    async def remove(self, item: Resource) -> None:
        if not item.owned:
            raise RuntimeError("Refusing to remove a borrowed/unowned resource")
        if item.role == "dns":
            await self.client._request(
                "DELETE", f"/zones/{self.zone_id}/dns_records/{item.remote_id}"
            )
            return

        if item.role == "ingress":
            parsed = self._parse_ingress_remote_id(item.remote_id)
            tunnel_id = parsed[0] if parsed else self.tunnel_id
            if not tunnel_id:
                raise RuntimeError("Unable to identify tunnel for ingress removal")
            async with self._tunnel_config_lock(tunnel_id):
                cfg_res = await self.client._request(
                    "GET",
                    f"/accounts/{self.account_id}/cfd_tunnel/{tunnel_id}/configurations",
                )
                current_config: dict[str, Any] = {}
                if isinstance(cfg_res, dict) and isinstance(
                    cfg_res.get("config"), dict
                ):
                    current_config = dict(cfg_res["config"])
                raw_existing_ingress = current_config.get("ingress")
                existing_ingress = [
                    dict(rule)
                    for rule in (
                        raw_existing_ingress
                        if isinstance(raw_existing_ingress, list)
                        else []
                    )
                    if isinstance(rule, dict)
                ]
                pre_existing_unrelated = [
                    rule
                    for rule in existing_ingress
                    if not (
                        isinstance(rule.get("hostname"), str)
                        and rule["hostname"].strip().rstrip(".").lower()
                        == self.hostname
                        and rule.get("path") == "^/mcp$"
                        and rule.get("service") == self.expected_service
                    )
                ]
                remaining = list(pre_existing_unrelated)
                if not any(_is_catchall_rule(r) for r in remaining):
                    remaining.append({"service": "http_status:404"})
                updated_config = {**current_config, "ingress": remaining}
                await self.client._request(
                    "PUT",
                    f"/accounts/{self.account_id}/cfd_tunnel/{tunnel_id}/configurations",
                    json_body={"config": updated_config},
                )
                if self.adopted_tunnel_id is not None:
                    readback_res = await self.client._request(
                        "GET",
                        f"/accounts/{self.account_id}/cfd_tunnel/{tunnel_id}/configurations",
                    )
                    raw_readback_cfg = (
                        readback_res.get("config")
                        if isinstance(readback_res, dict)
                        else None
                    )
                    readback_cfg: dict[str, Any] = (
                        raw_readback_cfg if isinstance(raw_readback_cfg, dict) else {}
                    )
                    raw_readback_ingress = readback_cfg.get("ingress")
                    readback_ingress = [
                        dict(rule)
                        for rule in (
                            raw_readback_ingress
                            if isinstance(raw_readback_ingress, list)
                            else []
                        )
                        if isinstance(rule, dict)
                    ]
                    _verify_unrelated_rules_preserved(
                        pre_existing_unrelated, readback_ingress
                    )
            return

        if item.role == "tunnel":
            if self.adopted_tunnel_id is not None:
                raise RuntimeError("Refusing to delete an adopted tunnel")
            await self.client._request(
                "DELETE",
                f"/accounts/{self.account_id}/cfd_tunnel/{item.remote_id}",
            )
            return

        if item.role == "application":
            await self.client._request(
                "DELETE",
                f"/accounts/{self.account_id}/access/apps/{item.remote_id}",
            )
            return

        if item.role == "policy":
            apps = await self.client._request_paginated(
                f"/accounts/{self.account_id}/access/apps"
            )
            for app in apps:
                if item.remote_id in _extract_policy_ids(app.get("policies")):
                    raise CloudflareApiError(
                        code="policy_in_use",
                        message=(
                            f"Refusing to delete Access policy '{item.remote_id}': "
                            f"still referenced by application '{app.get('id')}'"
                        ),
                        status_code=409,
                        retryable=False,
                        remediation="Remove referencing Access applications before deleting the policy.",
                    )
            await self.client._request(
                "DELETE",
                f"/accounts/{self.account_id}/access/policies/{item.remote_id}",
            )
            return

        raise ValueError(f"Unknown exposure role: {item.role}")


# ---- Public Challenge & OAuth Discovery Readiness Probe (N1.4, N2.15) ----


async def _read_bounded_json(
    client: httpx2.AsyncClient,
    url: str,
    *,
    max_bytes: int = _PROBE_MAX_RESPONSE_BYTES,
) -> tuple[int, dict[str, Any] | None, str | None]:
    async with client.stream(
        "GET", url, headers={"Accept": "application/json"}
    ) as response:
        status = response.status_code
        buf = bytearray()
        async for chunk in response.aiter_bytes():
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) > max_bytes:
                return status, None, f"Response from {url} exceeded {max_bytes} bytes"
    if status != 200:
        return status, None, None
    try:
        parsed = json.loads(bytes(buf).decode("utf-8"))
    except (UnicodeError, ValueError):
        return status, None, f"Invalid JSON returned from {url}"
    if not isinstance(parsed, dict):
        return status, None, f"Metadata from {url} was not a JSON object"
    return status, parsed, None


async def probe_public_endpoint(
    hostname: str,
    *,
    verify_discovery: bool = True,
    timeout: float = 10.0,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> DiscoveryProbeResult:
    """Verify unauthenticated rejection on ``/mcp`` and RFC 9728 / RFC 8414 discovery.

    Never sends credentials, never follows redirects, and never probes ``/config``.
    """
    normalized = _normalize_hostname(hostname)
    canonical_endpoint = f"https://{normalized}/mcp"
    errors: list[str] = []

    challenge_status: int | None = None
    www_authenticate: str | None = None
    redirect_location: str | None = None
    unauthenticated_rejected = False

    prm_url: str | None = None
    prm_resource: str | None = None
    as_metadata_url: str | None = None
    as_issuer: str | None = None
    authorization_endpoint: str | None = None
    token_endpoint: str | None = None
    registration_endpoint: str | None = None
    distinct_identities_ok = False

    async with httpx2.AsyncClient(
        verify=True,
        follow_redirects=False,
        timeout=timeout,
        transport=transport,
    ) as client:
        # 1. Unauthenticated POST /mcp probe (never /config!)
        try:
            response = await client.post(
                canonical_endpoint,
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            )
            challenge_status = response.status_code
            www_authenticate = response.headers.get("www-authenticate")
            redirect_location = response.headers.get("location")
            if challenge_status in (401, 403, 302, 303, 307):
                unauthenticated_rejected = True
            elif 200 <= challenge_status < 300:
                errors.append(
                    f"Unauthenticated POST {canonical_endpoint} succeeded with HTTP {challenge_status}"
                )
            else:
                errors.append(
                    f"Unexpected HTTP {challenge_status} from unauthenticated POST {canonical_endpoint}"
                )
        except httpx2.HTTPError as exc:
            errors.append(f"Public challenge probe failed ({type(exc).__name__})")

        # 2. Optional RFC 9728 PRM + RFC 8414 AS metadata verification
        if verify_discovery:
            challenge = www_authenticate or ""
            references = re.findall(
                r'(?:^Bearer\s+|,\s*)resource_metadata\s*=\s*"([^"]+)"',
                challenge,
                flags=re.IGNORECASE,
            )
            prm_candidates: tuple[str, ...] = ()
            if (
                challenge_status != 401
                or not challenge.lower().startswith("bearer ")
                or len(references) != 1
            ):
                errors.append(
                    "OAuth requires a 401 Bearer challenge with resource_metadata"
                )
            else:
                try:
                    advertised = _validate_https_url(references[0], allow_path=True)
                    if urlsplit(advertised).netloc != normalized:
                        raise ValueError
                except ValueError:
                    errors.append(
                        "OAuth metadata URL must match the configured HTTPS origin"
                    )
                else:
                    prm_candidates = (advertised,)
            prm_doc: dict[str, Any] | None = None
            for candidate_url in prm_candidates:
                try:
                    status, doc, err = await _read_bounded_json(client, candidate_url)
                except httpx2.HTTPError as exc:
                    errors.append(
                        f"PRM probe failed at {candidate_url} ({type(exc).__name__})"
                    )
                    break
                if err:
                    errors.append(err)
                    break
                if status == 200 and doc is not None:
                    prm_url = candidate_url
                    prm_doc = doc
                    break
            if prm_doc is None:
                errors.append(
                    "OAuth Protected Resource Metadata (RFC 9728) not found at well-known endpoints"
                )
            else:
                raw_res = prm_doc.get("resource")
                if isinstance(raw_res, str):
                    try:
                        prm_resource = _validate_https_url(raw_res, allow_path=True)
                    except ValueError:
                        errors.append("PRM 'resource' is not a valid HTTPS URL")
                else:
                    errors.append("PRM missing 'resource' field")

                if prm_resource != canonical_endpoint:
                    errors.append(
                        "OAuth resource does not match the configured MCP endpoint"
                    )
                auth_servers = prm_doc.get("authorization_servers")
                if (
                    not isinstance(auth_servers, list)
                    or not auth_servers
                    or not isinstance(auth_servers[0], str)
                ):
                    errors.append("PRM missing non-empty 'authorization_servers' list")
                else:
                    try:
                        as_base = _validate_https_url(auth_servers[0], allow_path=True)
                    except ValueError:
                        errors.append(
                            "PRM authorization_servers[0] is not a valid HTTPS URL"
                        )
                        as_base = None

                    if as_base is not None:
                        parsed_as = urlsplit(as_base)
                        origin = f"{parsed_as.scheme}://{parsed_as.netloc}"
                        path_suffix = parsed_as.path.rstrip("/")
                        as_candidates = [
                            f"{origin}/.well-known/oauth-authorization-server{path_suffix}"
                        ]
                        fallback_as = (
                            f"{as_base}/.well-known/oauth-authorization-server"
                        )
                        if fallback_as not in as_candidates:
                            as_candidates.append(fallback_as)

                        as_doc: dict[str, Any] | None = None
                        for candidate_as in as_candidates:
                            try:
                                status, doc, err = await _read_bounded_json(
                                    client, candidate_as
                                )
                            except httpx2.HTTPError as exc:
                                errors.append(
                                    f"AS metadata probe failed at {candidate_as} ({type(exc).__name__})"
                                )
                                break
                            if err:
                                errors.append(err)
                                break
                            if status == 200 and doc is not None:
                                as_metadata_url = candidate_as
                                as_doc = doc
                                break

                        if as_doc is None:
                            errors.append(
                                "OAuth Authorization Server Metadata (RFC 8414) not found"
                            )
                        else:
                            for field_name in (
                                "issuer",
                                "authorization_endpoint",
                                "token_endpoint",
                            ):
                                raw_val = as_doc.get(field_name)
                                if not isinstance(raw_val, str):
                                    errors.append(f"AS metadata missing '{field_name}'")
                                    continue
                                try:
                                    validated = _validate_https_url(
                                        raw_val, allow_path=True
                                    )
                                except ValueError:
                                    errors.append(
                                        f"AS metadata '{field_name}' is not a valid HTTPS URL"
                                    )
                                    continue
                                if field_name == "issuer":
                                    as_issuer = validated
                                elif field_name == "authorization_endpoint":
                                    authorization_endpoint = validated
                                elif field_name == "token_endpoint":
                                    token_endpoint = validated

                            raw_reg = as_doc.get("registration_endpoint")
                            if isinstance(raw_reg, str) and raw_reg:
                                try:
                                    registration_endpoint = _validate_https_url(
                                        raw_reg, allow_path=True
                                    )
                                except ValueError:
                                    errors.append(
                                        "AS metadata 'registration_endpoint' is not a valid HTTPS URL"
                                    )

                            if (
                                prm_resource is not None
                                and as_issuer is not None
                                and authorization_endpoint is not None
                                and token_endpoint is not None
                            ):
                                if as_issuer != as_base:
                                    errors.append(
                                        "OAuth issuer does not match the advertised authorization server"
                                    )
                                distinct_identities_ok = (
                                    authorization_endpoint != token_endpoint
                                    and as_issuer != canonical_endpoint
                                    and authorization_endpoint != canonical_endpoint
                                    and token_endpoint != canonical_endpoint
                                    and as_issuer != prm_resource
                                )
                                if not distinct_identities_ok:
                                    errors.append(
                                        "OAuth discovery identities are not distinct "
                                        "(canonical endpoint, PRM resource, AS issuer, authorization/token endpoints)"
                                    )

    ok = (
        unauthenticated_rejected
        and not errors
        and (distinct_identities_ok if verify_discovery else True)
    )
    return DiscoveryProbeResult(
        ok=ok,
        canonical_endpoint=canonical_endpoint,
        challenge_status=challenge_status,
        www_authenticate=www_authenticate,
        redirect_location=redirect_location,
        unauthenticated_rejected=unauthenticated_rejected,
        prm_url=prm_url,
        prm_resource=prm_resource,
        as_metadata_url=as_metadata_url,
        as_issuer=as_issuer,
        authorization_endpoint=authorization_endpoint,
        token_endpoint=token_endpoint,
        registration_endpoint=registration_endpoint,
        distinct_identities_ok=distinct_identities_ok,
        errors=tuple(errors),
    )


# ---- Nonsecret Plan Import/Export (N2.1, N2.6) ----


class NonsecretExposurePlan(BaseModel):
    """Nonsecret portable exposure topology descriptor (zero credentials)."""

    model_config = ConfigDict(strict=True, extra="forbid")

    schema_version: Literal[1] = 1
    profile: str = Field(pattern=r"^[a-z][a-z0-9-]{0,47}$")
    account_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    zone_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    team_domain: str
    hostname: str
    tunnel_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    app_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    aud: str = Field(min_length=1, max_length=512)
    policy_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    dns_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")


@dataclass(frozen=True)
class ImportedExposurePlan:
    """Imported nonsecret exposure plan with all external resources marked borrowed."""

    plan: NonsecretExposurePlan
    owned: bool = False
    resource_ownership: dict[str, bool] = field(
        default_factory=lambda: {
            "tunnel": False,
            "policy": False,
            "application": False,
            "ingress": False,
            "dns": False,
        }
    )


def _reject_secret_keys(obj: Any) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            lowered = str(key).lower()
            if any(frag in lowered for frag in _FORBIDDEN_PLAN_KEY_FRAGMENTS):
                raise ValueError(
                    f"Nonsecret exposure plan must not contain secret field {key!r}"
                )
            _reject_secret_keys(value)
    elif isinstance(obj, list):
        for item in obj:
            _reject_secret_keys(item)


def export_nonsecret_plan(
    *,
    profile: str,
    account_id: str,
    zone_id: str,
    team_domain: str,
    hostname: str,
    tunnel_id: str,
    app_id: str,
    aud: str,
    policy_id: str,
    dns_id: str,
) -> str:
    """Serialize a validated nonsecret exposure plan to canonical JSON."""
    plan = NonsecretExposurePlan(
        profile=profile,
        account_id=account_id,
        zone_id=zone_id,
        team_domain=_normalize_team_domain(team_domain),
        hostname=_normalize_hostname(hostname),
        tunnel_id=tunnel_id,
        app_id=app_id,
        aud=aud,
        policy_id=policy_id,
        dns_id=dns_id,
    )
    data = plan.model_dump()
    _reject_secret_keys(data)
    return json.dumps(data, sort_keys=True, indent=2)


def import_nonsecret_plan(raw_json: str) -> ImportedExposurePlan:
    """Parse and validate a nonsecret plan, marking all imported resources borrowed (owned=False)."""
    if not isinstance(raw_json, str) or len(raw_json) > 65_536:
        raise ValueError("Exposure plan payload is missing or exceeds size limit")
    try:
        raw = json.loads(raw_json)
    except ValueError as exc:
        raise ValueError("Invalid JSON in exposure plan") from exc
    if not isinstance(raw, dict):
        raise ValueError("Exposure plan must be a JSON object")
    _reject_secret_keys(raw)
    try:
        plan = NonsecretExposurePlan.model_validate(raw)
    except ValidationError as exc:
        raise ValueError(f"Invalid nonsecret exposure plan: {exc}") from None
    _normalize_team_domain(plan.team_domain)
    _normalize_hostname(plan.hostname)
    return ImportedExposurePlan(
        plan=plan,
        owned=False,
        resource_ownership={
            "tunnel": False,
            "policy": False,
            "application": False,
            "ingress": False,
            "dns": False,
        },
    )

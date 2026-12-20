"""Load public OAuth resource-server trust configuration without network access."""

import ipaddress
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from ._exposure_assertion import _claim_text, _validate_https_url
from ._exposure_store import OAuthResourceServerConfig


def _public_https_url(value: str) -> bool:
    if len(value) > 2048 or not _validate_https_url(value):
        return False
    hostname = urlsplit(value).hostname
    if not hostname:
        return False
    try:
        return ipaddress.ip_address(hostname).is_global
    except ValueError:
        labels = hostname.lower().rstrip(".").split(".")
        return (
            len(labels) >= 2
            and labels[-1] not in {"localhost", "local", "internal"}
            and all(
                len(label) <= 63
                and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
                for label in labels
            )
        )


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("Invalid JSON constant")


def load_oauth_config(path: Path | None, endpoint: str) -> OAuthResourceServerConfig:
    """Read strict public metadata bound to the exact exposed MCP endpoint.

    Errors intentionally omit file content and validation values.
    """
    if path is None:
        raise ValueError(
            "--expose-oauth-config is required for OAuth resource-server profiles"
        )
    try:
        with path.open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError("Configuration too large")
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_invalid_constant,
        )
        config = OAuthResourceServerConfig.model_validate(data, strict=True)
        if (
            not _public_https_url(endpoint)
            or config.resource != endpoint
            or config.audience != endpoint
            or not _public_https_url(config.issuer)
            or not _public_https_url(config.jwks_url)
            or not config.authorization_servers
            or not all(_public_https_url(url) for url in config.authorization_servers)
            or any(
                not _claim_text(scope, 256) or any(c.isspace() for c in scope)
                for scope in config.required_scopes
            )
        ):
            raise ValueError("Invalid OAuth metadata")
        return config
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
        raise ValueError("Invalid OAuth resource-server configuration file") from None

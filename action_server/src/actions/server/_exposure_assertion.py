"""Private, transport-injected Access assertion feasibility verifier.

This module does not provision an endpoint, fetch remote keys, authenticate a
listener, or authorize a subject. The caller owns the trusted JWKS transport
and any human enrollment and capability policy.
"""

from __future__ import annotations

import base64
import json
import math
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, NoReturn, TypeGuard
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

_MAX_TOKEN = 16384
_MAX_HEADERS = 100
_MAX_HEADER_BYTES = 32768
_MAX_JWKS = 65536
_MAX_KEYS = 16
_KID = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")
_HEADER_NAME = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_SEGMENT = re.compile(r"[A-Za-z0-9_-]+\Z")


class AssertionDenied(Exception):
    """The request could not be authenticated with currently trusted keys."""


@dataclass(frozen=True, slots=True)
class VerifiedIdentity:
    issuer: str
    subject: str
    email: str
    human_shape: bool
    expires: int


def _reject() -> NoReturn:
    raise AssertionDenied("Access assertion denied")


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _reject()
        result[key] = value
    return result


def _json(raw: bytes):
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_object,
            parse_constant=lambda _: _reject(),
        )
    except (UnicodeError, ValueError, RecursionError):
        _reject()


def _segment(text: str) -> bytes:
    if not _SEGMENT.fullmatch(text):
        _reject()
    try:
        data = base64.b64decode(
            text + "=" * (-len(text) % 4), altchars=b"-_", validate=True
        )
    except (ValueError, TypeError):
        _reject()
    if base64.urlsafe_b64encode(data).decode("ascii").rstrip("=") != text:
        _reject()
    return data


def _numeric(value) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _claim_text(value, limit: int) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
    )


class AccessAssertionVerifier:
    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        fetch_jwks: Callable[[int, float], bytes],
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        cache_ttl: float = 300,
        refresh_interval: float = 30,
        fetch_timeout: float = 2,
    ):
        try:
            parsed = urlsplit(issuer)
            valid_issuer = (
                parsed.scheme == "https"
                and bool(parsed.hostname)
                and parsed.username is None
                and parsed.password is None
                and not parsed.query
                and not parsed.fragment
                and not any(c.isspace() or ord(c) < 32 for c in issuer)
            )
            parsed.port
        except (TypeError, ValueError):
            valid_issuer = False
        if (
            not valid_issuer
            or not _claim_text(audience, 512)
            or not callable(fetch_jwks)
        ):
            raise ValueError("Invalid verifier configuration")
        for value, upper in (
            (cache_ttl, 3600),
            (refresh_interval, 300),
            (fetch_timeout, 10),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (float, int))
                or not math.isfinite(value)
                or not 0 < value <= upper
            ):
                raise ValueError("Invalid verifier limits")
        self._issuer, self._audience = issuer, audience
        self._fetch, self._clock, self._monotonic = fetch_jwks, clock, monotonic
        self._cache_ttl, self._refresh_interval, self._fetch_timeout = (
            cache_ttl,
            refresh_interval,
            fetch_timeout,
        )
        self._lock = threading.Lock()
        self._keys: dict[str, RSAPublicKey] = {}
        self._expires = 0.0
        self._next_refresh = 0.0
        self._inflight: threading.Event | None = None

    @property
    def binding(self) -> tuple[str, str]:
        return self._issuer, self._audience

    def _now(self, source: Callable[[], float]) -> float:
        try:
            value = source()
            if (
                isinstance(value, bool)
                or not isinstance(value, (float, int))
                or not math.isfinite(value)
            ):
                _reject()
            return float(value)
        except Exception:
            _reject()

    def _parse_keys(self, data: bytes) -> dict[str, RSAPublicKey]:
        if not isinstance(data, bytes) or len(data) > _MAX_JWKS:
            _reject()
        document = _json(data)
        if (
            not isinstance(document, dict)
            or not isinstance(document.get("keys"), list)
            or not 1 <= len(document["keys"]) <= _MAX_KEYS
        ):
            _reject()
        result: dict[str, RSAPublicKey] = {}
        for entry in document["keys"]:
            if not isinstance(entry, dict):
                _reject()
            kid = entry.get("kid")
            if not isinstance(kid, str) or not _KID.fullmatch(kid) or kid in result:
                _reject()
            if (
                entry.get("kty") != "RSA"
                or entry.get("alg", "RS256") != "RS256"
                or entry.get("use", "sig") != "sig"
            ):
                _reject()
            if "key_ops" in entry and entry["key_ops"] != ["verify"]:
                _reject()
            if any(
                field in entry for field in ("d", "p", "q", "dp", "dq", "qi", "oth")
            ):
                _reject()
            for field in ("n", "e"):
                if not isinstance(entry.get(field), str) or len(entry[field]) > 1024:
                    _reject()
                _segment(entry[field])
            try:
                key = jwt.algorithms.RSAAlgorithm.from_jwk(entry)
            except Exception:
                _reject()
            if not isinstance(key, RSAPublicKey) or not 2048 <= key.key_size <= 4096:
                _reject()
            result[kid] = key
        return result

    def _refresh(self, done: threading.Event) -> None:
        try:
            started = time.monotonic()
            payload = self._fetch(_MAX_JWKS, self._fetch_timeout)
            if time.monotonic() - started >= self._fetch_timeout:
                _reject()
            keys = self._parse_keys(payload)
            if time.monotonic() - started >= self._fetch_timeout:
                _reject()
            expires = self._now(self._monotonic) + self._cache_ttl
            with self._lock:
                self._keys, self._expires = keys, expires
        except Exception:
            pass
        finally:
            with self._lock:
                self._inflight = None
                done.set()

    def _key(self, kid: str) -> RSAPublicKey:
        with self._lock:
            now = self._now(self._monotonic)
            if now < self._expires and kid in self._keys:
                return self._keys[kid]
            done = self._inflight
            if done is None:
                if now < self._next_refresh:
                    _reject()
                self._next_refresh = now + self._refresh_interval
                done = self._inflight = threading.Event()
                try:
                    threading.Thread(
                        target=self._refresh,
                        args=(done,),
                        daemon=True,
                        name="access-jwks-fetch",
                    ).start()
                except Exception:
                    self._inflight = None
                    _reject()
        if not done.wait(self._fetch_timeout):
            _reject()
        with self._lock:
            if self._now(self._monotonic) < self._expires and kid in self._keys:
                return self._keys[kid]
        _reject()

    def verify(self, headers: list[tuple[bytes, bytes]]) -> VerifiedIdentity:
        try:
            if not isinstance(headers, list) or len(headers) > _MAX_HEADERS:
                _reject()
            total = 0
            assertions = []
            authorizations = 0
            for pair in headers:
                if (
                    not isinstance(pair, tuple)
                    or len(pair) != 2
                    or not all(isinstance(x, bytes) for x in pair)
                ):
                    _reject()
                name, value = pair
                total += len(name) + len(value)
                if (
                    total > _MAX_HEADER_BYTES
                    or not _HEADER_NAME.fullmatch(name)
                    or any(c < 32 or c == 127 for c in value)
                ):
                    _reject()
                if name.lower() == b"cf-access-jwt-assertion":
                    assertions.append(value)
                elif name.lower() == b"authorization":
                    authorizations += 1
            if (
                len(assertions) != 1
                or authorizations > 1
                or len(assertions[0]) > _MAX_TOKEN
            ):
                _reject()
            encoded = assertions[0].decode("ascii")
            parts = encoded.split(".")
            if len(parts) != 3:
                _reject()
            header = _json(_segment(parts[0]))
            claims = _json(_segment(parts[1]))
            _segment(parts[2])
            if (
                not isinstance(header, dict)
                or not isinstance(claims, dict)
                or header.get("alg") != "RS256"
            ):
                _reject()
            kid = header.get("kid")
            if (
                not isinstance(kid, str)
                or not _KID.fullmatch(kid)
                or any(name in header for name in ("crit", "jku", "x5u", "jwk"))
            ):
                _reject()
            now = self._now(self._clock)
            exp, iat, nbf = claims.get("exp"), claims.get("iat"), claims.get("nbf")
            if (
                not _numeric(exp)
                or exp <= now
                or ("iat" in claims and (not _numeric(iat) or iat > now or iat > exp))
                or ("nbf" in claims and (not _numeric(nbf) or nbf > now or nbf > exp))
            ):
                _reject()
            if not _claim_text(claims.get("sub"), 512) or not _claim_text(
                claims.get("email"), 512
            ):
                _reject()
            jwt.decode(
                encoded,
                self._key(kid),
                algorithms=["RS256"],
                audience=self._audience,
                issuer=self._issuer,
                options={
                    "require": ["iss", "sub", "aud", "exp"],
                    "verify_exp": False,
                    "verify_iat": False,
                    "verify_nbf": False,
                },
            )
            # The signed user and service-token examples both carry type=app.
            # Require the human-only shape for automatic enrollment.
            human_shape = (
                claims.get("type") == "app"
                and _claim_text(claims.get("identity_nonce"), 512)
                and not {
                    "common_name",
                    "service_token_id",
                    "service_token_status",
                }.intersection(claims)
            )
            return VerifiedIdentity(
                self._issuer, claims["sub"], claims["email"], human_shape, exp
            )
        except AssertionDenied:
            raise
        except Exception:
            _reject()

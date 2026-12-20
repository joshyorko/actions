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
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Callable, NoReturn, TypeGuard
from urllib.parse import urlsplit

import httpx2
import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePublicKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

_MAX_TOKEN = 16384
_MAX_HEADERS = 100
_MAX_HEADER_BYTES = 32768
_MAX_JWKS = 65536
_MAX_KEYS = 16
_KID = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")
_HEADER_NAME = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_SEGMENT = re.compile(r"[A-Za-z0-9_-]+\Z")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_OAUTH_ALGS = frozenset({"RS256", "ES256", "PS256"})


class AssertionDenied(Exception):
    """The request could not be authenticated with currently trusted keys."""


class InsufficientScopeError(AssertionDenied):
    """The bearer token was cryptographically valid but lacked required scopes."""


@dataclass(frozen=True, slots=True)
class VerifiedIdentity:
    issuer: str
    subject: str
    email: str
    human_shape: bool
    expires: int


@dataclass(frozen=True, slots=True)
class VerifiedOAuthToken:
    issuer: str
    subject: str
    scopes: frozenset[str]
    expires: int
    client_id: str | None = None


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


def _validate_https_url(url: str, *, allow_loopback_http: bool = False) -> bool:
    try:
        parsed = urlsplit(url)
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)
        ):
            return False
        parsed.port
        if parsed.scheme == "https":
            return True
        if (
            allow_loopback_http
            and parsed.scheme == "http"
            and parsed.hostname in _LOOPBACK_HOSTS
        ):
            return True
        return False
    except (TypeError, ValueError):
        return False


def make_https_jwks_fetcher(
    jwks_url: str,
    *,
    allow_loopback_http: bool = False,
    transport: Any = None,
) -> Callable[[int, float], bytes]:
    """Return a bounded, redirect-free HTTPS JWKS fetcher backed by httpx2."""
    if not isinstance(jwks_url, str) or not _validate_https_url(
        jwks_url, allow_loopback_http=allow_loopback_http
    ):
        raise ValueError("JWKS URL must be a valid HTTPS URL without query/fragment")

    def _fetch(max_bytes: int, timeout: float) -> bytes:
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or max_bytes <= 0
            or isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            _reject()
        try:
            with httpx2.Client(
                verify=True,
                follow_redirects=False,
                timeout=timeout,
                transport=transport,
                trust_env=not allow_loopback_http,
            ) as client:
                with client.stream(
                    "GET",
                    jwks_url,
                    headers={"Accept": "application/json"},
                ) as response:
                    if response.status_code != 200:
                        _reject()
                    content_length = response.headers.get("content-length")
                    if content_length is not None:
                        try:
                            if int(content_length) > max_bytes:
                                _reject()
                        except ValueError:
                            _reject()
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in response.iter_bytes():
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > max_bytes:
                            _reject()
                        chunks.append(chunk)
                    return b"".join(chunks)
        except AssertionDenied:
            raise
        except Exception:
            _reject()

    return _fetch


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
        leeway: float = 0.0,
    ):
        valid_issuer = isinstance(issuer, str) and _validate_https_url(issuer)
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
        if (
            isinstance(leeway, bool)
            or not isinstance(leeway, (float, int))
            or not math.isfinite(leeway)
            or not 0 <= leeway <= 30
        ):
            raise ValueError("Invalid verifier limits")
        self._issuer, self._audience = issuer, audience
        self._fetch, self._clock, self._monotonic = fetch_jwks, clock, monotonic
        self._cache_ttl, self._refresh_interval, self._fetch_timeout = (
            cache_ttl,
            refresh_interval,
            fetch_timeout,
        )
        self._leeway = float(leeway)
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
            wall_started = time.monotonic()
            mono_started = self._now(self._monotonic)
            payload = self._fetch(_MAX_JWKS, self._fetch_timeout)
            if (
                time.monotonic() - wall_started >= self._fetch_timeout
                or self._now(self._monotonic) - mono_started >= self._fetch_timeout
            ):
                _reject()
            keys = self._parse_keys(payload)
            if (
                time.monotonic() - wall_started >= self._fetch_timeout
                or self._now(self._monotonic) - mono_started >= self._fetch_timeout
            ):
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
                or exp <= now - self._leeway
                or (
                    "iat" in claims
                    and (not _numeric(iat) or iat > now + self._leeway or iat > exp)
                )
                or (
                    "nbf" in claims
                    and (not _numeric(nbf) or nbf > now + self._leeway or nbf > exp)
                )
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


def _parse_oauth_scopes(claims: dict[str, Any]) -> frozenset[str]:
    scopes: set[str] = set()
    if "scope" in claims:
        raw_scope = claims["scope"]
        if not isinstance(raw_scope, str) or any(
            ord(c) < 32 or ord(c) == 127 for c in raw_scope
        ):
            _reject()
        for item in raw_scope.split():
            if item:
                scopes.add(item)
    if "scp" in claims:
        raw_scp = claims["scp"]
        if not isinstance(raw_scp, list):
            _reject()
        for item in raw_scp:
            if not _claim_text(item, 256) or any(c.isspace() for c in item):
                _reject()
            scopes.add(item)
    return frozenset(scopes)


class OAuthBearerVerifier:
    """Verify Authorization: Bearer JWTs issued by a configured external OAuth2 AS."""

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        fetch_jwks: Callable[[int, float], bytes],
        resource: str | None = None,
        required_scopes: Iterable[str] = (),
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        cache_ttl: float = 300,
        refresh_interval: float = 30,
        fetch_timeout: float = 2,
        leeway: float = 0.0,
    ):
        valid_issuer = isinstance(issuer, str) and _validate_https_url(issuer)
        if (
            not valid_issuer
            or not _claim_text(audience, 512)
            or (resource is not None and not _claim_text(resource, 512))
            or not callable(fetch_jwks)
        ):
            raise ValueError("Invalid OAuth verifier configuration")
        parsed_scopes: list[str] = []
        for scope in required_scopes:
            if not _claim_text(scope, 256) or any(c.isspace() for c in scope):
                raise ValueError("Invalid required OAuth scope")
            parsed_scopes.append(scope)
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
        if (
            isinstance(leeway, bool)
            or not isinstance(leeway, (float, int))
            or not math.isfinite(leeway)
            or not 0 <= leeway <= 30
        ):
            raise ValueError("Invalid verifier limits")
        self._issuer = issuer
        self._audience = audience
        self._resource = resource
        self._allowed_audiences = frozenset(
            aud for aud in (audience, resource) if aud is not None
        )
        self._required_scopes = frozenset(parsed_scopes)
        self._fetch = fetch_jwks
        self._clock = clock
        self._monotonic = monotonic
        self._cache_ttl = cache_ttl
        self._refresh_interval = refresh_interval
        self._fetch_timeout = fetch_timeout
        self._leeway = float(leeway)
        self._lock = threading.Lock()
        self._keys: dict[
            str, tuple[RSAPublicKey | EllipticCurvePublicKey, frozenset[str]]
        ] = {}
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

    def _parse_keys(
        self, data: bytes
    ) -> dict[str, tuple[RSAPublicKey | EllipticCurvePublicKey, frozenset[str]]]:
        if not isinstance(data, bytes) or len(data) > _MAX_JWKS:
            _reject()
        document = _json(data)
        if (
            not isinstance(document, dict)
            or not isinstance(document.get("keys"), list)
            or not 1 <= len(document["keys"]) <= _MAX_KEYS
        ):
            _reject()
        result: dict[
            str, tuple[RSAPublicKey | EllipticCurvePublicKey, frozenset[str]]
        ] = {}
        seen_kids: set[str] = set()
        for entry in document["keys"]:
            if not isinstance(entry, dict):
                _reject()
            if any(
                field in entry for field in ("d", "p", "q", "dp", "dq", "qi", "oth")
            ):
                _reject()
            kid = entry.get("kid")
            if not isinstance(kid, str) or not _KID.fullmatch(kid) or kid in seen_kids:
                _reject()
            seen_kids.add(kid)
            use = entry.get("use", "sig")
            if not isinstance(use, str):
                _reject()
            if use != "sig":
                continue
            if "key_ops" in entry:
                key_ops = entry["key_ops"]
                if not isinstance(key_ops, list) or not all(
                    isinstance(op, str) for op in key_ops
                ):
                    _reject()
                if key_ops != ["verify"]:
                    continue
            kty = entry.get("kty")
            if not isinstance(kty, str) or not kty:
                _reject()
            entry_alg = entry.get("alg")
            if entry_alg is not None and (
                not isinstance(entry_alg, str) or not entry_alg
            ):
                _reject()
            if kty == "RSA":
                if entry_alg is not None and entry_alg not in ("RS256", "PS256"):
                    continue
                for field in ("n", "e"):
                    if (
                        not isinstance(entry.get(field), str)
                        or len(entry[field]) > 1024
                    ):
                        _reject()
                    _segment(entry[field])
                try:
                    key = jwt.algorithms.RSAAlgorithm.from_jwk(entry)
                except Exception:
                    _reject()
                if (
                    not isinstance(key, RSAPublicKey)
                    or not 2048 <= key.key_size <= 4096
                ):
                    _reject()
                allowed_algs = (
                    frozenset({entry_alg})
                    if entry_alg is not None
                    else frozenset({"RS256", "PS256"})
                )
                result[kid] = (key, allowed_algs)
            elif kty == "EC":
                crv = entry.get("crv")
                if not isinstance(crv, str) or not crv:
                    _reject()
                if crv != "P-256":
                    continue
                if entry_alg is not None and entry_alg != "ES256":
                    continue
                for field in ("x", "y"):
                    if not isinstance(entry.get(field), str) or len(entry[field]) > 256:
                        _reject()
                    _segment(entry[field])
                try:
                    ec_key = jwt.algorithms.ECAlgorithm.from_jwk(entry)
                except Exception:
                    _reject()
                if not isinstance(ec_key, EllipticCurvePublicKey) or not isinstance(
                    ec_key.curve, ec.SECP256R1
                ):
                    _reject()
                result[kid] = (ec_key, frozenset({"ES256"}))
            else:
                continue
        if not result:
            _reject()
        return result

    def _refresh(self, done: threading.Event) -> None:
        try:
            wall_started = time.monotonic()
            mono_started = self._now(self._monotonic)
            payload = self._fetch(_MAX_JWKS, self._fetch_timeout)
            if (
                time.monotonic() - wall_started >= self._fetch_timeout
                or self._now(self._monotonic) - mono_started >= self._fetch_timeout
            ):
                _reject()
            keys = self._parse_keys(payload)
            if (
                time.monotonic() - wall_started >= self._fetch_timeout
                or self._now(self._monotonic) - mono_started >= self._fetch_timeout
            ):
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

    def _key(
        self, kid: str
    ) -> tuple[RSAPublicKey | EllipticCurvePublicKey, frozenset[str]]:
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
                        name="oauth-jwks-fetch",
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

    def verify(self, headers: list[tuple[bytes, bytes]]) -> VerifiedOAuthToken:
        try:
            if not isinstance(headers, list) or len(headers) > _MAX_HEADERS:
                _reject()
            total = 0
            authorizations: list[bytes] = []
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
                if name.lower() == b"authorization":
                    authorizations.append(value)
            if len(authorizations) != 1:
                _reject()
            raw_auth = authorizations[0].decode("ascii")
            if len(raw_auth) <= 7 or raw_auth[:7].lower() != "bearer ":
                _reject()
            encoded = raw_auth[7:]
            if (
                not encoded
                or len(encoded) > _MAX_TOKEN
                or any(c.isspace() for c in encoded)
            ):
                _reject()
            parts = encoded.split(".")
            if len(parts) != 3:
                _reject()
            header = _json(_segment(parts[0]))
            claims = _json(_segment(parts[1]))
            _segment(parts[2])
            if not isinstance(header, dict) or not isinstance(claims, dict):
                _reject()
            alg = header.get("alg")
            if not isinstance(alg, str) or alg not in _OAUTH_ALGS:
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
                or exp <= now - self._leeway
                or (
                    "iat" in claims
                    and (not _numeric(iat) or iat > now + self._leeway or iat > exp)
                )
                or (
                    "nbf" in claims
                    and (not _numeric(nbf) or nbf > now + self._leeway or nbf > exp)
                )
            ):
                _reject()
            if not _claim_text(claims.get("sub"), 512):
                _reject()
            raw_aud = claims.get("aud")
            matched_aud: str | None = None
            if isinstance(raw_aud, str):
                if raw_aud in self._allowed_audiences:
                    matched_aud = raw_aud
            elif isinstance(raw_aud, list) and raw_aud:
                for entry in raw_aud:
                    if not _claim_text(entry, 512):
                        _reject()
                    if matched_aud is None and entry in self._allowed_audiences:
                        matched_aud = entry
            if matched_aud is None:
                _reject()

            key, allowed_algs = self._key(kid)
            if alg not in allowed_algs:
                _reject()
            jwt.decode(
                encoded,
                key,
                algorithms=[alg],
                audience=matched_aud,
                issuer=self._issuer,
                options={
                    "require": ["iss", "sub", "aud", "exp"],
                    "verify_exp": False,
                    "verify_iat": False,
                    "verify_nbf": False,
                },
            )
            scopes = _parse_oauth_scopes(claims)
            if self._required_scopes and not self._required_scopes.issubset(scopes):
                raise InsufficientScopeError("OAuth token lacks required scopes")
            client_id: str | None = None
            for cid_claim in ("client_id", "azp"):
                raw_cid = claims.get(cid_claim)
                if raw_cid is not None:
                    if _claim_text(raw_cid, 512):
                        client_id = raw_cid
                        break
                    _reject()
            return VerifiedOAuthToken(
                self._issuer,
                claims["sub"],
                scopes,
                exp,
                client_id,
            )
        except AssertionDenied:
            raise
        except Exception:
            _reject()

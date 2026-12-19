import json
import threading
from concurrent.futures import ThreadPoolExecutor

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from actions.server import _exposure_assertion as module


@pytest.fixture(scope="module")
def keys():
    return [
        rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2)
    ]


def jwks(*pairs):
    result = []
    for kid, key in pairs:
        record = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        record.update(kid=kid, alg="RS256", use="sig")
        result.append(record)
    return json.dumps({"keys": result}).encode()


def token(key, kid="key1", **updates):
    claims = {
        "iss": "https://team.example.test",
        "aud": ["app-aud"],
        "sub": "person-1",
        "email": "person@example.test",
        "exp": 1100,
        "iat": 900,
    }
    claims.update(updates)
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


def headers(value, extra=()):
    return [(b"cf-access-jwt-assertion", value.encode()), *extra]


def verifier(fetch, **kwargs):
    return module.AccessAssertionVerifier(
        issuer="https://team.example.test",
        audience="app-aud",
        fetch_jwks=fetch,
        clock=lambda: 1000,
        monotonic=lambda: 1000,
        **kwargs,
    )


def test_verified_rsa_identity_and_opaque_authorization(keys):
    calls = []
    v = verifier(
        lambda size, timeout: (calls.append((size, timeout)), jwks(("key1", keys[0])))[
            1
        ]
    )
    identity = v.verify(
        headers(token(keys[0]), [(b"authorization", b"Bearer opaque-not-a-jwt")])
    )
    assert (identity.issuer, identity.subject, identity.email) == (
        "https://team.example.test",
        "person-1",
        "person@example.test",
    )
    assert len(calls) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"iss": "https://evil.example"},
        {"aud": "wrong"},
        {"exp": 1000},
        {"nbf": 1001},
        {"iat": 1001},
        {"sub": ""},
        {"email": ""},
        {"exp": "1100"},
        {"exp": True},
        {"exp": None},
    ],
)
def test_invalid_claims_fail_closed(keys, changes):
    v = verifier(lambda size, timeout: jwks(("key1", keys[0])))
    with pytest.raises(module.AssertionDenied):
        v.verify(headers(token(keys[0], **changes)))


def test_rejects_duplicate_headers_wrong_key_and_oversize(keys):
    v = verifier(lambda size, timeout: jwks(("key1", keys[0])))
    valid = token(keys[0])
    for raw in [
        [],
        headers(valid, [(b"CF-Access-Jwt-Assertion", valid.encode())]),
        headers(
            valid, [(b"authorization", b"Bearer a"), (b"Authorization", b"Bearer b")]
        ),
        headers(token(keys[1])),
        headers("a" * 20000),
        headers("not-a-jwt"),
    ]:
        with pytest.raises(module.AssertionDenied):
            v.verify(raw)


def test_cache_rotation_outage_and_rate_limit(keys):
    time = [1000.0]
    calls = []
    response = [jwks(("key1", keys[0]))]

    def fetch(size, timeout):
        calls.append(1)
        if response[0] is None:
            raise OSError("offline")
        return response[0]

    v = module.AccessAssertionVerifier(
        issuer="https://team.example.test",
        audience="app-aud",
        fetch_jwks=fetch,
        clock=lambda: 1000,
        monotonic=lambda: time[0],
        cache_ttl=100,
        refresh_interval=10,
    )
    assert v.verify(headers(token(keys[0]))).subject == "person-1"
    response[0] = None
    time[0] += 11
    for _ in range(20):
        with pytest.raises(module.AssertionDenied):
            v.verify(headers(token(keys[1], kid="key2")))
    assert len(calls) == 2
    assert v.verify(headers(token(keys[0]))).subject == "person-1"
    time[0] += 11
    response[0] = jwks(("key2", keys[1]))
    assert v.verify(headers(token(keys[1], kid="key2"))).subject == "person-1"
    with pytest.raises(module.AssertionDenied):
        v.verify(headers(token(keys[0])))
    time[0] += 101
    response[0] = None
    with pytest.raises(module.AssertionDenied):
        v.verify(headers(token(keys[1], kid="key2")))


def test_hanging_transport_is_bounded_singleflight(keys):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def fetch(size, timeout):
        calls.append(1)
        entered.set()
        release.wait(5)
        return jwks(("key1", keys[0]))

    v = verifier(fetch, fetch_timeout=0.05)
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(v.verify, headers(token(keys[0]))) for _ in range(8)]
            assert entered.wait(1)
            for future in futures:
                with pytest.raises(module.AssertionDenied):
                    future.result(timeout=1)
        assert len(calls) == 1
    finally:
        release.set()


def test_oversized_or_duplicate_jwks_keys_fail(keys):
    original = json.loads(jwks(("key1", keys[0])))
    duplicate = json.dumps({"keys": original["keys"] * 2}).encode()
    for payload in [
        duplicate,
        b"x" * 65537,
        json.dumps({"keys": original["keys"] * 17}).encode(),
    ]:
        with pytest.raises(module.AssertionDenied):
            verifier(lambda size, timeout: payload).verify(headers(token(keys[0])))


def test_late_jwks_result_is_not_admitted(keys):
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()

    def fetch(size, timeout):
        entered.set()
        release.wait(2)
        returned.set()
        return jwks(("key1", keys[0]))

    v = verifier(fetch, fetch_timeout=0.03)
    try:
        with pytest.raises(module.AssertionDenied):
            v.verify(headers(token(keys[0])))
        assert entered.is_set()
        release.set()
        assert returned.wait(1)
        for _ in range(100):
            if v._inflight is None:
                break
            threading.Event().wait(0.005)
        with pytest.raises(module.AssertionDenied):
            v.verify(headers(token(keys[0])))
    finally:
        release.set()


@pytest.mark.parametrize("change", [{"iat": None}, {"nbf": None}])
def test_explicit_null_time_claim_is_not_ignored(keys, change):
    v = verifier(lambda size, timeout: jwks(("key1", keys[0])))
    with pytest.raises(module.AssertionDenied):
        v.verify(headers(token(keys[0], **change)))


def test_algorithm_confusion_and_untrusted_key_url_are_denied(keys):
    v = verifier(lambda size, timeout: jwks(("key1", keys[0])))
    hmac = jwt.encode(
        {
            "iss": "https://team.example.test",
            "aud": "app-aud",
            "sub": "p",
            "email": "p@example.test",
            "exp": 1100,
        },
        "s" * 32,
        algorithm="HS256",
        headers={"kid": "key1"},
    )
    unsigned = jwt.encode(
        {
            "iss": "https://team.example.test",
            "aud": "app-aud",
            "sub": "p",
            "email": "p@example.test",
            "exp": 1100,
        },
        key="",
        algorithm="none",
        headers={"kid": "key1"},
    )
    remote_key = jwt.encode(
        {
            "iss": "https://team.example.test",
            "aud": "app-aud",
            "sub": "p",
            "email": "p@example.test",
            "exp": 1100,
        },
        keys[0],
        algorithm="RS256",
        headers={"kid": "key1", "jku": "https://evil.example/keys"},
    )
    for value in (hmac, unsigned, remote_key):
        with pytest.raises(module.AssertionDenied):
            v.verify(headers(value))


def test_unsigned_headers_do_not_set_identity_or_authorize(keys):
    v = verifier(lambda size, timeout: jwks(("key1", keys[0])))
    identity = v.verify(
        headers(
            token(keys[0]),
            [
                (b"cf-access-authenticated-user-email", b"other@example.test"),
                (b"cookie", b"CF_Authorization=synthetic"),
            ],
        )
    )
    assert identity.email == "person@example.test"
    for incoming in [
        [(b"authorization", b"Bearer opaque")],
        [(b"cookie", b"CF_Authorization=synthetic")],
        [(b"cf-access-authenticated-user-email", b"person@example.test")],
    ]:
        with pytest.raises(module.AssertionDenied):
            v.verify(incoming)


def test_concurrent_valid_assertions_share_one_fetch(keys):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def fetch(size, timeout):
        calls.append(1)
        entered.set()
        assert release.wait(1)
        return jwks(("key1", keys[0]))

    v = verifier(fetch, fetch_timeout=1)
    signed = headers(token(keys[0]))
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(v.verify, signed) for _ in range(8)]
            assert entered.wait(1)
            release.set()
            assert [f.result(timeout=2).subject for f in futures] == ["person-1"] * 8
        assert len(calls) == 1
    finally:
        release.set()


def test_duplicate_signed_claims_and_header_fields_are_rejected(keys):
    import base64

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    def b64(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=")

    payload = b'{"iss":"https://team.example.test","aud":"app-aud","sub":"person-1","email":"person@example.test","exp":1100}'
    for header, body in [
        (b'{"alg":"RS256","kid":"key1","kid":"key1"}', payload),
        (b'{"alg":"RS256","kid":"key1"}', payload[:-1] + b',"sub":"other"}'),
    ]:
        message = b64(header) + b"." + b64(body)
        signed = (
            message
            + b"."
            + b64(keys[0].sign(message, padding.PKCS1v15(), hashes.SHA256()))
        )
        with pytest.raises(module.AssertionDenied) as exc:
            verifier(lambda size, timeout: jwks(("key1", keys[0]))).verify(
                headers(signed.decode())
            )
        assert signed.decode() not in str(exc.value)

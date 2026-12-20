import json
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa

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


def test_access_verifier_leeway_and_monotonic_refresh_timeout(keys):
    # Invalid leeway bounds rejected
    for bad_leeway in (-1, 31, True, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            verifier(lambda size, timeout: jwks(("key1", keys[0])), leeway=bad_leeway)

    v = verifier(lambda size, timeout: jwks(("key1", keys[0])), leeway=5.0)
    # Within leeway: exp=996 at now=1000 allowed; iat/nbf=1005 allowed
    assert v.verify(headers(token(keys[0], exp=996, iat=900))).subject == "person-1"
    assert (
        v.verify(headers(token(keys[0], exp=1100, iat=1005, nbf=1005))).subject
        == "person-1"
    )
    # Outside leeway or iat > exp rejected
    for bad in (
        {"exp": 995, "iat": 900},
        {"exp": 1100, "iat": 1006},
        {"exp": 1100, "nbf": 1006},
        {"exp": 1002, "iat": 1003},
    ):
        with pytest.raises(module.AssertionDenied):
            v.verify(headers(token(keys[0], **bad)))

    # Injected monotonic clock advancing >= fetch_timeout during _fetch rejects admission
    mono = [1000.0]

    def slow_on_injected_clock(size, timeout):
        mono[0] += timeout
        return jwks(("key1", keys[0]))

    v_clock = module.AccessAssertionVerifier(
        issuer="https://team.example.test",
        audience="app-aud",
        fetch_jwks=slow_on_injected_clock,
        clock=lambda: 1000.0,
        monotonic=lambda: mono[0],
        fetch_timeout=1.0,
    )
    with pytest.raises(module.AssertionDenied):
        v_clock.verify(headers(token(keys[0])))


def test_make_https_jwks_fetcher_validation_and_limits(keys):
    # Rejects HTTP, credentials, query, fragment, whitespace
    for bad_url in (
        "http://team.example.test/jwks.json",
        "https://user:pass@team.example.test/jwks.json",
        "https://team.example.test/jwks.json?x=1",
        "https://team.example.test/jwks.json#frag",
        "https://team.example.test/jwks json",
        "ftp://team.example.test/jwks.json",
    ):
        with pytest.raises(ValueError):
            module.make_https_jwks_fetcher(bad_url)

    # Loopback HTTP allowed ONLY when allow_loopback_http=True and host is loopback
    with pytest.raises(ValueError):
        module.make_https_jwks_fetcher(
            "http://team.example.test/jwks.json", allow_loopback_http=True
        )
    body = jwks(("key1", keys[0]))
    loopback_transport = httpx2.MockTransport(
        lambda request: httpx2.Response(200, content=body)
    )
    loopback_fetch = module.make_https_jwks_fetcher(
        "http://127.0.0.1:8443/jwks.json",
        allow_loopback_http=True,
        transport=loopback_transport,
    )
    assert loopback_fetch(65536, 2.0) == body

    # 200 OK HTTPS fetch works end-to-end with AccessAssertionVerifier
    ok_transport = httpx2.MockTransport(
        lambda request: httpx2.Response(200, content=body)
    )
    https_fetch = module.make_https_jwks_fetcher(
        "https://team.example.test/cdn-cgi/access/certs",
        transport=ok_transport,
    )
    v = verifier(https_fetch)
    assert v.verify(headers(token(keys[0]))).subject == "person-1"

    # Redirects (3xx) and non-200 status fail closed
    for status_code, extra_headers in (
        (301, {"Location": "https://other.example.test/jwks"}),
        (302, {"Location": "https://other.example.test/jwks"}),
        (404, {}),
        (500, {}),
    ):
        transport = httpx2.MockTransport(
            lambda request, sc=status_code, eh=extra_headers: httpx2.Response(
                sc, headers=eh, content=body
            )
        )
        fetch = module.make_https_jwks_fetcher(
            "https://team.example.test/jwks.json", transport=transport
        )
        with pytest.raises(module.AssertionDenied):
            fetch(65536, 2.0)

    # Byte-cap rejection via Content-Length and via streamed payload
    oversized = b"{" + b" " * 128 + b"}"
    transport_big = httpx2.MockTransport(
        lambda request: httpx2.Response(200, content=oversized)
    )
    fetch_big = module.make_https_jwks_fetcher(
        "https://team.example.test/jwks.json", transport=transport_big
    )
    with pytest.raises(module.AssertionDenied):
        fetch_big(64, 2.0)

    class _ChunkedOversizedStream(httpx2.SyncByteStream):
        def __iter__(self):
            yield b"a" * 40
            yield b"b" * 40

    transport_stream = httpx2.MockTransport(
        lambda request: httpx2.Response(200, stream=_ChunkedOversizedStream())
    )
    fetch_stream = module.make_https_jwks_fetcher(
        "https://team.example.test/jwks.json", transport=transport_stream
    )
    with pytest.raises(module.AssertionDenied):
        fetch_stream(64, 2.0)


@pytest.fixture(scope="module")
def ec_keys():
    return [ec.generate_private_key(ec.SECP256R1()) for _ in range(2)]


def oauth_jwks(*entries):
    result = []
    for kid, key, alg in entries:
        if isinstance(key, ec.EllipticCurvePrivateKey):
            record = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))
        else:
            record = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        record.update(kid=kid, use="sig")
        if alg is not None:
            record["alg"] = alg
        result.append(record)
    return json.dumps({"keys": result}).encode()


def oauth_token(key, *, alg="RS256", kid="rsa1", **updates):
    claims = {
        "iss": "https://auth.example.test",
        "aud": "https://mcp.example.test/mcp",
        "sub": "user-42",
        "exp": 1100,
        "iat": 900,
        "scope": "mcp:read mcp:call",
        "client_id": "client-1",
    }
    claims.update(updates)
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid})


def bearer_headers(value, extra=()):
    return [(b"authorization", f"Bearer {value}".encode("ascii")), *extra]


def test_oauth_bearer_verifier_rs256_es256_ps256_and_scopes(keys, ec_keys):
    payload = oauth_jwks(
        ("rsa1", keys[0], "RS256"),
        ("pss1", keys[1], "PS256"),
        ("ec1", ec_keys[0], "ES256"),
    )
    v = module.OAuthBearerVerifier(
        issuer="https://auth.example.test",
        audience="api-aud",
        resource="https://mcp.example.test/mcp",
        required_scopes=["mcp:call"],
        fetch_jwks=lambda size, timeout: payload,
        clock=lambda: 1000.0,
        monotonic=lambda: 1000.0,
    )

    # RS256 with resource matching aud and space-delimited scope
    tok_rsa = v.verify(bearer_headers(oauth_token(keys[0], alg="RS256", kid="rsa1")))
    assert tok_rsa == module.VerifiedOAuthToken(
        issuer="https://auth.example.test",
        subject="user-42",
        scopes=frozenset({"mcp:read", "mcp:call"}),
        expires=1100,
        client_id="client-1",
    )

    # ES256 with scp list and azp client_id, matching audience list
    es_jwt = oauth_token(
        ec_keys[0],
        alg="ES256",
        kid="ec1",
        aud=["other", "api-aud"],
        scope="",
        scp=["mcp:call", "mcp:extra"],
        client_id=None,
        azp="azp-client",
    )
    # Remove None client_id claim by encoding directly
    es_claims = {
        "iss": "https://auth.example.test",
        "aud": ["other", "api-aud"],
        "sub": "ec-user",
        "exp": 1100,
        "iat": 900,
        "scp": ["mcp:call", "mcp:extra"],
        "azp": "azp-client",
    }
    es_jwt = jwt.encode(
        es_claims, ec_keys[0], algorithm="ES256", headers={"kid": "ec1"}
    )
    tok_ec = v.verify(bearer_headers(es_jwt))
    assert tok_ec == module.VerifiedOAuthToken(
        issuer="https://auth.example.test",
        subject="ec-user",
        scopes=frozenset({"mcp:call", "mcp:extra"}),
        expires=1100,
        client_id="azp-client",
    )

    # PS256 valid token
    tok_pss = v.verify(bearer_headers(oauth_token(keys[1], alg="PS256", kid="pss1")))
    assert tok_pss.subject == "user-42"

    # Insufficient scope raises InsufficientScopeError (subclass of AssertionDenied)
    with pytest.raises(module.InsufficientScopeError):
        v.verify(
            bearer_headers(
                oauth_token(keys[0], alg="RS256", kid="rsa1", scope="mcp:read")
            )
        )


def test_oauth_bearer_verifier_rejects_bad_claims_algs_headers_and_outage(
    keys, ec_keys
):
    mono = [1000.0]
    calls = []
    jwks_box = [oauth_jwks(("rsa1", keys[0], "RS256"), ("ec1", ec_keys[0], "ES256"))]

    def fetch(size, timeout):
        calls.append(1)
        if jwks_box[0] is None:
            raise OSError("jwks down")
        return jwks_box[0]

    v = module.OAuthBearerVerifier(
        issuer="https://auth.example.test",
        audience="https://mcp.example.test/mcp",
        fetch_jwks=fetch,
        clock=lambda: 1000.0,
        monotonic=lambda: mono[0],
        cache_ttl=100,
        refresh_interval=10,
    )
    valid = oauth_token(keys[0])
    assert v.verify(bearer_headers(valid)).subject == "user-42"

    # Bad claims
    for bad_claims in (
        {"iss": "https://evil.example.test"},
        {"aud": "https://wrong.example.test"},
        {"exp": 1000},
        {"iat": 1001},
        {"nbf": 1001},
        {"sub": ""},
    ):
        with pytest.raises(module.AssertionDenied):
            v.verify(bearer_headers(oauth_token(keys[0], **bad_claims)))

    # Algorithm confusion, none, pinned alg mismatch, header injection
    hmac_jwt = jwt.encode(
        {
            "iss": "https://auth.example.test",
            "aud": "https://mcp.example.test/mcp",
            "sub": "u",
            "exp": 1100,
        },
        "s" * 32,
        algorithm="HS256",
        headers={"kid": "rsa1"},
    )
    none_jwt = jwt.encode(
        {
            "iss": "https://auth.example.test",
            "aud": "https://mcp.example.test/mcp",
            "sub": "u",
            "exp": 1100,
        },
        key="",
        algorithm="none",
        headers={"kid": "rsa1"},
    )
    ps_on_rs_kid = oauth_token(keys[0], alg="PS256", kid="rsa1")
    jku_jwt = jwt.encode(
        {
            "iss": "https://auth.example.test",
            "aud": "https://mcp.example.test/mcp",
            "sub": "u",
            "exp": 1100,
        },
        keys[0],
        algorithm="RS256",
        headers={"kid": "rsa1", "jku": "https://evil.example/jwks"},
    )
    crit_jwt = jwt.encode(
        {
            "iss": "https://auth.example.test",
            "aud": "https://mcp.example.test/mcp",
            "sub": "u",
            "exp": 1100,
        },
        keys[0],
        algorithm="RS256",
        headers={"kid": "rsa1", "crit": ["exp"]},
    )
    for bad_jwt in (hmac_jwt, none_jwt, ps_on_rs_kid, jku_jwt, crit_jwt):
        with pytest.raises(module.AssertionDenied):
            v.verify(bearer_headers(bad_jwt))

    # Duplicate Authorization header or non-Bearer scheme rejected
    for raw_headers in (
        [],
        [(b"authorization", b"Basic abc")],
        bearer_headers(valid, [(b"Authorization", f"Bearer {valid}".encode("ascii"))]),
    ):
        with pytest.raises(module.AssertionDenied):
            v.verify(raw_headers)

    # JWKS outage is rate-limited and fails closed once cache expires
    jwks_box[0] = None
    mono[0] += 11
    for _ in range(10):
        with pytest.raises(module.AssertionDenied):
            v.verify(bearer_headers(oauth_token(keys[1], kid="rsa2")))
    assert len(calls) == 2
    mono[0] += 101
    with pytest.raises(module.AssertionDenied):
        v.verify(bearer_headers(valid))


def test_oauth_jwks_skips_unsupported_public_keys_but_rejects_unsafe_documents(
    keys, ec_keys
):
    usable_rsa = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(keys[0].public_key()))
    usable_rsa.update(kid="rsa-sig", alg="RS256", use="sig")

    enc_rsa = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(keys[1].public_key()))
    enc_rsa.update(kid="rsa-enc", alg="RSA-OAEP-256", use="enc")

    p384_key = ec.generate_private_key(ec.SECP384R1())
    es384_entry = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(p384_key.public_key()))
    es384_entry.update(kid="ec-384", alg="ES384", use="sig")

    eddsa_entry = {
        "kty": "OKP",
        "crv": "Ed25519",
        "alg": "EdDSA",
        "use": "sig",
        "kid": "okp-ed25519",
        "x": "11qYAYKxCrfVS_7TyWQHOg7hcvPapiMlrwIaaPcHURo",
    }

    non_verify_ops = json.loads(
        jwt.algorithms.RSAAlgorithm.to_jwk(keys[1].public_key())
    )
    non_verify_ops.update(kid="rsa-wrap", use="sig", key_ops=["wrapKey"])

    mixed_payload = json.dumps(
        {"keys": [enc_rsa, es384_entry, eddsa_entry, non_verify_ops, usable_rsa]}
    ).encode()
    v = module.OAuthBearerVerifier(
        issuer="https://auth.example.test",
        audience="https://mcp.example.test/mcp",
        fetch_jwks=lambda size, timeout: mixed_payload,
        clock=lambda: 1000.0,
        monotonic=lambda: 1000.0,
    )
    verified = v.verify(
        bearer_headers(oauth_token(keys[0], alg="RS256", kid="rsa-sig"))
    )
    assert verified.subject == "user-42"

    # Empty resulting usable key set MUST still reject
    only_skipped = json.dumps({"keys": [enc_rsa, es384_entry, eddsa_entry]}).encode()
    with pytest.raises(module.AssertionDenied):
        module.OAuthBearerVerifier(
            issuer="https://auth.example.test",
            audience="https://mcp.example.test/mcp",
            fetch_jwks=lambda size, timeout: only_skipped,
            clock=lambda: 1000.0,
            monotonic=lambda: 1000.0,
        ).verify(bearer_headers(oauth_token(keys[0], alg="RS256", kid="rsa-sig")))

    # Private key material even on a skipped use="enc" or OKP entry MUST reject
    enc_with_private = {**enc_rsa, "d": "private-material"}
    okp_with_private = {**eddsa_entry, "d": "private-material"}
    # Duplicate kid across skipped and usable entry MUST reject
    dup_kid_enc = {**enc_rsa, "kid": "rsa-sig"}
    # Malformed supported RSA key MUST reject
    bad_rsa_n = {**usable_rsa, "kid": "bad-rsa", "n": "!!!not-base64!!!"}
    # Small RSA key (<2048 bits) MUST reject
    small_rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    small_rsa = json.loads(
        jwt.algorithms.RSAAlgorithm.to_jwk(small_rsa_key.public_key())
    )
    small_rsa.update(kid="rsa-1024", alg="RS256", use="sig")

    for bad_keys in (
        [usable_rsa, enc_with_private],
        [usable_rsa, okp_with_private],
        [usable_rsa, dup_kid_enc],
        [usable_rsa, bad_rsa_n],
        [usable_rsa, small_rsa],
        [usable_rsa, "not-a-dict"],
        [usable_rsa, {**enc_rsa, "kid": "bad kid with spaces"}],
    ):
        bad_payload = json.dumps({"keys": bad_keys}).encode()
        with pytest.raises(module.AssertionDenied):
            module.OAuthBearerVerifier(
                issuer="https://auth.example.test",
                audience="https://mcp.example.test/mcp",
                fetch_jwks=lambda size, timeout, p=bad_payload: p,
                clock=lambda: 1000.0,
                monotonic=lambda: 1000.0,
            ).verify(bearer_headers(oauth_token(keys[0], alg="RS256", kid="rsa-sig")))

"""Signed local assertions through the pinned Runtime streamable HTTP path."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from action_server_tests.mcp.test_exposure_profile import (
    catalog,
    client_for,
    profile,
    rpc,
)
from contract_tests.test_exposure_assertion import headers, jwks, token, verifier
from cryptography.hazmat.primitives.asymmetric import rsa


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def human(key, subject="first", **claims):
    return token(
        key, type="app", identity_nonce="synthetic-session", sub=subject, **claims
    )


def enrollment(key, now):
    from actions.server.mcp._exposure import AccessEnrollment

    return AccessEnrollment(
        verifier(lambda *_: jwks(("key1", key))),
        profile="receipts",
        approved_email="person@example.test",
        clock=lambda: now[0],
    )


@pytest.fixture
def home(tmp_path, monkeypatch):
    private = tmp_path / "private"
    monkeypatch.setenv("ACTIONS_HOME", str(private))
    return private


def test_access_claims_before_enrollment_and_call(key, home):
    now = [1000.0]
    auth = enrollment(key, now)
    auth.open_window(seconds=30, lease_expires=1010.0)
    calls = []
    helper, _ = catalog(calls)
    view = profile(helper, auth=auth)

    def assertion(value):
        return {"Cf-Access-Jwt-Assertion": value}

    with client_for(view) as client:
        for invalid in (
            token(key, type="app"),
            human(key, common_name="service"),
            human(key, service_token_id="service"),
            human(key, email="different@example.test"),
        ):
            assert (
                rpc(client, "tools/list", headers=assertion(invalid)).status_code == 403
            )
        for invalid in (
            human(key, exp=1000),
            human(key, iss="https://other.test"),
            human(key, aud="another"),
            "malformed",
        ):
            assert (
                rpc(client, "tools/list", headers=assertion(invalid)).status_code == 401
            )
        assert not calls
        assert rpc(client, "tools/list").status_code == 401
        proof = assertion(human(key))
        assert (
            "result-hello"
            in rpc(
                client,
                "tools/call",
                name="hello",
                arguments={},
                token="opaque",
                headers={**proof, "Cookie": "private=canary"},
            ).text
        )
        assert calls == [("one", "hello", {}, {})]
        assert (
            rpc(
                client, "tools/list", headers=assertion(human(key, "second"))
            ).status_code
            == 403
        )
        now[0] = 1020.0
        assert rpc(client, "tools/list", headers=proof).status_code == 200
        auth.revoke()
        assert rpc(client, "tools/list", headers=proof).status_code == 403
        assert len(calls) == 1
    for path in home.glob("*.json"):
        assert b"canary" not in path.read_bytes() and b"opaque" not in path.read_bytes()


def test_atomic_competition_and_persistence(key, home):
    now = [1000.0]
    auth = enrollment(key, now)
    auth.open_window(seconds=3, lease_expires=1009.0)
    barrier = threading.Barrier(2)

    def compete(name):
        contender = enrollment(key, now)
        barrier.wait(timeout=3)
        try:
            return contender.authenticate(headers(human(key, name)))[2]
        except PermissionError:
            return None

    with ThreadPoolExecutor(2) as pool:
        winners = [x for x in pool.map(compete, ("first", "second")) if x]
    assert len(winners) == 1
    assert (
        enrollment(key, now).authenticate(headers(human(key, winners[0])))[2]
        == winners[0]
    )
    with pytest.raises(PermissionError):
        auth.open_window(seconds=5, lease_expires=1009.0)
    auth.revoke()
    auth.open_window(seconds=3, lease_expires=1001.0)
    now[0] = 1001.0
    with pytest.raises(PermissionError):
        auth.authenticate(headers(human(key, "other")))
    now[0] = 1000.0
    with pytest.raises(PermissionError):
        auth.authenticate(headers(human(key, "other")))


def test_expiry_between_authentication_and_dispatch_does_not_issue_callback(key, home):
    now = [1000.0]
    auth = enrollment(key, now)
    auth.open_window(seconds=20, lease_expires=1100.0)
    calls = []
    helper, _ = catalog(calls)
    view = profile(helper, auth=auth)
    original = view._app

    async def expire_before_dispatch(scope, receive, send):
        if scope["type"] == "http":
            now[0] = 1010.0
        await original(scope, receive, send)

    view._app = expire_before_dispatch
    with client_for(view) as client:
        response = rpc(
            client,
            "tools/call",
            name="hello",
            arguments={},
            headers={"Cf-Access-Jwt-Assertion": human(key, exp=1010)},
        )
        assert not calls
        assert response.status_code == 403


@pytest.mark.parametrize("alternate", [False, True])
def test_overlapping_bound_reads_do_not_exclude_each_other(
    key, home, monkeypatch, alternate
):
    auth = enrollment(key, [1000.0])
    auth.record_pending = True
    auth.open_window(seconds=30, lease_expires=1100.0)
    assertion = human(key, common_name="alternate") if alternate else human(key)
    if alternate:
        with pytest.raises(PermissionError):
            auth.authenticate(headers(assertion))
        auth.approve_pending("first")
    else:
        auth.authenticate(headers(assertion))

    helper, _ = catalog([])
    before = auth._path.read_bytes()
    inside, release = threading.Event(), threading.Event()
    original = auth._read

    def pause_first_reader():
        state = original()
        if not inside.is_set():
            inside.set()
            assert release.wait(10)
        return state

    monkeypatch.setattr(auth, "_read", pause_first_reader)
    with client_for(profile(helper, auth=auth)) as client:

        def read(proof):
            return rpc(
                client, "tools/list", headers={"Cf-Access-Jwt-Assertion": proof}
            ).status_code

        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(read, assertion)
            try:
                assert inside.wait(10)
                assert read(assertion) == 200
                assert read(human(key, "other")) == 403
                if not alternate:
                    assert read(human(key, common_name="unapproved")) == 403
            finally:
                release.set()
            assert first.result(timeout=10) == 200
        assert auth._path.read_bytes() == before
        auth.revoke()
        assert read(assertion) == 403


def test_bound_read_rechecks_revocation_before_dispatch(key, home, monkeypatch):
    auth = enrollment(key, [1000.0])
    auth.open_window(seconds=30, lease_expires=1100.0)
    proof = human(key)
    auth.authenticate(headers(proof))
    calls = []
    helper, _ = catalog(calls)
    original = auth._read
    entered, release = threading.Event(), threading.Event()

    def stale_snapshot():
        state = original()
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        return state

    monkeypatch.setattr(auth, "_read", stale_snapshot)
    with client_for(profile(helper, auth=auth)) as client, ThreadPoolExecutor(
        1
    ) as pool:
        request = pool.submit(
            rpc,
            client,
            "tools/call",
            name="hello",
            arguments={},
            headers={"Cf-Access-Jwt-Assertion": proof},
        )
        try:
            assert entered.wait(10)
            enrollment(key, [1000.0]).revoke()
        finally:
            release.set()
        assert request.result(timeout=10).status_code == 403
    assert not calls
    assert auth.status()["phase"] == "revoked"

"""Local OAuth grant contracts. All credentials and endpoints are disposable."""

import base64
import datetime as dt
import json
import logging
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
import requests

from actions.server import _api_oauth2 as oauth
from actions.server._user_session import (
    COOKIE_SESSION_ID,
    datetime_to_iso,
    iso_to_datetime,
)


@pytest.mark.parametrize("epoch", [0, 1700000000, 1700000000.125])
def test_expiry_roundtrip(epoch):
    value = dt.datetime.fromtimestamp(epoch)
    assert datetime_to_iso(epoch) == value.isoformat()
    assert iso_to_datetime(datetime_to_iso(value)) == value


@pytest.mark.parametrize(
    "invalid", [True, "invalid", float("inf"), float("nan"), 10**30]
)
def test_invalid_expiry(invalid):
    with pytest.raises(ValueError, match="Invalid"):
        datetime_to_iso(invalid)


@pytest.mark.parametrize(
    "seconds,expected",
    [
        (3600, False),
        (601, False),
        (600, True),
        (10, True),
        (0, True),
        (-1, True),
        (-3600, True),
        (None, False),
    ],
)
@pytest.mark.parametrize("tz", [None, dt.timezone(dt.timedelta(hours=5))])
def test_refresh_window(monkeypatch, seconds, expected, tz):
    instant = 1700000000

    class FixedClock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(instant, tz)

    monkeypatch.setattr(dt, "datetime", FixedClock)
    monkeypatch.setattr(
        "actions.server._encryption.decrypt_simple", lambda value: value
    )
    grant = SimpleNamespace(
        refresh_token="renewable",
        expires_at=(
            dt.datetime.fromtimestamp(instant + seconds, tz).isoformat()
            if seconds is not None
            else ""
        ),
    )
    assert oauth._should_renew(grant) is expected
    grant.refresh_token = ""
    assert not oauth._should_renew(grant)


@pytest.mark.parametrize(
    "path",
    [
        "/oauth2/login",
        "/oauth2/status",
        "/oauth2/logout",
        "/oauth2/create-reference-id",
        "/actions/oauth2/",
        "/actions/oauth2",
    ],
)
def test_oauth_access_record(path):
    from actions.server._robo_utils.log_formatter import (
        UvicornAccessDisableOAuth2LogFilter,
    )

    marker = secrets.token_hex()
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("local", "GET", path + "?test=" + marker, "1.1", 400),
        None,
    )
    assert UvicornAccessDisableOAuth2LogFilter().filter(record)
    message = record.getMessage()
    assert path in message and "400" in message
    if marker in message:
        pytest.fail("OAuth access record contained private data")


@pytest.fixture
def issuer():
    import time

    marker = secrets.token_hex()
    state = SimpleNamespace(
        marker=marker,
        refreshes=0,
        exchanges=0,
        revoked=False,
        delivered=False,
        private=[marker],
        expiry=3600,
        renewable=True,
    )
    # Detect the marker inside an encoded context at any byte alignment.
    for offset in range(3):
        state.private.append(
            base64.b64encode(marker[offset : offset + 60].encode()).decode()
        )

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            auth = parse_qs(urlsplit(self.path).query)
            query = urlencode({"code": marker, "state": auth["state"][0]})
            self.send_response(302)
            self.send_header("Location", auth["redirect_uri"][0] + "?" + query)
            self.end_headers()

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/notify":
                state.delivered = json.loads(body)["access_token"] == marker + "0"
                self.send_response(200)
                self.end_headers()
                return
            form = parse_qs(body.decode())
            if "refresh_token" in form:
                state.refreshes += 1
                valid = form["refresh_token"] == [
                    marker + "renew" + str(state.refreshes - 1)
                ]
            else:
                state.exchanges += 1
                valid = (
                    form.get("code") == [marker]
                    and "code_verifier" in form
                    and form.get("redirect_uri") == [state.redirect]
                )
            if not valid or state.revoked:
                self.send_response(400)
                data = {"error": "invalid_grant", "error_description": marker}
            else:
                self.send_response(200)
                data = {
                    "token_type": "Bearer",
                    "access_token": marker + str(state.refreshes),
                    "refresh_token": marker + "renew" + str(state.refreshes),
                    "expires_at": int(time.time()) + 3600,
                }
                if state.expiry is None:
                    del data["expires_at"]
                elif isinstance(state.expiry, str):
                    data["expires_at"] = state.expiry
                if not state.renewable:
                    del data["refresh_token"]
                if not state.refreshes:
                    data["scope"] = "read"
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

    with HTTPServer(("127.0.0.1", 0), Provider) as server:
        state.url = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield state
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def runtime(tmp_path, issuer, monkeypatch):
    from actions.server._selftest import ActionServerProcess

    package = tmp_path / "local"
    package.mkdir()
    (package / "my_action.py").write_text(
        """
from typing import Literal
from actions import OAuth2Secret, action

@action
def consume(grant: OAuth2Secret[Literal["owned"], list[Literal["read"]]]) -> bool:
    '''Check the managed grant.'''
    return bool(grant.access_token)
"""
    )
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        json.dumps(
            {
                "oauth2Config": {
                    "providers": {
                        "owned": {
                            "mode": "custom",
                            "clientId": "local",
                            "authorizationEndpoint": issuer.url + "/authorize",
                            "tokenEndpoint": issuer.url + "/token",
                        }
                    }
                }
            }
        )
    )
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ROBOCORP_HOME", str(tmp_path / "rcc"))
    monkeypatch.setattr(logging.getLogger("urllib3"), "level", logging.WARNING)
    data = tmp_path / "runtime"
    data.mkdir()

    @contextmanager
    def start():
        process = ActionServerProcess(data)
        process.start(
            cwd=package,
            actions_sync=True,
            db_file="server.db",
            max_processes=1,
            timeout=30,
            verbose="",
            additional_args=["--address=127.0.0.1", "--oauth2-settings", str(settings)],
        )
        try:
            yield f"http://{process.host}:{process.port}"
        finally:
            process.stop()
            _private(process.get_stdout() + process.get_stderr(), issuer)
            logs = "".join(
                log.read_text(encoding="utf-8") for log in data.glob("server_log.txt*")
            )
            _private(logs, issuer)
            assert "/oauth2/" in logs

    return start


def _private(text, issuer):
    raw = text.encode("utf-8") if isinstance(text, str) else text
    if any(value.encode("utf-8") in raw for value in issuer.private):
        pytest.fail("OAuth data in diagnostic output")


@pytest.mark.integration_test
@pytest.mark.parametrize("external", [False, True])
def test_local_grant(runtime, issuer, tmp_path, external):
    with runtime() as base, requests.Session() as browser:
        assert browser.get(base + "/actions/local", timeout=5).status_code == 200
        params = {"provider": "owned", "scopes": "read"}
        status = {"provide_access_token": True, "refresh_tokens": True}
        if external:
            ref = requests.get(base + "/oauth2/create-reference-id", timeout=5).json()[
                "reference_id"
            ]
            issuer.private.append(ref)
            params.update(reference_id=ref, callback_url=issuer.url + "/notify")
            status["reference_id"] = ref
        login = browser.get(
            base + "/oauth2/login", params=params, allow_redirects=False, timeout=5
        )
        assert login.status_code == 307
        auth = parse_qs(urlsplit(login.headers["Location"]).query)
        issuer.redirect = base + "/actions/oauth2/"
        assert auth["redirect_uri"] == [issuer.redirect]
        issuer.private.append(auth["state"][0])
        authorized = browser.get(
            login.headers["Location"], allow_redirects=False, timeout=5
        )
        callback = authorized.headers["Location"]
        if external:
            callback = callback.replace("/actions/oauth2/?", "/actions/oauth2?")
        other = requests.get(callback, allow_redirects=False, timeout=5)
        assert other.status_code == 400
        _private(other.text, issuer)
        assert issuer.exchanges == 0
        done = browser.get(callback, allow_redirects=False, timeout=5)
        assert done.status_code == 200
        assert "window.opener.finishOAuth2()" in done.text
        assert "This window may now be closed." in done.text
        replay = browser.get(callback, timeout=5)
        assert replay.status_code == 400
        _private(replay.text, issuer)
        assert issuer.exchanges == 1
        assert issuer.delivered == external
        info = browser.get(base + "/oauth2/status", params=status, timeout=5).json()[
            "owned"
        ]
        assert bool(info["access_token"]) == external
        assert info["scopes"] == ["read"]
        assert issuer.refreshes == 0
        if not external:
            ref = browser.cookies[COOKIE_SESSION_ID]
            issuer.private.append(ref)
        else:
            forced = browser.get(
                base + "/oauth2/status",
                params=dict(status, force_refresh=True),
                timeout=5,
            )
            assert forced.status_code == 200
            assert issuer.refreshes == 1

    with sqlite3.connect(tmp_path / "runtime/server.db") as db:
        assert db.execute("SELECT count(*) FROM o_auth2_user_data").fetchone() == (1,)
        db.execute(
            "UPDATE o_auth2_user_data SET expires_at = ?", ("2020-01-01T12:00:00",)
        )
    with runtime() as base, requests.Session() as client:
        client.cookies.set(COOKIE_SESSION_ID, ref)
        run = client.post(base + "/api/actions/local/consume/run", json={}, timeout=20)
        assert run.status_code == 200 and run.json() is True
        assert issuer.refreshes == 1 + external
        info = client.get(base + "/oauth2/status", params=status, timeout=5).json()[
            "owned"
        ]
        assert info["scopes"] == ["read"]
        assert issuer.refreshes == 1 + external
    if external:
        with runtime() as base, requests.Session() as client:
            info = client.get(base + "/oauth2/status", params=status, timeout=5).json()[
                "owned"
            ]
            if info["access_token"] != issuer.marker + "2":
                pytest.fail("Stale grant after restart")
            issuer.revoked = True
            rejected = client.get(
                base + "/oauth2/status",
                params=dict(status, force_refresh=True),
                timeout=5,
            )
            assert rejected.status_code == 400 and "reconnect" in rejected.text.lower()
            _private(rejected.text, issuer)
            assert (
                client.get(base + "/oauth2/status", params=status, timeout=5).json()
                == {}
            )
            assert issuer.refreshes == 3
    with sqlite3.connect(tmp_path / "runtime/server.db") as db:
        assert db.execute("SELECT inputs FROM run").fetchall() == [("{}",)]
    artifacts = tmp_path / "runtime/artifacts"
    assert list(artifacts.rglob("output.robolog"))
    for file in artifacts.rglob("*"):
        if file.is_file():
            raw = file.read_bytes()
            _private(raw, issuer)
            if file.name == "log.html":
                from actions._logging._log_formatting import (
                    pretty_format_logs_from_log_html_contents,
                )

                _private(
                    pretty_format_logs_from_log_html_contents(raw.decode("utf-8")),
                    issuer,
                )


@pytest.mark.integration_test
def test_grant_failures_and_recovery(runtime, issuer):
    with runtime() as base, requests.Session() as browser:
        params = {"provider": "owned", "scopes": "read"}
        for path, query, expected in [
            ("/oauth2/status", {"reference_id": issuer.marker}, 400),
            ("/oauth2/logout", dict(params, reference_id=issuer.marker), 400),
            ("/oauth2/status", {"refresh_tokens": issuer.marker}, 422),
            (
                "/oauth2/login",
                dict(params, callback_url="https://127.invalid/" + issuer.marker),
                400,
            ),
            (
                "/oauth2/login",
                dict(
                    params,
                    callback_url="https://127.0.0.1@example.invalid/" + issuer.marker,
                ),
                400,
            ),
            ("/actions/oauth2/", {"state": issuer.marker, "code": issuer.marker}, 400),
        ]:
            response = browser.get(
                base + path, params=query, timeout=5, allow_redirects=False
            )
            assert response.status_code == expected
            _private(response.text, issuer)

        issuer.redirect = base + "/actions/oauth2/"

        def exchange():
            login = browser.get(
                base + "/oauth2/login", params=params, allow_redirects=False, timeout=5
            )
            auth = parse_qs(urlsplit(login.headers["Location"]).query)
            issuer.private.append(auth["state"][0])
            return browser.get(
                auth["redirect_uri"][0],
                params={"state": auth["state"][0], "code": issuer.marker},
                timeout=5,
            )

        issuer.expiry = issuer.marker
        failed = exchange()
        assert failed.status_code == 400
        _private(failed.text, issuer)
        assert browser.get(base + "/oauth2/status", timeout=5).json() == {}
        issuer.expiry = None
        issuer.renewable = False
        assert exchange().status_code == 200
        status = browser.get(
            base + "/oauth2/status",
            params={"refresh_tokens": True, "force_refresh": True},
            timeout=5,
        )
        assert status.json()["owned"]["expires_at"] == ""
        assert issuer.refreshes == 0
        assert (
            browser.get(base + "/oauth2/logout", params=params, timeout=5).status_code
            == 200
        )
        assert browser.get(base + "/oauth2/status", timeout=5).json() == {}


def test_unusable_stored_grant():
    for expiry in ("invalid", "2020-01-01T00:00:00"):
        grant = SimpleNamespace(
            user_session_id="local", refresh_token="", expires_at=expiry
        )
        with pytest.raises(RuntimeError, match="Reconnect"):
            oauth.refresh_tokens("local", [grant])


def test_expired_session_removes_only_its_own_grant():
    from starlette.requests import Request

    from actions.server._models import OAuth2UserData, UserSession, create_db
    from actions.server._user_session import SessionScopeContext, create_user_session

    with create_db(":memory:") as db:
        expired = create_user_session(external=False)
        other = create_user_session(external=True)
        with db.transaction():
            expired.created_at = expired.accessed_at = "2020-01-01T00:00:00"
            db.update(expired, "created_at", "accessed_at")
            for owner in (expired, other):
                db.insert(OAuth2UserData(owner.id, "local", "", "", "", "Bearer", ""))
        cookie = f"{COOKIE_SESSION_ID}={expired.id}".encode()
        request = Request({"type": "http", "headers": [(b"cookie", cookie)]})
        replacement = SessionScopeContext(request)
        assert replacement.session_id not in {expired.id, other.id}
        assert {s.id for s in db.all(UserSession)} == {replacement.session_id, other.id}
        assert [g.user_session_id for g in db.all(OAuth2UserData)] == [other.id]

from io import BytesIO
from urllib.error import HTTPError

import pytest

from actions.inbound_email import MailError, OAuth

BASE = "https://gmail.googleapis.com/gmail/v1/users/me"


def test_oauth_one_refresh_no_redirect_or_token_leak(monkeypatch):
    attempts = []

    def open_request(self, request, timeout):
        attempts.append(request.get_header("Authorization"))
        if len(attempts) == 1:
            raise HTTPError(request.full_url, 401, "private", {}, BytesIO())
        return BytesIO(b"synthetic")

    monkeypatch.setattr("urllib.request.OpenerDirector.open", open_request)
    http = OAuth("gmail", lambda: "private-value", refresh=lambda: "fresh-value")
    assert http("GET", BASE + "/profile") == b"synthetic"
    assert attempts == ["Bearer private-value", "Bearer fresh-value"]
    assert "private-value" not in repr(http)
    for url in [
        "http://gmail.googleapis.com/gmail/v1/users/me/profile",
        "https://graph.microsoft.com/v1.0/me/messages",
        "https://gmail.googleapis.com@elsewhere.test/private",
        "https://elsewhere.test/gmail/v1/users/me/profile",
    ]:
        with pytest.raises(MailError, match="invalid_request"):
            http("GET", url)
    with pytest.raises(MailError, match="invalid_request"):
        http("POST", BASE + "/messages/send", body={})
    assert len(attempts) == 2


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "unauthorized"),
        (403, "forbidden"),
        (404, "not_found"),
        (410, "gone"),
        (429, "rate_limited"),
        (503, "disconnected"),
        (302, "invalid_response"),
    ],
)
def test_normalizes_transport_failures(status, code, monkeypatch, caplog):
    def fail(self, request, timeout):
        raise HTTPError(
            request.full_url, status, "private", {"Retry-After": "31"}, BytesIO(b"private")
        )

    monkeypatch.setattr("urllib.request.OpenerDirector.open", fail)
    with pytest.raises(MailError, match=code) as exc:
        OAuth("gmail", lambda: "private")("GET", BASE + "/history")
    assert exc.value.retry_after == 31
    assert "private" not in caplog.text + repr(exc.value)


def test_token_source_failure_is_safe(monkeypatch):
    def broken():
        raise ValueError("private-token")

    with pytest.raises(MailError, match="unauthorized") as exc:
        OAuth("gmail", broken)("GET", BASE + "/profile")
    assert "private" not in str(exc.value)

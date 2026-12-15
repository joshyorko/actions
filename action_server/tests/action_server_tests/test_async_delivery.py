import asyncio
import json
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError

from actions.server import _actions_run as runs
from actions.server._robo_utils import run_in_thread


@pytest.fixture
def admission(monkeypatch):
    artifacts = Mock(return_value="run")
    create = Mock()
    monkeypatch.setattr(runs, "_create_run_artifacts_dir", artifacts)
    monkeypatch.setattr(runs, "_create_run", create)
    return artifacts, create


def runner(timeout=0, callback="http://127.0.0.1/"):
    return runs._ActionsRunner(
        Mock(),
        Mock(),
        {},
        {},
        Mock(),
        Mock(),
        {},
        runs.ResponseHandler(Response()),
        {
            runs.HEADER_ACTIONS_ASYNC_CALLBACK: callback,
            runs.HEADER_ACTIONS_REQUEST_ID: "request",
            runs.HEADER_ACTIONS_ASYNC_TIMEOUT: str(timeout),
        },
        {},
        0,
    )


@pytest.mark.parametrize("status", [200, 201, 202, 204, 299, 302, 400, 429, 500])
def test_receiver_acknowledgement(admission, status, monkeypatch):
    received = []
    done = Event()

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(
                (
                    self.headers[runs.HEADER_ACTION_SERVER_RUN_ID],
                    self.headers[runs.HEADER_ACTIONS_REQUEST_ID],
                    json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                )
            )
            self.send_response(status)
            self.end_headers()
            if len(received) == (1 if status < 300 else 3):
                done.set()

    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            action = runner(callback=f"http://127.0.0.1:{server.server_port}/")
            # Ensure the response decision precedes worker completion.
            release = Event()

            def work():
                assert release.wait(5)
                return {"ok": True}

            monkeypatch.setattr(action, "_run_action_impl", work)
            assert action.run_in_thread() == "async-return"
            release.set()
            assert action._future.result(5) == {"ok": True}
            assert done.wait(3)
            assert received == [(action._run_id, "request", {"ok": True})] * (
                1 if status < 300 else 3
            )
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("timeout", [0, 1])
def test_completion_before_async_commit(admission, monkeypatch, timeout):
    import actions_http

    action = runner(timeout)
    posted = Event()
    post = Mock(side_effect=lambda *a, **kw: (posted.set(), Mock(status=200))[1])
    monkeypatch.setattr(actions_http, "post", post)
    monkeypatch.setattr(action, "_run_action_impl", lambda: "result")
    original = run_in_thread.run_in_thread

    def controlled(target):
        if target != action._run_action:
            return original(target)
        future = Future()
        if timeout:

            def late_result(seconds=None):
                if seconds is not None:
                    future.set_result(target())
                    raise TimeoutError()
                return Future.result(future)

            future.result = late_result
        else:
            future.set_result(target())
        return future

    monkeypatch.setattr(run_in_thread, "run_in_thread", controlled)
    assert action.run_in_thread() == "async-return"
    assert posted.wait(2)
    post.assert_called_once()


@pytest.mark.parametrize(
    "body",
    [
        {"body": {"n": "bad"}},
        {"body": {"n": 1}, "authorization": "body"},
        {"body": {"n": 1}, "X-Action-Invocation-Context": "forged"},
        {"body": {"n": 1}, "x-actions-async-callback": "ignored"},
        {"body": {"n": 1}, "x-action-context": []},
        [],
    ],
)
def test_rejected_before_admission(admission, monkeypatch, body):
    action = SimpleNamespace(
        input_schema='{"type":"object","properties":{"n":{"type":"integer"}}}',
        output_schema="{}",
    )
    route, _, _ = runs.generate_func_from_action(Mock(), action, "test")
    monkeypatch.setattr(runs._ActionsRunner, "_run_action_impl", lambda self: None)

    async def receive():
        return {"type": "http.request", "body": json.dumps(body).encode()}

    request = Request(
        {"type": "http", "headers": [(b"x-action-invocation-context", b"{}")]}, receive
    )
    with pytest.raises(RequestValidationError):
        asyncio.run(route(Response(), request))
    for operation in admission:
        operation.assert_not_called()

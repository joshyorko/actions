"""Independent qualification of decision replay and failure retention."""

import json

import pytest
from action_server_tests import test_decisions as fixtures
from action_server_tests.test_decisions import composed, request

from actions.server.decisions.openai import (
    HostedPolicy,
    OpenAIDecisionsProvider,
    ProviderFailure,
)
from actions.server.decisions.service import Binding, DecisionService
from actions.server.foundry.models import FoundryRequest


def _openai_payload(choice="invoice"):
    return {
        "model": "gpt-6-luna",
        "answers": [
            {
                "type": "choice",
                "name": "document",
                "choice": choice,
                "confidence": 0.9,
                "probabilities": [
                    {
                        "value": "invoice",
                        "probability": 0.9 if choice == "invoice" else 0.05,
                    },
                    {"value": "credit_note", "probability": 0.05},
                    {
                        "value": "other",
                        "probability": 0.05 if choice == "invoice" else 0.9,
                    },
                ],
            }
        ],
        "usage": {
            "input_tokens": 42,
            "input_tokens_details": {"cached_tokens": 2, "cache_write_tokens": 3},
            "output_tokens": 7,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 49,
        },
    }


class _TransportResponse:
    status_code = 200

    def __init__(self, payload, *, request_id="req-synthetic-383"):
        self.payload = payload
        self.headers = {"x-request-id": request_id}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def iter_content(self, size):
        assert size == 1
        yield json.dumps(self.payload).encode()


class _TransportSession:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []
        self.trust_env = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return _TransportResponse(self.payload)


def _openai_service(reviewed, monkeypatch, payload, **policy_updates):
    _, _, _, reviews, _, scope, _, _ = reviewed
    transport = _TransportSession(payload)
    monkeypatch.setattr(
        "actions.server.decisions.openai.requests.Session", lambda: transport
    )
    policy = HostedPolicy(
        enabled=True,
        secret_ref="synthetic-key",
        project_id="proj_synthetic_383",
        **policy_updates,
    )
    provider = OpenAIDecisionsProvider(policy, lambda _: "synthetic-secret")
    binding = Binding(
        policy_revision=request().policy_revision,
        provider_revision=provider.identity,
        model=policy.model,
    )
    service = DecisionService(
        reviews, {DecisionService.scope_key(scope): (binding, provider)}
    )
    return service, transport, provider


def test_native_openai_transport_produces_durable_review_receipt(reviewed, monkeypatch):
    _, _, _, _, actor, scope, handle, _ = reviewed
    service, transport, _ = _openai_service(reviewed, monkeypatch, _openai_payload())

    receipt = service.evaluate(actor, scope, handle, request(), "synthetic-openai")

    assert receipt.result.answers[0].choice == "invoice"
    assert receipt.result.request_id == "req-synthetic-383"
    assert receipt.result.usage.model_dump() == {
        "input_tokens": 42,
        "output_tokens": 7,
        "cached_tokens": 2,
        "cache_write_tokens": 3,
    }
    assert receipt.recommendation == "NEEDS_REVIEW"
    resolved = service.reviews.decide(actor, scope, receipt.review, "reject")
    assert resolved.state == "rejected"
    assert service.read(actor, scope, handle, receipt.receipt_id) == receipt
    assert len(transport.calls) == 1
    url, kwargs = transport.calls[0]
    assert url == "https://api.openai.com/v1/decisions"
    assert kwargs["allow_redirects"] is False
    assert kwargs["headers"]["OpenAI-Project"] == "proj_synthetic_383"
    assert kwargs["headers"]["Authorization"] == "Bearer synthetic-secret"
    assert json.loads(kwargs["data"])["model"] == "gpt-6-luna"


@pytest.mark.parametrize(
    "payload,policy_updates,expected",
    [
        (
            {
                "model": "gpt-6-luna",
                "answers": [{"type": "refusal", "name": "document"}],
            },
            {},
            "refusal",
        ),
        (
            {
                **_openai_payload(),
                "answers": [
                    {
                        **_openai_payload()["answers"][0],
                        "probabilities": [
                            {"value": "invoice", "probability": 0.8},
                            {"value": "credit_note", "probability": 0.05},
                            {"value": "other", "probability": 0.05},
                        ],
                    }
                ],
            },
            {},
            "invalid_response",
        ),
        (_openai_payload(), {"max_input_bytes": 1}, "input_budget_exceeded"),
        (_openai_payload(), {"max_response_bytes": 1}, "response_budget_exceeded"),
    ],
)
def test_native_openai_failures_are_retained_without_fallback(
    reviewed, monkeypatch, payload, policy_updates, expected
):
    db, _, _, reviews, actor, scope, handle, _ = reviewed
    service, transport, provider = _openai_service(
        reviewed, monkeypatch, payload, **policy_updates
    )
    with pytest.raises(ProviderFailure, match=f"^{expected}$"):
        service.evaluate(actor, scope, handle, request(), "synthetic-openai-failure")

    rows = db.all(FoundryRequest, where="operation=?", values=["decisions/v1"])
    assert len(rows) == 1
    assert json.loads(rows[0].result_json)["code"] == expected
    assert len(transport.calls) == (0 if expected == "input_budget_exceeded" else 1)
    assert provider.identity.startswith("openai-decisions/rest-v1/gpt-6-luna")
    assert reviews.queue(scope).list_items() == []


def test_native_openai_timeout_is_retained_without_retry(reviewed, monkeypatch):
    db, _, _, reviews, actor, scope, handle, _ = reviewed
    service, transport, _ = _openai_service(
        reviewed, monkeypatch, _openai_payload(), timeout_seconds=1
    )
    clock = [0.0]

    class SlowResponse(_TransportResponse):
        def iter_content(self, size):
            for byte in json.dumps(self.payload).encode():
                clock[0] += 0.2
                yield bytes([byte])

    transport.post = lambda url, **kwargs: (
        transport.calls.append((url, kwargs)) or SlowResponse(transport.payload)
    )
    monkeypatch.setattr(
        "actions.server.decisions.openai.time.monotonic", lambda: clock[0]
    )

    with pytest.raises(ProviderFailure, match="^time_budget_exceeded$"):
        service.evaluate(actor, scope, handle, request(), "synthetic-openai-timeout")

    rows = db.all(FoundryRequest, where="operation=?", values=["decisions/v1"])
    assert len(rows) == 1
    assert json.loads(rows[0].result_json)["code"] == "time_budget_exceeded"
    assert len(transport.calls) == 1
    assert reviews.queue(scope).list_items() == []


reviewed = fixtures.reviewed
provider = fixtures.provider


def test_exact_input_replay_and_changed_delivery(reviewed):
    _, _, _, _, actor, scope, handle, _ = reviewed
    service, stub = composed(reviewed)
    first = service.evaluate(actor, scope, handle, request(), "delivery-a")
    restarted = DecisionService(service.reviews, service.bindings)
    assert restarted.evaluate(actor, scope, handle, request(), "delivery-b") == first
    with pytest.raises(ProviderFailure, match="changed_input"):
        restarted.evaluate(
            actor,
            scope,
            handle,
            request().model_copy(update={"evidence": "different"}),
            "delivery-a",
        )
    assert stub.calls == 1


def test_provider_exception_is_sanitized_in_exception_and_retained_record(reviewed):
    db, _, _, _, actor, scope, handle, _ = reviewed
    service, stub = composed(reviewed)
    marker = "sensitive-provider-message-363"

    def fail():
        raise RuntimeError(marker)

    stub.hook = fail
    for delivery in ("first", "second"):
        with pytest.raises(ProviderFailure) as error:
            service.evaluate(actor, scope, handle, request(), delivery)
        assert str(error.value) == "provider_unavailable"
        assert marker not in str(error.value)
    rows = db.all(FoundryRequest, where="operation=?", values=["decisions/v1"])
    assert len(rows) == 1
    assert marker not in rows[0].result_json
    assert stub.calls == 1

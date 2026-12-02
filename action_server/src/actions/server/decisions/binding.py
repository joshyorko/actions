"""Shared provider identity and binding for Decisions composition."""

from typing import Protocol

from pydantic import Field

from actions.server.run_outputs.service import _canonical, _key
from actions.server.run_outputs.types import CanvasResultScope

from .models import DecisionInput, Digest, ProviderResult, Value


class Provider(Protocol):
    identity: str

    def evaluate(self, request: DecisionInput) -> ProviderResult:
        ...


class Binding(Value):
    policy_revision: Digest
    provider_revision: str = Field(min_length=1, max_length=128)
    model: str = Field(min_length=1, max_length=128)


def scope_key(scope: CanvasResultScope) -> str:
    return _key(
        "actions.decisions/scope/v1",
        _canonical(scope.model_dump(mode="json"), 65536),
    )

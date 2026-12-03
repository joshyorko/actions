"""Operator-owned configuration for the existing claimed Decisions service."""

import os
import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, model_validator

from actions.server._local_authorization import _owned
from actions.server.deployments.ids import WorkspaceId
from actions.server.foundry.provider_catalog import _private
from actions.server.managed_work_items.composite import CompositeManagedWorkItemsService
from actions.server.managed_work_items.contracts import QueueRef

from .binding import Binding, Provider
from .fixtures import SyntheticClaimedProvider
from .models import DecisionInput, Digest, Question, Value
from .openai import HostedPolicy, OpenAIDecisionsProvider, ProviderFailure
from .projection import EvidenceProjection
from .work_items import ClaimedDecisionService, ManagedBinding, _digest

CONFIG_ENV = "ACTIONS_DECISIONS_CONFIG"


class Fixture(Value):
    kind: Literal["fixture"]


class OpenAI(Value):
    kind: Literal["openai"]
    policy: HostedPolicy

    @model_validator(mode="after")
    def validate_reference(self):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", self.policy.secret_ref):
            raise ValueError("simple private secret reference required")
        if self.policy.project_id is None:
            raise ValueError("explicit hosted project required")
        return self


class Config(Value):
    schema_version: Literal["actions.claimed-decisions-config/v1"]
    queue: QueueRef
    policy_revision: Digest
    questions: tuple[Question, ...] = Field(min_length=1, max_length=16)
    projection: EvidenceProjection
    provider: Annotated[Fixture | OpenAI, Field(discriminator="kind")]

    @model_validator(mode="after")
    def validate_questions(self):
        DecisionInput(
            evidence="{}",
            questions=self.questions,
            policy_revision=self.policy_revision,
        )
        return self


def _read_private(path: Path, limit: int) -> bytes:
    _owned(path.parent, directory=True)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        _private(os.fstat(stream.fileno()), directory=False)
        raw = stream.read(limit + 1)
    if not 0 < len(raw) <= limit:
        raise ValueError("bounded private file required")
    return raw


def load_claimed_decisions(
    managed: CompositeManagedWorkItemsService, workspace: WorkspaceId, filename: str
) -> ClaimedDecisionService:
    path = Path(filename)
    config = Config.model_validate_json(_read_private(path, 65536))
    if config.queue.workspace_id != workspace:
        raise ProviderFailure("workspace_mismatch")
    provider: Provider
    model: str
    if isinstance(config.provider, OpenAI):
        policy = config.provider.policy
        if not policy.enabled:
            raise ProviderFailure("egress_disabled")

        def resolve_secret(reference: str) -> str | None:
            try:
                return (
                    _read_private(path.with_name(reference + ".secret"), 4096)
                    .decode()
                    .rstrip("\r\n")
                )
            except (OSError, ValueError):
                return None

        if not resolve_secret(policy.secret_ref):
            raise ProviderFailure("credential_unavailable")
        provider = OpenAIDecisionsProvider(policy, resolve_secret)
        model = policy.model
    else:
        provider = SyntheticClaimedProvider()
        model = SyntheticClaimedProvider.model
    binding = Binding(
        policy_revision=config.policy_revision,
        provider_revision=provider.identity,
        model=model,
    )
    return ClaimedDecisionService(
        managed,
        {},
        generic=ManagedBinding(
            config.queue,
            binding,
            provider,
            config.questions,
            config.projection,
            _digest(config.model_dump(mode="json")),
        ),
    )

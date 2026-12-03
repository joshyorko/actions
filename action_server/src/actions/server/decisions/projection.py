"""An operator allowlist for bounded scalar fields of an admitted input."""

import re
from typing import Annotated, Literal

from pydantic import Field, model_validator

from actions.server.managed_work_items.api import ManagedError

from .models import Digest, Value

_FieldName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
_EnumValue = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")]
_Int = Annotated[int, Field(ge=-1_000_000_000, le=1_000_000_000)]


class BooleanField(Value):
    kind: Literal["boolean"]


class EnumField(Value):
    kind: Literal["enum"]
    values: tuple[_EnumValue, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def unique_values(self):
        if len(set(self.values)) != len(self.values):
            raise ValueError("enum values must be unique")
        return self


class IntegerField(Value):
    kind: Literal["integer"]
    minimum: _Int
    maximum: _Int

    @model_validator(mode="after")
    def ordered_bounds(self):
        if self.minimum > self.maximum:
            raise ValueError("ordered integer bounds required")
        return self


class DigestField(Value):
    kind: Literal["digest"]


_Field = Annotated[
    BooleanField | EnumField | IntegerField | DigestField, Field(discriminator="kind")
]


class EvidenceProjection(Value):
    revision: Digest
    fields: dict[_FieldName, _Field] = Field(min_length=1, max_length=32)

    def project(self, inputs: dict) -> dict:
        projected = {}
        for name, rule in self.fields.items():
            value = inputs.get(name)
            if isinstance(rule, BooleanField):
                valid = isinstance(value, bool)
            elif isinstance(rule, EnumField):
                valid = isinstance(value, str) and value in rule.values
            elif isinstance(rule, IntegerField):
                valid = (
                    isinstance(value, int)
                    and not isinstance(value, bool)
                    and rule.minimum <= value <= rule.maximum
                )
            else:
                valid = (
                    isinstance(value, str)
                    and re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None
                )
            if not valid:
                raise ManagedError("changed_input")
            projected[name] = value
        return projected

"""Optional LangChain integration for local synthetic advisory evaluation."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Any, Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .intent_classification import IntentClass
from .policy_activation import Pin, PolicyStore
from .policy_snapshot import PolicySnapshot
from .runtime_governance import RuntimeState

_DOMAIN = b'CFA-langchain-advisory-v1\x00'
_TOOL_NAME = 'cfa_advisory_preflight'
_NAME = r'^[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}$'
_State = Literal[tuple(state.value for state in RuntimeState)]


def _identifier(value: str) -> str:
    if type(value) is not str or re.fullmatch(_NAME, value) is None:
        raise ValueError('Expected a 1–128 character ASCII identifier')
    return value


@dataclass(frozen=True, slots=True)
class AdvisoryFacts:
    actor_identity_ok: bool
    approval_token_present: bool
    solvency_ok: bool
    reputation_tier: str

    def __post_init__(self) -> None:
        for flag in (self.actor_identity_ok, self.approval_token_present,
                     self.solvency_ok):
            if type(flag) is not bool:
                raise TypeError('Advisory flags must be exact booleans')
        _identifier(self.reputation_tier)


class _StrictObject(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True,
                              revalidate_instances='always')

    @model_validator(mode='before')
    @classmethod
    def exact_object(cls, value: Any) -> dict[str, Any]:
        if (type(value) is not dict or len(value) != len(cls.model_fields)
                or any(type(k) is not str for k in value)
                or value.keys() != cls.model_fields.keys()):
            raise ValueError('Expected a plain dictionary with exactly the required keys')
        return value


class AdvisoryProposal(_StrictObject):
    """A proposed transition supplied by the caller."""

    current_state: _State
    requested_next_state: _State
    intent_class: IntentClass
    tool_name: str = Field(min_length=1, max_length=128, pattern=_NAME)

    @field_validator('*', mode='before')
    @classmethod
    def exact_string(cls, value: Any) -> str:
        if type(value) is not str or not 1 <= len(value) <= 128:
            raise ValueError('Expected a bounded plain string')
        return value

    @field_validator('tool_name')
    @classmethod
    def valid_name(cls, value: str) -> str:
        return _identifier(value)


class _ToolCall(_StrictObject):
    """Transport metadata is validated separately from the public proposal."""

    type: Literal['tool_call']
    name: Literal['cfa_advisory_preflight']
    id: str
    args: AdvisoryProposal

    @field_validator('type', 'name', 'id', mode='before')
    @classmethod
    def exact_identifier(cls, value: Any) -> str:
        return _identifier(value)

    @field_validator('args', mode='before')
    @classmethod
    def plain_args(cls, value: Any) -> dict[str, Any]:
        if type(value) is not dict:
            raise ValueError('Expected a plain proposal dictionary')
        return value


def _plain_input(value: Any) -> dict[str, Any]:
    if type(value) is not dict:
        from pydantic import ValidationError

        raise ValidationError.from_exception_data('AdvisoryProposal', [{
            'type': 'value_error', 'loc': (), 'input': value,
            'ctx': {'error': ValueError('Expected a plain dictionary')},
        }])
    return value


def _invocation(value: Any) -> dict[str, Any]:
    # Validate before the SDK extracts args, discards outer fields or copies args.
    value = _plain_input(value)
    if 'type' in value:
        return _ToolCall.model_validate(value).model_dump()
    return AdvisoryProposal.model_validate(value).model_dump()


def _run_input(value: Any, tool_call_id: str | None) -> dict[str, str]:
    # BaseTool.run/arun receive unpacked arguments and may also be called directly.
    if tool_call_id is not None:
        _identifier(tool_call_id)
    return AdvisoryProposal.model_validate(_plain_input(value)).model_dump()


class _AdvisoryTool(StructuredTool):
    """Validate each public entry point before SDK callbacks or unpacking."""

    @property
    def tool_call_schema(self) -> type[BaseModel]:
        return AdvisoryProposal

    def invoke(self, input: Any, config=None, **kwargs: Any) -> Any:
        return super().invoke(_invocation(input), config=config, **kwargs)

    async def ainvoke(self, input: Any, config=None, **kwargs: Any) -> Any:
        return await super().ainvoke(_invocation(input), config=config, **kwargs)

    def run(self, tool_input: Any, *args: Any, tool_call_id: str | None = None,
            **kwargs: Any) -> Any:
        proposal = _run_input(tool_input, tool_call_id)
        return super().run(proposal, *args, tool_call_id=tool_call_id, **kwargs)

    async def arun(self, tool_input: Any, *args: Any,
                   tool_call_id: str | None = None, **kwargs: Any) -> Any:
        proposal = _run_input(tool_input, tool_call_id)
        return await super().arun(proposal, *args, tool_call_id=tool_call_id, **kwargs)


def build_advisory_tool(*, store: PolicyStore, snapshot: PolicySnapshot,
                        pin: Pin, principal: str,
                        facts: AdvisoryFacts) -> StructuredTool:
    """Bind owner-selected policy and synthetic facts outside the caller schema."""
    if (type(store) is not PolicyStore or type(snapshot) is not PolicySnapshot
            or type(pin) is not Pin or type(facts) is not AdvisoryFacts):
        raise TypeError('Expected exact owner configuration types')
    _identifier(principal)
    store.read(snapshot=snapshot, pin=pin)

    def advise(**kwargs: Any) -> dict[str, Any]:
        proposal = AdvisoryProposal.model_validate(kwargs)
        request = proposal.model_dump()
        trusted = asdict(facts)
        selected = store.evaluate(
            snapshot=snapshot, pin=pin,
            current_state=RuntimeState(proposal.current_state),
            requested_next_state=RuntimeState(proposal.requested_next_state),
            intent_class=proposal.intent_class, tool_name=proposal.tool_name,
            **trusted,
        )
        decision = selected.evaluation.decision
        receipt = {
            'pin': asdict(selected.pin),
            'status': decision.status,
            'next_state': decision.next_state.value,
            'human_review_required': decision.human_review_required,
            'authorized': False,
        }
        payload = {'request': request, 'principal': principal,
                   'facts': trusted, 'receipt': receipt}
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=True,
                               separators=(',', ':'), allow_nan=False).encode('ascii')
        return {**receipt, 'digest': hashlib.sha256(_DOMAIN + canonical).hexdigest()}

    return _AdvisoryTool.from_function(
        func=advise,
        name=_TOOL_NAME,
        description=('Evaluate a synthetic proposed transition for advisory purposes only. '
                     'No authentication, authorization, state change or tool dispatch.'),
        args_schema=AdvisoryProposal,
    )

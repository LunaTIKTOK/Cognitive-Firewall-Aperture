"""Explicitly provisioned, immutable policy packs for advisory preflight."""

from __future__ import annotations

import hashlib
import json
import stat
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterator, Mapping, Sequence, cast, get_args

from .intent_classification import IntentClass
from .runtime_governance import (
    ConstraintLevel,
    GovernanceDecision,
    RuntimeState,
    evaluate_runtime_governance,
)

MAX_PACKS = 64
MAX_TOTAL_BYTES = 4 * 1024 * 1024
MAX_RULES = 4096

_STATES = frozenset(state.value for state in RuntimeState)
_INTENTS = frozenset(get_args(IntentClass))
_LEVELS = frozenset(get_args(ConstraintLevel))
_PACK_KEYS = frozenset({'pack', 'version', 'description', 'rules'})
_RULE_KEYS = frozenset({
    'id', 'level', 'applies_in_states', 'allowed_next_states',
    'intent_classes', 'violation_type', 'required_action',
    'human_review_required', 'required_fields',
})


class PolicyError(ValueError):
    """The requested snapshot could not be provisioned safely."""


@dataclass(frozen=True, slots=True)
class _CompiledRule:
    id: str
    level: ConstraintLevel
    violation_type: str
    required_action: str
    human_review_required: bool
    required_fields: tuple[str, ...]


@dataclass(frozen=True, slots=True, init=False)
class PolicySnapshot:
    """An owner-created snapshot. Retain and replace references explicitly."""

    revision: str
    _rules: tuple[_CompiledRule, ...]
    _current: Mapping[str, int]
    _next: Mapping[str, int]
    _intent: Mapping[str, int]

    def __init__(self, pack_paths: Sequence[str | Path]) -> None:
        if hasattr(self, 'revision'):
            raise PolicyError('Cannot reinitialize a policy snapshot')
        if not isinstance(pack_paths, (list, tuple)) or not 1 <= len(pack_paths) <= MAX_PACKS:
            raise PolicyError(f'Expected an ordered list or tuple of 1 to {MAX_PACKS} packs')
        paths = tuple(pack_paths)
        if any(not isinstance(p, (str, Path)) or not str(p).strip() for p in paths):
            raise PolicyError('Expected nonempty local pack paths')

        digest = hashlib.sha256(b'CFA-policy-snapshot-v1\x00')
        digest.update(len(paths).to_bytes(8, 'big'))
        remaining = MAX_TOTAL_BYTES
        rules: list[_CompiledRule] = []
        current = dict.fromkeys(_STATES, 0)
        following = dict.fromkeys(_STATES, 0)
        intents = dict.fromkeys(_INTENTS, 0)

        for source in paths:
            path = Path(source)
            try:
                info = path.stat()
                if not stat.S_ISREG(info.st_mode) or info.st_size > remaining:
                    raise PolicyError('Expected a regular file within the total byte limit')
                with path.open('rb') as stream:
                    content = stream.read(remaining + 1)
                if len(content) > remaining:
                    raise PolicyError('Total policy byte limit exceeded')
                remaining -= len(content)
                for part in (path.name.encode('utf-8'), content):
                    digest.update(len(part).to_bytes(8, 'big'))
                    digest.update(part)

                _check_structure(content, MAX_RULES - len(rules))
                pack = json.loads(
                    content.decode('utf-8'),
                    object_pairs_hook=_unique_object,
                    parse_constant=_reject_constant,
                    parse_int=_bounded_integer,
                    parse_float=_reject_constant,
                )
                _validate_pack(pack)
                if len(pack['rules']) > MAX_RULES - len(rules):
                    raise PolicyError('Total rule limit exceeded')
                for position, raw in enumerate(pack['rules']):
                    try:
                        rule, states, allowed, classes = _compile_rule(raw)
                    except PolicyError as exc:
                        raise PolicyError(f'rule {position}: {exc}') from exc
                    bit = 1 << len(rules)
                    rules.append(rule)
                    for state in states or _STATES:
                        current[state] |= bit
                    for state in _STATES - allowed:
                        following[state] |= bit
                    for intent in classes or _INTENTS:
                        intents[intent] |= bit
            except (OSError, ValueError, RecursionError, OverflowError) as exc:
                raise PolicyError(f'{path}: {exc}') from exc

        object.__setattr__(self, 'revision', digest.hexdigest())
        object.__setattr__(self, '_rules', tuple(rules))
        object.__setattr__(self, '_current', MappingProxyType(current))
        object.__setattr__(self, '_next', MappingProxyType(following))
        object.__setattr__(self, '_intent', MappingProxyType(intents))

    def matching_rules(
        self,
        current_state: RuntimeState,
        requested_next_state: RuntimeState,
        intent_class: IntentClass,
    ) -> Iterator[_CompiledRule]:
        """Intersect independent masks and visit matching source positions in order."""
        mask = (
            self._current[current_state.value]
            & self._next[requested_next_state.value]
            & self._intent[str(intent_class)]
        )
        while mask:
            bit = mask & -mask
            yield self._rules[bit.bit_length() - 1]
            mask ^= bit


@dataclass(frozen=True, slots=True)
class AdvisoryEvaluation:
    revision: str
    decision: GovernanceDecision


def evaluate_advisory(
    *, snapshot: PolicySnapshot, expected_revision: str, **request: Any
) -> AdvisoryEvaluation:
    """Evaluate against one explicitly selected revision, with no fallback."""
    if not isinstance(snapshot, PolicySnapshot):
        raise TypeError('Expected an owner-provisioned PolicySnapshot')
    decision = evaluate_runtime_governance(
        policy_snapshot=snapshot, expected_revision=expected_revision, **request
    )
    return AdvisoryEvaluation(snapshot.revision, decision)


def _check_structure(content: bytes, remaining_rules: int) -> None:
    depth = objects = arrays = 0
    quoted = escaped = False
    for byte in content:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (123, 91):
            depth += 1
            if depth > 4:
                raise PolicyError('Policy JSON nesting limit exceeded')
            if byte == 123:
                objects += 1
                if objects > remaining_rules + 1:
                    raise PolicyError('Policy JSON object limit exceeded')
            else:
                arrays += 1
                if arrays > 1 + 4 * remaining_rules:
                    raise PolicyError('Policy JSON array limit exceeded')
        elif byte in (125, 93):
            depth -= 1
            if depth < 0:
                raise PolicyError('Invalid policy JSON structure')


def _bounded_integer(value: str) -> int:
    if len(value) > 4300:
        raise PolicyError('Policy integer exceeds 4300 characters')
    return int(value)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PolicyError(f'Duplicate JSON key {key!r}')
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise PolicyError(f'Invalid JSON constant {value}')


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PolicyError(f'{field} must be a nonempty string')
    value.encode('utf-8')
    return value


def _validate_pack(pack: Any) -> None:
    if not isinstance(pack, dict) or not {'pack', 'version', 'rules'} <= pack.keys():
        raise PolicyError('Expected a pack object with pack, version and rules')
    if pack.keys() - _PACK_KEYS:
        raise PolicyError('Unknown pack field')
    _text(pack['pack'], 'pack')
    if type(pack['version']) is not int or pack['version'] < 1:
        raise PolicyError('version must be a positive integer')
    if 'description' in pack:
        _text(pack['description'], 'description')
    if not isinstance(pack['rules'], list) or not pack['rules']:
        raise PolicyError('rules must be a nonempty array')


def _strings(raw: dict[str, Any], field: str) -> tuple[str, ...]:
    values = raw[field]
    if not isinstance(values, list):
        raise PolicyError(f'{field} must be an array')
    return tuple(_text(value, field) for value in values)


def _tokens(raw: dict[str, Any], field: str, vocabulary: frozenset[str]) -> frozenset[str]:
    values = frozenset(_strings(raw, field))
    if not values <= vocabulary:
        raise PolicyError(f'Unknown token in {field}')
    return values


def _compile_rule(
    raw: Any,
) -> tuple[_CompiledRule, frozenset[str], frozenset[str], frozenset[str]]:
    if not isinstance(raw, dict) or raw.keys() != _RULE_KEYS:
        raise PolicyError('Missing or unknown rule field')
    level = _text(raw['level'], 'level').upper()
    if level not in _LEVELS:
        raise PolicyError('Unknown constraint level')
    if type(raw['human_review_required']) is not bool:
        raise PolicyError('human_review_required must be a boolean')
    rule = _CompiledRule(
        id=_text(raw['id'], 'id'),
        level=cast(ConstraintLevel, level),
        violation_type=_text(raw['violation_type'], 'violation_type'),
        required_action=_text(raw['required_action'], 'required_action'),
        human_review_required=raw['human_review_required'],
        required_fields=_strings(raw, 'required_fields'),
    )
    return (
        rule,
        _tokens(raw, 'applies_in_states', _STATES),
        _tokens(raw, 'allowed_next_states', _STATES),
        _tokens(raw, 'intent_classes', _INTENTS),
    )

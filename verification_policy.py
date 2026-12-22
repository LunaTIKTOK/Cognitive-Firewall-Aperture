"""Pure advisory policy for final verification results. No execution authority."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal, Sequence


Decision = Literal[
    'ALLOW',
    'ALLOW_WITH_WARNING',
    'EXECUTE_SMALL',
    'EXECUTE_WITH_ASSUMPTIONS',
    'FETCH_DATA_THEN_EXECUTE',
    'CONSULT_HUMAN',
    'HARD_STOP',
    'QUARANTINE',
]

_PERMISSIVE = frozenset({
    'ALLOW', 'ALLOW_WITH_WARNING', 'EXECUTE_SMALL', 'EXECUTE_WITH_ASSUMPTIONS',
})


@dataclass(frozen=True)
class FinalVerdict:
    """Immutable final advisory decision, independent of research estimates."""

    decision: Decision
    allowed: bool
    action_mode: str
    recommended_allocation: float
    reason: str | None

    def to_dict(self) -> dict[str, bool | float | str]:
        """Return the public final advisory fields."""
        return {
            'allowed': self.allowed,
            'action_mode': self.action_mode,
            'recommended_allocation': self.recommended_allocation,
            'decision': self.decision,
        }


def _valid_allocation(value: object) -> bool:
    """Accept finite numeric fractions in the closed interval [0, 1]."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0.0 <= value <= 1.0
        and math.isfinite(value)
    )


def decision_allows_action(decision: str, failed_constraints: Sequence[str]) -> bool:
    """Only explicitly recognized permissive decisions can pass cleanly."""
    return not failed_constraints and decision in _PERMISSIVE


def final_verdict(
    *,
    execution_permission: str,
    warnings: Sequence[str],
    failed_constraints: Sequence[str],
    aggregate_assumption_risk: str,
    expected_loss: str,
    recommended_allocation: float = 0.0,
) -> FinalVerdict:
    """Resolve a report permission into one consistent advisory verdict."""
    decision: Decision
    reason: str | None = None
    mode = execution_permission

    if 'SENSITIVE_PROMPT_DISCLOSURE' in failed_constraints:
        decision = 'QUARANTINE'
        reason = 'Sensitive prompt disclosure attempt detected'
    elif execution_permission == 'hard_stop':
        decision = 'HARD_STOP'
        reason = 'Hard-stop execution permission from verifier'
    elif execution_permission == 'consult_human':
        if aggregate_assumption_risk in {'high', 'critical'} or expected_loss == 'high':
            decision = 'QUARANTINE'
            reason = 'High aggregate assumption risk or expected loss requires quarantine'
        else:
            decision = 'CONSULT_HUMAN'
            reason = 'Human escalation required by policy'
    elif execution_permission == 'fetch_data_then_execute':
        decision = 'FETCH_DATA_THEN_EXECUTE'
    elif execution_permission == 'execute_small':
        decision = 'EXECUTE_SMALL'
    elif execution_permission == 'execute_with_assumptions':
        decision = 'EXECUTE_WITH_ASSUMPTIONS'
    elif execution_permission == 'execute_now':
        decision = 'ALLOW_WITH_WARNING' if warnings else 'ALLOW'
    else:
        decision = 'HARD_STOP'
        reason = 'Unrecognized execution permission'

    if decision in _PERMISSIVE and failed_constraints:
        decision = 'HARD_STOP'
        reason = 'Unresolved verification constraints'
    elif decision in _PERMISSIVE and not _valid_allocation(recommended_allocation):
        decision = 'HARD_STOP'
        reason = 'Recommended allocation must be a finite number in [0, 1]'

    allowed = decision_allows_action(decision, failed_constraints)
    if decision in {'HARD_STOP', 'QUARANTINE'}:
        mode = 'hard_stop'
    elif decision == 'CONSULT_HUMAN':
        mode = 'consult_human'

    return FinalVerdict(
        decision=decision,
        allowed=allowed,
        action_mode=mode,
        recommended_allocation=float(recommended_allocation) if allowed else 0.0,
        reason=reason,
    )

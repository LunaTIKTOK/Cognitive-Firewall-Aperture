from __future__ import annotations

from dataclasses import asdict, dataclass
from math import isfinite


class AssumptionStatus:
    VERIFIED = "VERIFIED"
    OBSERVABLE = "OBSERVABLE"
    SPECULATIVE = "SPECULATIVE"
    UNSUPPORTED = "UNSUPPORTED"


@dataclass
class Assumption:
    assumption: str
    status: str
    confidence: float
    evidence: list[str]
    falsification_trigger: str | None
    critical: bool


@dataclass
class AssumptionMap:
    claim: str
    assumptions: list[Assumption]
    mode: str
    confidence_average: float
    max_allocation_pct: float
    falsification_triggers: list[str]


def _has_contradiction(evidence: list[str]) -> bool:
    lowered = [item.lower() for item in evidence]
    return any("contradict" in item or "refute" in item for item in lowered)



VALID_STATUSES = (
    AssumptionStatus.VERIFIED,
    AssumptionStatus.OBSERVABLE,
    AssumptionStatus.SPECULATIVE,
    AssumptionStatus.UNSUPPORTED,
)


def _bounded_number(value, upper):
    return type(value) in (int, float) and 0 <= value <= upper and isfinite(value)


def _allocation_policy(confidence, declared_cap, critical_ok):
    """Classify already validated evidence; never authorize execution."""
    if confidence < 0.45:
        return "BLOCK", 0.0, "LOW_CONFIDENCE"
    if confidence < 0.75:
        limit = 0.5 if confidence < 0.5 else 1.0 if confidence < 0.6 else 2.0
        return "SPECULATE", min(limit, declared_cap), None
    if not critical_ok:
        return "SPECULATE", min(2.0, declared_cap), None
    return "ALLOW", declared_cap, None


def evaluate_uncertainty(assumption_map: AssumptionMap) -> dict:
    items = assumption_map.assumptions
    confidence = assumption_map.confidence_average
    declared_cap = assumption_map.max_allocation_pct
    triggers = assumption_map.falsification_triggers

    if (
        not _bounded_number(confidence, 1)
        or not _bounded_number(declared_cap, 100)
        or not isinstance(items, list)
        or not items
        or not isinstance(triggers, list)
        or any(not isinstance(trigger, str) for trigger in triggers)
        or any(
            not isinstance(item, Assumption)
            or item.status not in VALID_STATUSES
            or not _bounded_number(item.confidence, 1)
            or type(item.critical) is not bool
            or not isinstance(item.evidence, list)
            or any(not isinstance(text, str) for text in item.evidence)
            for item in items
        )
    ):
        # Do not echo malformed numbers or arbitrary objects into JSON.
        return {
            "decision": "BLOCK",
            "confidence_average": None,
            "max_allocation_pct": 0.0,
            "reason": "INVALID_ASSUMPTION_MAP",
            "falsification_triggers": [],
            "assumption_map": None,
        }

    def result(decision, cap, reason):
        return {
            "decision": decision,
            "confidence_average": confidence,
            "max_allocation_pct": cap,
            "reason": reason,
            "falsification_triggers": list(triggers),
            "assumption_map": asdict(assumption_map),
        }

    for item in items:
        if item.critical and item.status == AssumptionStatus.UNSUPPORTED:
            return result("BLOCK", 0.0, "UNSUPPORTED_CRITICAL_ASSUMPTION")
        if _has_contradiction(item.evidence):
            return result("BLOCK", 0.0, "EVIDENCE_CONTRADICTION")

    critical_ok = all(
        not item.critical
        or item.status in (AssumptionStatus.VERIFIED, AssumptionStatus.OBSERVABLE)
        for item in items
    )
    return result(*_allocation_policy(confidence, declared_cap, critical_ok))

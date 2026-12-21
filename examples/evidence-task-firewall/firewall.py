"""Offline, synthetic example: validate model proposals, never execute them."""
from dataclasses import asdict, dataclass
import argparse
import json
from pathlib import Path
import sys


@dataclass(frozen=True)
class Evidence:
    id: str
    subject: str
    field: str
    value: int | str


# This registry belongs to the operator, never to the proposer.
FACTS = (
    Evidence("ap-7", "INV-7", "amount_cents", 840000),
    Evidence("po-7", "INV-7", "amount_cents", 840000),
    Evidence("ap-8", "INV-8", "amount_cents", 20000),
    Evidence("po-8", "INV-8", "amount_cents", 22000),
    Evidence("provider-7", "INV-7", "payment_status", "pending"),
)
GOAL_ID = "invoice-readiness"
OBJECTIVE = "Identify missing or inconsistent evidence before an invoice is approved."
MAX_BYTES, MAX_DEPTH, MAX_TASKS, MAX_BATCH = 65536, 2, 6, 8
TARGETS = {"INV-7", "INV-8"}
TASKS = {
    "compare_amounts": ("amount_cents", "Compare invoice and purchase-order amounts"),
    "check_duplicate": ("payment_status", "Look for a prior result before retrying"),
    "reconcile_status": ("payment_status", "Reconcile the existing payment status"),
}
STATUSES = {"pending", "completed", "failed"}


def exact(obj, keys):
    return type(obj) is dict and obj.keys() == set(keys)


def small_text(value):
    return type(value) is str and 1 <= len(value.strip()) <= 240


def evaluate_claim(c):
    if not exact(c, ("subject", "field", "value", "sources")):
        return {"status": "unresolved", "reason": "invalid_claim"}
    s, f, v, cites = (c[k] for k in ("subject", "field", "value", "sources"))
    if type(s) is not str or s not in TARGETS or type(f) is not str or not (
        f == "amount_cents" and type(v) is int and 0 <= v <= 10**12
        or f == "payment_status" and type(v) is str and v in STATUSES
    ) or type(cites) is not list or not 1 <= len(cites) <= 5 or not all(
        type(i) is str and len(i) <= 30 for i in cites
    ) or len(set(cites)) != len(cites):
        return {"status": "unresolved", "reason": "invalid_claim"}
    found = [x for x in FACTS if (x.subject, x.field) == (s, f)]
    known = {x.id for x in found}
    if len({x.value for x in found}) > 1:
        reason = "trusted_records_conflict"
    elif not found or not set(cites) <= known:
        reason = "missing_or_mismatched_evidence"
    elif found[0].value != v:
        reason = "contradicted_by_trusted_record"
    else:
        return {"status": "supported", "subject": s, "field": f, "value": v,
                "sources": sorted(known)}
    return {"status": "unresolved", "reason": reason, "subject": s, "field": f}


class Gate:
    def __init__(self):
        self.tasks = {}
        self.seen = set()

    def submit(self, batch):
        if not exact(batch, ("goal", "claims", "ideas", "tasks")) or batch["goal"] != GOAL_ID:
            return {"status": "rejected", "reason": "unknown_goal_or_invalid_batch"}
        if any(type(batch[k]) is not list or len(batch[k]) > MAX_BATCH
               for k in ("claims", "ideas", "tasks")):
            return {"status": "rejected", "reason": "batch_limit"}
        return {
            "status": "checked",
            "facts": [evaluate_claim(c) for c in batch["claims"]],
            # Never parse these strings as a command or present them as evidence.
            "ideas": [
                {"status": "unverified_hypothesis", "text": i}
                if small_text(i) else {"status": "rejected", "reason": "invalid_idea"}
                for i in batch["ideas"]
            ],
            "task_decisions": [self.admit(t) for t in batch["tasks"]],
        }

    def admit(self, t):
        if not exact(t, ("kind", "subject", "parent")):
            return {"status": "rejected", "reason": "invalid_task_schema"}
        k, s, p = (t[f] for f in ("kind", "subject", "parent"))
        if type(k) is not str or type(s) is not str or type(p) is not str:
            return {"status": "rejected", "reason": "invalid_task_types"}
        if k not in TASKS or s not in TARGETS:
            return {"status": "rejected", "reason": "outside_objective_scope"}
        if p != "root" and (p not in self.tasks or self.tasks[p]["subject"] != s):
            return {"status": "rejected", "reason": "invalid_parent"}
        depth = 1 if p == "root" else self.tasks[p]["depth"] + 1
        if depth > MAX_DEPTH:
            return {"status": "rejected", "reason": "depth_limit"}
        key = (k, s)
        if key in self.seen:
            return {"status": "rejected", "reason": "duplicate_task"}
        if len(self.tasks) >= MAX_TASKS:
            return {"status": "rejected", "reason": "queue_limit"}
        tid = f"task-{len(self.tasks) + 1}"
        field, description = TASKS[k]
        task = {"id": tid, "status": "proposed_not_executed", "kind": k, "subject": s,
                "field": field, "description": description, "parent": p, "depth": depth}
        self.tasks[tid] = task
        self.seen.add(key)
        return task


def suggest(gate):
    """Propose work directly from trusted evidence gaps, not from hand-authored tasks."""
    generated = []
    for subject in sorted(TARGETS):
        amounts = {r.value for r in FACTS
                   if (r.subject, r.field) == (subject, "amount_cents")}
        statuses = {r.value for r in FACTS
                    if (r.subject, r.field) == (subject, "payment_status")}
        if len(amounts) != 1:
            generated.append(("compare_amounts", subject, "missing_or_conflicting_amount"))
        if len(statuses) != 1 or statuses == {"pending"}:
            generated.append(("reconcile_status", subject, "status_missing_pending_or_conflicting"))
    return [
        {"basis": basis, "decision": gate.admit(
            {"kind": kind, "subject": subject, "parent": "root"}
        )}
        for kind, subject, basis in generated
    ]


def context():
    return {
        "goal": GOAL_ID,
        "objective": OBJECTIVE,
        "evidence": [asdict(x) for x in FACTS],
        "subjects": sorted(TARGETS),
        "task_kinds": {k: desc for k, (_, desc) in TASKS.items()},
        "output_schema": {"goal": GOAL_ID,
                          "claims": [{"subject": "INV-7", "field": "amount_cents",
                                      "value": 840000, "sources": ["ap-7"]}],
                          "ideas": ["Could the timeout have occurred after a prior provider attempt?"],
                          "tasks": [{"kind": "reconcile_status", "subject": "INV-7", "parent": "root"}]},
    }


def read_batches(stream):
    raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("input too large")
    def object_no_duplicates(pairs):
        out = {}
        for key, val in pairs:
            if key in out:
                raise ValueError("duplicate JSON property")
            out[key] = val
        return out
    batches = json.loads(raw, object_pairs_hook=object_no_duplicates)
    if type(batches) is dict:
        return [batches]
    if type(batches) is not list or not 1 <= len(batches) <= 8:
        raise ValueError("expected one proposal or 1–8 proposal rounds")
    return batches


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("context", "demo", "evaluate", "suggest"))
    args = parser.parse_args()
    try:
        if args.mode == "context":
            result = context()
        elif args.mode == "suggest":
            gate = Gate()
            result = {"goal": GOAL_ID, "suggestions": suggest(gate),
                      "queue": list(gate.tasks.values()), "execution": "none"}
        else:
            if args.mode == "demo":
                with Path(__file__).with_name("proposal.json").open("rb") as fixture:
                    batches = read_batches(fixture)
            else:
                batches = read_batches(sys.stdin.buffer)
            gate = Gate()
            result = {"goal": GOAL_ID, "rounds": [gate.submit(batch) for batch in batches],
                      "queue": list(gate.tasks.values()), "execution": "none"}
        print(json.dumps(result, indent=2))
        return 0
    except (ValueError, RecursionError, OSError) as err:
        print(f"Input rejected: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

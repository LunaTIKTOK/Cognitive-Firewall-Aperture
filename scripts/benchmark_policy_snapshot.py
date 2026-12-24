"""Run from the repository root with python scripts/benchmark_policy_snapshot.py."""

from __future__ import annotations

import argparse
import json
import sys
from itertools import cycle, islice, product
from pathlib import Path
from time import perf_counter_ns
from typing import get_args
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from intent_classification import IntentClass
from policy_snapshot import PolicySnapshot
from runtime_governance import RuntimeState, evaluate_runtime_governance

PACKS = [str(ROOT / 'packs' / f'{name}_pack.json') for name in ('financial', 'privacy', 'brand', 'system')]


def workload(count):
    cases = product(RuntimeState, RuntimeState, get_args(IntentClass), range(4))
    return [
        dict(
            current_state=current, requested_next_state=following, intent_class=intent,
            tool_name='transfer', actor_identity_ok=profile != 1,
            approval_token_present=profile in (0, 2), solvency_ok=profile != 1,
            reputation_tier='HIGH_RISK' if profile >= 2 else 'NORMAL',
            soft_override_justification='reviewed' if profile == 3 else None,
            context={'contains_pii': profile in (1, 2)},
        )
        for current, following, intent, profile in islice(cycle(cases), count)
    ]


def measured(function, requests):
    start = perf_counter_ns()
    results = [function(**request) for request in requests]
    elapsed = perf_counter_ns() - start
    return results, elapsed


def counted(function, requests):
    original = Path.open
    reads = 0

    def counting_open(path, mode='r', *args, **kwargs):
        nonlocal reads
        if 'r' in mode:
            reads += 1
        return original(path, mode, *args, **kwargs)

    with patch.object(Path, 'open', counting_open):
        results = [function(**request) for request in requests]
    return results, reads


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--requests', type=int, default=1568)
    args = parser.parse_args()
    if args.requests < 1000:
        parser.error('--requests must be at least 1000')
    requests = workload(args.requests)
    start = perf_counter_ns()
    snapshot = PolicySnapshot(PACKS)
    compile_ns = perf_counter_ns() - start
    revision = snapshot.revision

    def legacy(**kwargs):
        return evaluate_runtime_governance(policy_pack_paths=PACKS, **kwargs)

    def compiled(**kwargs):
        return evaluate_runtime_governance(
            policy_snapshot=snapshot, expected_revision=revision, **kwargs
        )

    # Count separately so instrumentation does not distort either timed run.
    baseline, legacy_reads = counted(legacy, requests)
    actual, compiled_reads = counted(compiled, requests)
    if baseline != actual:
        raise AssertionError('Decision parity failed during read counting')
    if legacy_reads != len(PACKS) * len(requests) or compiled_reads != 0:
        raise AssertionError(f'Unexpected file reads: {legacy_reads}, {compiled_reads}')

    baseline_timed, legacy_ns = measured(legacy, requests)
    actual_timed, compiled_ns = measured(compiled, requests)
    if baseline_timed != actual_timed or baseline_timed != baseline:
        raise AssertionError('Decision parity failed during timing')

    print(json.dumps({
        'python': sys.version.split()[0],
        'requests_per_run': len(requests),
        'pack_count': len(PACKS),
        'revision': revision,
        'decision_parity': True,
        'snapshot_creation_ms': compile_ns / 1_000_000,
        'legacy_ms': legacy_ns / 1_000_000,
        'compiled_ms': compiled_ns / 1_000_000,
        'legacy_file_reads': legacy_reads,
        'compiled_file_reads': compiled_reads,
        'speedup': legacy_ns / compiled_ns,
    }, indent=2))


if __name__ == '__main__':
    main()

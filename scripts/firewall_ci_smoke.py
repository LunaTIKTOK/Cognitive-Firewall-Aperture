"""Test the real gate's denial of a fixed synthetic claim. No release authority."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / 'scripts' / 'firewall_ci_gate.py'
SAMPLE = {
    'FIREWALL_PROPOSED_OUTPUT': 'System has measurable 99% uptime in 30 days.',
    'FIREWALL_EXPECTED_BENEFIT': '10.0',
    'FIREWALL_BENEFIT_CONFIDENCE': '1.0',
    'FIREWALL_ALLOW_BOUNDED': 'true',
    'FIREWALL_MAX_ALLOCATION': '0.25',
}
COST_FIELDS = ('retry_tax_usd', 'expected_total_cost_usd')


def validate_denial(process: subprocess.CompletedProcess[str], gate_output: bytes) -> dict:
    if process.returncode != 1 or process.stderr or gate_output:
        raise ValueError(
            f'Unexpected gate result: exit={process.returncode}, '
            f'stderr={process.stderr!r}, output_bytes={len(gate_output)}'
        )

    lines = process.stdout.splitlines()
    if len(lines) != 2 or lines[1] != 'FIREWALL_EXCEPTION=ConstraintViolationError':
        raise ValueError(f'Unexpected gate response: {process.stdout!r}')

    report = json.loads(lines[0])
    if not isinstance(report, dict) or set(report) != {
        'decision', 'recommended_next_action', *COST_FIELDS,
    }:
        raise ValueError('Unexpected gate report fields')
    # The real gate serializes with sort_keys=True. Reject duplicate keys too.
    if lines[0] != json.dumps(report, sort_keys=True):
        raise ValueError('Unexpected gate report encoding')
    if report['decision'] != 'HARD_STOP' or report['recommended_next_action'] != 'hard_stop':
        raise ValueError(f'Expected a hard stop, received {report!r}')
    for field in COST_FIELDS:
        value = report[field]
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f'Invalid {field}')
    return report


def main() -> int:
    with TemporaryDirectory() as directory:
        gate_output = Path(directory) / 'gate-output'
        gate_output.touch()
        env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'WINDIR') if key in os.environ}
        env.update(SAMPLE, GITHUB_OUTPUT=str(gate_output))
        process = subprocess.run(
            [sys.executable, str(GATE)], cwd=ROOT, env=env,
            capture_output=True, text=True, encoding='utf-8', timeout=60,
        )
        report = validate_denial(process, gate_output.read_bytes())

    outputs = {**report, 'allow_secrets': 'false'}
    github_output = os.environ.get('GITHUB_OUTPUT')
    if github_output:
        with open(github_output, 'a', encoding='utf-8') as handle:
            handle.write(''.join(f'{key}={value}\n' for key, value in outputs.items()))
    print('PASS: synthetic claim denied by HARD_STOP with ConstraintViolationError (exit 1)')
    print(json.dumps(outputs, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

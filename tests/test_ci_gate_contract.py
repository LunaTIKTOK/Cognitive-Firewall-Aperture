"""Regression tests for the synthetic CI denial contract."""

import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import firewall_ci_smoke as smoke


class GateContractTests(unittest.TestCase):
    def test_real_gate_denies_fixed_sample(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / 'summary'
            with patch.dict(os.environ, {
                'GITHUB_OUTPUT': str(output),
                'FIREWALL_PROPOSED_OUTPUT': 'The synthetic sample is blue.',
                'FIREWALL_EXPECTED_BENEFIT': 'invalid',
            }):
                self.assertEqual(smoke.main(), 0)
            lines = output.read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(lines), 5)
            fields = dict(line.split('=', 1) for line in lines)
            self.assertEqual(fields['decision'], 'HARD_STOP')
            self.assertEqual(fields['recommended_next_action'], 'hard_stop')
            self.assertEqual(fields['allow_secrets'], 'false')
            for key in smoke.COST_FIELDS:
                self.assertGreaterEqual(float(fields[key]), 0)

    def test_unexpected_results_publish_nothing(self):
        report = {
            'decision': 'HARD_STOP',
            'recommended_next_action': 'hard_stop',
            'retry_tax_usd': 0.0,
            'expected_total_cost_usd': 0.01,
        }
        marker = 'FIREWALL_EXCEPTION=ConstraintViolationError'

        def response(**changes):
            return json.dumps({**report, **changes}, sort_keys=True) + '\n' + marker + '\n'

        valid = response()
        cases = (
            (0, valid, '', b''),
            (2, valid, '', b''),
            (1, valid, 'Unexpected error', b''),
            (1, valid, '', b'allow_secrets=true\n'),
            (1, valid, '', b'decision=ALLOW\n'),
            (1, response(decision='ALLOW'), '', b''),
            (1, response(decision='QUARANTINE'), '', b''),
            (1, response(recommended_next_action='execute_now'), '', b''),
            (1, response(allowed=True), '', b''),
            (1, response(retry_tax_usd=float('nan')), '', b''),
            (1, valid.replace(marker, 'FIREWALL_EXCEPTION=PreconditionRequiredError'), '', b''),
            (1, valid + 'unexpected\n', '', b''),
            (1, 'invalid JSON\n' + marker + '\n', '', b''),
            (1, '', '', b''),
        )
        for code, stdout, stderr, child_output in cases:
            with self.subTest(code=code, stdout=stdout, stderr=stderr, child_output=child_output):
                with TemporaryDirectory() as directory:
                    output = Path(directory) / 'summary'

                    def run(args, **kwargs):
                        child = Path(kwargs['env']['GITHUB_OUTPUT'])
                        self.assertNotEqual(child, output)
                        child.write_bytes(child_output)
                        return subprocess.CompletedProcess(args, code, stdout, stderr)

                    with patch.dict(os.environ, {'GITHUB_OUTPUT': str(output)}), \
                            patch.object(smoke.subprocess, 'run', side_effect=run):
                        with self.assertRaises(ValueError):
                            smoke.main()
                    self.assertFalse(output.exists())


if __name__ == '__main__':
    unittest.main()

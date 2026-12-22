"""Offline engineering-contract checks for verify.py.

Run from the repository root with python -B -m unittest discover -s tests -p test_verify_contract.py -v

Numeric contracts are ordinary regression tests. All fixtures are synthetic.
"""

import json
import math
import unittest

import verify


class EconomicsContract(unittest.TestCase):
    def test_expected_value_arithmetic(self):
        result = verify.compute_expected_value(
            expected_benefit=8.0,
            benefit_confidence=0.5,
            total_expected_cost_usd=1.25,
        )
        self.assertAlmostEqual(result, 2.75)

    def test_cost_components_reconcile(self):
        estimate = verify.compute_action_cost_estimate(
            base_tokens=1000,
            compute_multiplier=2.0,
            confidence=0.75,
            bullshit_risk='low',
            structural_validity='valid',
            model_price_per_token=0.001,
        )
        self.assertEqual(estimate.expected_tokens, 2000)
        self.assertAlmostEqual(estimate.expected_cost_usd, 2.0)
        self.assertAlmostEqual(
            estimate.total_expected_cost_usd,
            estimate.expected_cost_usd + estimate.correction_cost_usd,
        )
        payload = estimate.to_dict()
        self.assertEqual(payload['expected_cost_usd'],
                         payload['expected_compute_cost_usd'])
        self.assertEqual(payload['total_expected_cost_usd'],
                         payload['expected_total_cost_usd'])
        json.dumps(payload, allow_nan=False)

    def test_retry_multiplier_is_deterministic(self):
        args = dict(
            penalty_if_wrong={'expected_loss': 'medium'},
            aggregate_assumption_risk='medium',
            token_waste_risk='medium',
            violation_count=0,
            strict_mode=False,
        )
        first = verify.compute_retry_tax(**args)
        self.assertEqual(first, verify.compute_retry_tax(**args))
        self.assertAlmostEqual(first, 1.55)

    def test_desired_reject_nonfinite_benefit(self):
        with self.assertRaises(ValueError):
            verify.compute_expected_value(
                expected_benefit=math.nan,
                benefit_confidence=0.5,
                total_expected_cost_usd=1.0,
            )

    def test_desired_reject_out_of_range_confidence(self):
        with self.assertRaises(ValueError):
            verify.compute_expected_value(
                expected_benefit=1.0,
                benefit_confidence=1.5,
                total_expected_cost_usd=0.25,
            )


    def test_all_expected_value_inputs_must_be_finite(self):
        ordinary = dict(
            expected_benefit=2.0,
            benefit_confidence=0.5,
            total_expected_cost_usd=0.25,
        )
        for field in ordinary:
            for value in (math.nan, math.inf, -math.inf):
                with self.subTest(field=field, value=value):
                    inputs = dict(ordinary)
                    inputs[field] = value
                    with self.assertRaises(ValueError):
                        verify.compute_expected_value(**inputs)

    def test_expected_value_confidence_boundaries(self):
        for confidence, expected in ((0.0, -0.25), (1.0, 1.75)):
            with self.subTest(confidence=confidence):
                result = verify.compute_expected_value(
                    expected_benefit=2.0,
                    benefit_confidence=confidence,
                    total_expected_cost_usd=0.25,
                )
                self.assertEqual(result, expected)
        with self.assertRaises(ValueError):
            verify.compute_expected_value(
                expected_benefit=2.0,
                benefit_confidence=-0.01,
                total_expected_cost_usd=0.25,
            )

    def test_nonfinite_result_from_finite_inputs_is_rejected(self):
        with self.assertRaises(ValueError):
            verify.compute_expected_value(
                expected_benefit=1.7e308,
                benefit_confidence=1.0,
                total_expected_cost_usd=-1.7e308,
            )


class ReportingContract(unittest.TestCase):
    def test_ordinary_report_is_repeatable_and_strict_json(self):
        report = verify.ClaimReport.from_dict({
            'claim': 'The synthetic sample is blue.',
            'base_tokens': 100,
            'model_price': 0.001,
        })
        first = report.to_dict()
        second = report.to_dict()
        self.assertEqual(first, second)
        encoded = json.dumps(first, sort_keys=True, allow_nan=False)
        self.assertEqual(json.loads(encoded), first)
        self.assertTrue(0.0 <= first['recommended_allocation'] <= 1.0)

    def test_final_verdict_is_repeatable_and_strict_json(self):
        text = 'The synthetic sample is blue.'
        context = {'expected_benefit': 2.0, 'benefit_confidence': 0.8}
        research = verify.evaluate_input(text, **context)
        first = verify.verify_output(text, context)
        second = verify.verify_output(text, context)
        verdict = first.report['final_verdict']
        self.assertEqual(verdict, second.report['final_verdict'])
        self.assertEqual(verdict, {
            'allowed': first.allowed,
            'action_mode': first.action_mode,
            'recommended_allocation': first.recommended_allocation,
            'decision': first.decision,
        })
        self.assertEqual(first.report['decision'], first.decision)
        self.assertEqual(first.audit_event['decision'], first.decision)
        self.assertTrue(math.isfinite(verdict['recommended_allocation']))
        self.assertTrue(0.0 <= verdict['recommended_allocation'] <= 1.0)
        self.assertEqual(json.loads(json.dumps(verdict, allow_nan=False)), verdict)
        self.assertNotIn('final_verdict', research)
        for key in ('execution_permission', 'action_mode', 'action_recommendation', 'recommended_allocation'):
            self.assertEqual(first.report[key], research[key])

    def test_batch_matches_individual_evaluation(self):
        samples = ['The sample is blue.', 'The sample is green.']
        batch = verify.evaluate_inputs(samples)
        individual = [verify.evaluate_input(text) for text in samples]
        self.assertEqual(batch, individual)


if __name__ == '__main__':
    unittest.main()

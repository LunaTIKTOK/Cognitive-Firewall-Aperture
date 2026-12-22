"""Offline policy invariants using synthetic labels and values."""

import math
import unittest
from unittest.mock import patch

import verify
from verification_policy import decision_allows_action, final_verdict


class VerificationPolicyTests(unittest.TestCase):
    def verdict(self, permission, **changes):
        inputs = dict(
            execution_permission=permission,
            warnings=(),
            failed_constraints=(),
            aggregate_assumption_risk='low',
            expected_loss='low',
            recommended_allocation=0.25,
        )
        inputs.update(changes)
        return final_verdict(**inputs)

    def test_clean_permission_mappings(self):
        cases = {
            'execute_now': 'ALLOW',
            'execute_small': 'EXECUTE_SMALL',
            'execute_with_assumptions': 'EXECUTE_WITH_ASSUMPTIONS',
        }
        for permission, decision in cases.items():
            with self.subTest(permission=permission):
                result = self.verdict(permission)
                self.assertEqual(result.decision, decision)
                self.assertTrue(result.allowed)
                self.assertEqual(result.action_mode, permission)
                self.assertEqual(result.recommended_allocation, 0.25)
                self.assertEqual(result, self.verdict(permission))

    def test_invalid_allocations_block_permissive_decisions(self):
        cases = (
            ('execute_now', ()),
            ('execute_now', ('SAMPLE_WARNING',)),
            ('execute_small', ()),
            ('execute_with_assumptions', ()),
        )
        for permission, warnings in cases:
            for value in (math.nan, math.inf, -math.inf, -0.01, 1.01, True, False, None, '0.25'):
                with self.subTest(permission=permission, warnings=warnings, value=value):
                    result = self.verdict(
                        permission,
                        warnings=warnings,
                        recommended_allocation=value,
                    )
                    self.assertEqual(result.decision, 'HARD_STOP')
                    self.assertFalse(result.allowed)
                    self.assertEqual(result.action_mode, 'hard_stop')
                    self.assertEqual(result.recommended_allocation, 0.0)
                    self.assertIsNotNone(result.reason)

    def test_valid_allocation_boundaries(self):
        for value in (0, 0.0, 0.25, 1.0, 1):
            with self.subTest(value=value):
                result = self.verdict('execute_now', recommended_allocation=value)
                self.assertTrue(result.allowed)
                self.assertEqual(result.decision, 'ALLOW')
                self.assertEqual(result.recommended_allocation, value)
                self.assertIsInstance(result.recommended_allocation, float)

    def test_invalid_allocation_preserves_escalation_precedence(self):
        result = self.verdict(
            'consult_human',
            expected_loss='high',
            recommended_allocation=math.nan,
        )
        self.assertEqual(result.decision, 'QUARANTINE')
        self.assertFalse(result.allowed)
        self.assertEqual(result.action_mode, 'hard_stop')
        self.assertEqual(result.recommended_allocation, 0.0)

    def test_warning_alone_preserves_advisory_mapping(self):
        result = self.verdict('execute_now', warnings=('SAMPLE_WARNING',))
        self.assertEqual(result.decision, 'ALLOW_WITH_WARNING')
        self.assertTrue(result.allowed)

    def test_any_unresolved_constraint_blocks_permissive_modes(self):
        for permission in ('execute_now', 'execute_small', 'execute_with_assumptions'):
            for code in ('SAMPLE_HARD', 'SAMPLE_LOGIC', 'SAMPLE_FORMAT'):
                with self.subTest(permission=permission, code=code):
                    result = self.verdict(
                        permission,
                        failed_constraints=(code,),
                        warnings=('SAMPLE_WARNING',),
                    )
                    self.assertEqual(result.decision, 'HARD_STOP')
                    self.assertFalse(result.allowed)
                    self.assertEqual(result.action_mode, 'hard_stop')
                    self.assertEqual(result.recommended_allocation, 0.0)

    def test_unknown_labels_fail_closed(self):
        for label in ('', 'SAMPLE_UNKNOWN', 'allow', 'SPECULATE'):
            with self.subTest(label=label):
                self.assertFalse(decision_allows_action(label, ()))
                result = self.verdict(label, warnings=('SAMPLE_WARNING',))
                self.assertEqual(result.decision, 'HARD_STOP')
                self.assertFalse(result.allowed)
                self.assertEqual(result.recommended_allocation, 0.0)

    def test_decision_predicate_requires_clean_constraints(self):
        for label in ('ALLOW', 'ALLOW_WITH_WARNING', 'EXECUTE_SMALL', 'EXECUTE_WITH_ASSUMPTIONS'):
            with self.subTest(label=label):
                self.assertTrue(decision_allows_action(label, ()))
                self.assertFalse(decision_allows_action(label, ('SAMPLE_FAILURE',)))

    def test_blocked_modes_and_escalation_precedence(self):
        cases = (
            ('hard_stop', {}, 'HARD_STOP'),
            ('consult_human', {}, 'CONSULT_HUMAN'),
            ('consult_human', {'expected_loss': 'high'}, 'QUARANTINE'),
            ('consult_human', {'aggregate_assumption_risk': 'critical'}, 'QUARANTINE'),
            ('fetch_data_then_execute', {}, 'FETCH_DATA_THEN_EXECUTE'),
            ('hard_stop', {'failed_constraints': ('SENSITIVE_PROMPT_DISCLOSURE',)}, 'QUARANTINE'),
        )
        for permission, changes, decision in cases:
            with self.subTest(permission=permission, decision=decision):
                result = self.verdict(permission, **changes)
                self.assertEqual(result.decision, decision)
                self.assertFalse(result.allowed)
                self.assertEqual(result.recommended_allocation, 0.0)

    def test_legacy_mapping_signature_and_return_shape(self):
        result = verify.map_execution_permission_to_decision(
            execution_permission='execute_now',
            warnings=[],
            failed_constraints=['SAMPLE_FAILURE'],
            aggregate_assumption_risk='low',
            penalty_if_wrong={},
        )
        self.assertEqual(result, ('HARD_STOP', 'Unresolved verification constraints'))

    def test_middleware_preserves_research_fields_and_blocks_final_allocation(self):
        research = {
            'execution_permission': 'execute_with_assumptions',
            'action_mode': 'execute_with_assumptions',
            'action_recommendation': 'prioritize',
            'recommended_allocation': 0.25,
            'truth_status': 'unsupported',
            'expected_value': 2.0,
            'aggregate_assumption_risk': 'low',
        }
        with patch('verify.evaluate_input', return_value=dict(research)):
            result = verify.verify_output('The sample is blue.')
        self.assertIn('LOGIC_INSUFFICIENT_SUPPORT', result.failed_constraints)
        self.assertFalse(result.allowed)
        self.assertEqual(result.decision, 'HARD_STOP')
        self.assertEqual(result.action_mode, 'hard_stop')
        self.assertEqual(result.recommended_allocation, 0.0)
        self.assertEqual(result.report['decision'], result.decision)
        self.assertEqual(result.report['final_verdict'], {
            'allowed': False,
            'action_mode': 'hard_stop',
            'recommended_allocation': 0.0,
            'decision': 'HARD_STOP',
        })
        self.assertEqual(result.audit_event['decision'], result.decision)
        self.assertFalse(result.audit_event['output_released'])
        self.assertEqual(result.report['cost_aware_routing_recommendation'], 'hard_stop')
        for key, value in research.items():
            self.assertEqual(result.report[key], value)

    def test_middleware_unknown_or_missing_permission(self):
        for fields in ({}, {'execution_permission': 'SAMPLE_UNKNOWN'}):
            with self.subTest(fields=fields):
                report = dict(fields, recommended_allocation=0.5, expected_value=1.0)
                with patch('verify.evaluate_input', return_value=report):
                    result = verify.verify_output('The sample is green.')
                self.assertEqual(result.decision, 'HARD_STOP')
                self.assertFalse(result.allowed)
                self.assertEqual(result.action_mode, 'hard_stop')
                self.assertEqual(result.recommended_allocation, 0.0)

    def test_middleware_clean_bounded_result(self):
        report = {
            'execution_permission': 'execute_small',
            'truth_status': 'true',
            'recommended_allocation': 0.1,
        }
        with patch('verify.evaluate_input', return_value=report):
            result = verify.verify_output('The sample is violet.')
        self.assertTrue(result.allowed)
        self.assertEqual(result.failed_constraints, [])
        self.assertEqual(result.decision, 'EXECUTE_SMALL')
        self.assertEqual(result.action_mode, 'execute_small')
        self.assertEqual(result.recommended_allocation, 0.1)
        self.assertEqual(result.report['final_verdict'], {
            'allowed': result.allowed,
            'action_mode': result.action_mode,
            'recommended_allocation': result.recommended_allocation,
            'decision': result.decision,
        })

    def test_middleware_rejects_invalid_research_allocations(self):
        for value in (math.nan, math.inf, -math.inf, -0.1, 1.1, True, None, '0.25'):
            with self.subTest(value=value):
                report = {
                    'execution_permission': 'execute_now',
                    'truth_status': 'true',
                    'recommended_allocation': value,
                }
                with patch('verify.evaluate_input', return_value=report):
                    result = verify.verify_output('The sample is violet.')
                self.assertFalse(result.allowed)
                self.assertEqual(result.decision, 'HARD_STOP')
                self.assertEqual(result.action_mode, 'hard_stop')
                self.assertEqual(result.recommended_allocation, 0.0)
                self.assertEqual(result.report['final_verdict'], {
                    'allowed': False,
                    'action_mode': 'hard_stop',
                    'recommended_allocation': 0.0,
                    'decision': 'HARD_STOP',
                })


if __name__ == '__main__':
    unittest.main()

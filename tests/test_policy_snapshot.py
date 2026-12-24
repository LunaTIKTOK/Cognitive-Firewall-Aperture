from __future__ import annotations

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from itertools import product
from pathlib import Path
from typing import get_args
from unittest.mock import patch

from intent_classification import IntentClass
from policy_snapshot import (
    MAX_PACKS, MAX_RULES, MAX_TOTAL_BYTES, PolicyError, PolicySnapshot, evaluate_advisory,
)
from runtime_governance import Constraint, RuntimeState as State, evaluate_runtime_governance

ROOT = Path(__file__).resolve().parents[1]
NAMES = ('financial_pack.json', 'privacy_pack.json', 'brand_pack.json', 'system_pack.json')
PACKS = [str(ROOT / 'packs' / name) for name in NAMES]


def request(current=State.TRANSACTION, following=State.READ_ONLY, intent='PAYMENT'):
    return dict(
        current_state=current, requested_next_state=following, intent_class=intent,
        tool_name='transfer', actor_identity_ok=True, approval_token_present=False,
        solvency_ok=True, reputation_tier='NORMAL',
    )


def compiled(snapshot, **kwargs):
    return evaluate_runtime_governance(
        policy_snapshot=snapshot, expected_revision=snapshot.revision, **kwargs
    )


class SnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snapshot = PolicySnapshot(PACKS)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'test.json'
        self.pack = json.loads(Path(PACKS[2]).read_text(encoding='utf-8'))

    def write(self, pack=None):
        self.path.write_text(json.dumps(self.pack if pack is None else pack), encoding='utf-8')
        return self.path

    def test_exhaustive_real_pack_parity(self):
        profiles = (
            dict(approval_token_present=True),
            dict(actor_identity_ok=False, solvency_ok=False, context={'contains_pii': True},
                 reputation_tier='HIGH_RISK'),
            dict(approval_token_present=True, solvency_ok=False, context={'contains_pii': True},
                 reputation_tier='QUARANTINED', soft_override_justification='reviewed'),
            dict(context={'contains_pii': False}, reputation_tier='HIGH_RISK',
                 constraints=[Constraint('CUSTOM', 'SOFT', denied_tools={'transfer'})]),
        )
        for current, following, intent, profile in product(
            State, State, get_args(IntentClass), profiles
        ):
            kwargs = request(current, following, intent) | profile
            with self.subTest(current=current, following=following, intent=intent, profile=profile):
                legacy = evaluate_runtime_governance(policy_pack_paths=PACKS, **kwargs)
                self.assertEqual(compiled(self.snapshot, **kwargs), legacy)

    def test_duplicate_ids_and_last_correction(self):
        paths = [PACKS[0], PACKS[0]]
        snapshot = PolicySnapshot(paths)
        result = compiled(snapshot, **request())
        self.assertEqual(result, evaluate_runtime_governance(policy_pack_paths=paths, **request()))
        self.assertEqual([v.policy_id for v in result.violated_policies], ['FIN-001'] * 3)
        self.assertEqual(result.correction_requirement.required_fields, ['approval_token'])

    def test_goal_alone_and_goal_after_hard(self):
        kwargs = request(State.DRAFTING, State.TRANSACTION, 'UNKNOWN')
        result = compiled(self.snapshot, **kwargs)
        self.assertEqual(result.status, 'ALLOW')
        self.assertEqual(result.violated_policies, [])
        kwargs['actor_identity_ok'] = False
        result = compiled(self.snapshot, **kwargs)
        self.assertEqual([v.policy_id for v in result.violated_policies], ['IDENTITY-001', 'SYS-002'])
        self.assertEqual(result.correction_requirement.required_action, 'RETRY_WITH_SOURCE')
        self.assertFalse(result.human_review_required)

    def test_wildcards_and_order(self):
        rule = self.pack['rules'][0]
        rule.update(applies_in_states=[], allowed_next_states=[], intent_classes=[], level='soft')
        self.pack['rules'].append(rule | {'id': 'LAST', 'required_action': 'LAST_ACTION'})
        snapshot = PolicySnapshot([self.write()])
        for current, following, intent in product(State, State, get_args(IntentClass)):
            kwargs = request(current, following, intent)
            result = compiled(snapshot, **kwargs)
            self.assertEqual(result, evaluate_runtime_governance(policy_pack_paths=[str(self.path)], **kwargs))
            self.assertEqual(result.correction_requirement.required_action, 'LAST_ACTION')

    def test_revision_and_explicit_replacement(self):
        kwargs = request(State.DRAFTING, State.TRANSACTION, 'COMMUNICATION')
        old = PolicySnapshot([self.write()])
        before = compiled(old, **kwargs)
        self.assertEqual(old.revision, PolicySnapshot([self.path]).revision)
        self.pack['rules'][0]['id'] = 'CHANGED'
        new = PolicySnapshot([self.write()])
        self.assertNotEqual(old.revision, new.revision)
        self.assertNotEqual(before, compiled(new, **kwargs))
        self.assertEqual(before, compiled(old, **kwargs))
        self.path.write_bytes(b'{')
        with self.assertRaises(PolicyError):
            PolicySnapshot([self.path])
        self.path.unlink()
        self.assertEqual(before, compiled(old, **kwargs))
        tagged = evaluate_advisory(snapshot=old, expected_revision=old.revision, **kwargs)
        self.assertEqual((tagged.revision, tagged.decision), (old.revision, before))
        with self.assertRaises(ValueError):
            evaluate_advisory(snapshot=new, expected_revision=old.revision, **kwargs)

    def test_digest_binds_bytes_names_order_and_multiplicity(self):
        self.write()
        other = self.path.with_name('other.json')
        other.write_bytes(self.path.read_bytes())
        def revision(*paths):
            return PolicySnapshot(paths).revision
        original = revision(self.path)
        self.assertNotEqual(original, revision(other))
        self.assertNotEqual(original, revision(self.path, self.path))
        self.assertNotEqual(revision(self.path, other), revision(other, self.path))
        self.path.write_bytes(self.path.read_bytes() + b'\r\n')
        self.assertNotEqual(original, revision(self.path))

    def test_no_implicit_fallback(self):
        snapshot = self.snapshot
        for options in (
            {'policy_snapshot': snapshot},
            {'policy_snapshot': snapshot, 'expected_revision': ''},
            {'policy_snapshot': snapshot, 'expected_revision': 'wrong'},
            {'expected_revision': snapshot.revision},
            {'policy_snapshot': snapshot, 'expected_revision': snapshot.revision, 'policy_pack_paths': []},
            {'policy_snapshot': snapshot, 'expected_revision': snapshot.revision, 'policy_pack_paths': PACKS},
        ):
            with self.subTest(options=tuple(options)), self.assertRaises(ValueError):
                evaluate_runtime_governance(**request(), **options)
        with self.assertRaises(TypeError):
            evaluate_advisory(snapshot=None, expected_revision='invalid', **request())
        self.assertEqual(evaluate_runtime_governance(**request()),
                         evaluate_runtime_governance(policy_pack_paths=[], **request()))

    def test_rejects_unprovisioned_and_overridden_snapshots(self):
        class Fake:
            revision = 'fake'

            def matching_rules(self, *args):
                return ()

        class Overridden(PolicySnapshot):
            def matching_rules(self, *args):
                return ()

        for snapshot in (Fake(), Overridden(PACKS)):
            with self.subTest(kind=type(snapshot).__name__):
                with self.assertRaises(TypeError):
                    compiled(snapshot, **request())
                with self.assertRaises(TypeError):
                    evaluate_advisory(snapshot=snapshot, expected_revision=snapshot.revision,
                                      **request())

    def test_reinitialization_rejected(self):
        snapshot = PolicySnapshot(PACKS)
        revision = snapshot.revision
        before = compiled(snapshot, **request())
        with patch.object(Path, 'open', side_effect=AssertionError('unexpected read')):
            with self.assertRaises(PolicyError):
                snapshot.__init__([PACKS[2]])
        self.assertEqual(snapshot.revision, revision)
        self.assertEqual(compiled(snapshot, **request()), before)

    def test_immutable_and_detached_results(self):
        snapshot = self.snapshot
        with self.assertRaises(FrozenInstanceError):
            snapshot.revision = 'changed'
        with self.assertRaises(TypeError):
            snapshot._current['DRAFTING'] = 0
        with self.assertRaises(FrozenInstanceError):
            snapshot._rules[0].id = 'changed'
        self.assertIsInstance(snapshot._rules[0].required_fields, tuple)
        result = compiled(snapshot, **request())
        result.correction_requirement.required_fields.clear()
        result.violated_policies.clear()
        self.assertEqual(compiled(snapshot, **request()).correction_requirement.required_fields,
                         ['approval_token'])

    def test_concurrent_evaluation_without_io_or_parsing(self):
        requests = [request(a, b, i) for a, b, i in product(State, State, get_args(IntentClass))]
        expected = [evaluate_runtime_governance(policy_pack_paths=PACKS, **r) for r in requests]
        def run(kwargs):
            return compiled(self.snapshot, **kwargs)
        with patch.object(Path, 'open', side_effect=AssertionError('unexpected file read')), \
             patch('json.loads', side_effect=AssertionError('unexpected JSON parse')), \
             patch('runtime_governance._rule_applies', side_effect=AssertionError('legacy matching')):
            with ThreadPoolExecutor(max_workers=8) as pool:
                self.assertEqual(list(pool.map(run, requests * 3)), expected * 3)

    def test_invalid_sources(self):
        for paths in (None, [], (), 'pack.json', {'pack.json'}, [None], [''],
                      [self.path], [self.path.parent], [self.path] * (MAX_PACKS + 1)):
            with self.subTest(paths=repr(paths)[:80]), self.assertRaises(PolicyError):
                PolicySnapshot(paths)

    def test_invalid_json(self):
        valid = json.dumps(self.pack)
        for content in (
            b'\xff', b'{', b'null', b'[]', b'{}', b'{"rules":[],"rules":[]}',
            valid.replace('"id":', '"id":"duplicate","id":').encode(),
            valid.replace('"version": 1', '"version": NaN').encode(),
            valid.replace('"version": 1', '"version": Infinity').encode(),
        ):
            self.path.write_bytes(content)
            with self.subTest(content=content[:40]), self.assertRaises(PolicyError):
                PolicySnapshot([self.path])

    def test_strict_schema(self):
        rule = self.pack['rules'][0]
        invalid = [self.pack | {key: value} for key, value in (
            ('pack', ''), ('version', True), ('version', 1.0), ('description', 42),
            ('rules', []), ('rules', {}), ('rules', [None]), ('unexpected', True),
        )]
        invalid.extend({k: v for k, v in self.pack.items() if k != key}
                       for key in ('pack', 'version', 'rules'))
        invalid_rules = [{k: v for k, v in rule.items() if k != key} for key in rule]
        invalid_rules.extend(rule | {key: value} for key, value in (
            ('id', 1), ('level', 'UNKNOWN'), ('level', False), ('violation_type', None),
            ('required_action', ''), ('human_review_required', 'false'),
            ('human_review_required', 1), ('applies_in_states', ['INVALID']),
            ('allowed_next_states', ['INVALID']), ('intent_classes', ['INVALID']),
            ('intent_classes', 'TRADE'), ('required_fields', [1]),
            ('required_fields', None), ('unexpected', 1),
        ))
        invalid.extend(self.pack | {'rules': [r]} for r in invalid_rules)
        for pack in invalid:
            with self.subTest(pack=pack), self.assertRaises(PolicyError):
                PolicySnapshot([self.write(pack)])

    def test_structure_limits_before_json_decode(self):
        for content in (
            b'[[[[[0]]]]]',
            b'[' + b'{},' * (MAX_RULES + 1) + b'{}]',
            b'[' + b'[],' * (4 * MAX_RULES + 1) + b'[]]',
        ):
            self.path.write_bytes(content)
            with patch('policy_snapshot.json.loads', side_effect=AssertionError('decoded')):
                with self.assertRaises(PolicyError):
                    PolicySnapshot([self.path])

    def test_structural_characters_in_strings_preserve_parity(self):
        rule = self.pack['rules'][0]
        rule.update(applies_in_states=[], allowed_next_states=[], intent_classes=[],
                    required_fields=['[[[[[{{{{{', '"', '\\', '}]', 'é', 'a\rb'],
                    violation_type='escaped " quote and \\ slash {{{{{')
        snapshot = PolicySnapshot([self.write()])
        self.assertEqual(compiled(snapshot, **request()),
                         evaluate_runtime_governance(policy_pack_paths=[str(self.path)], **request()))

    def test_numeric_token_limits(self):
        self.pack['version'] = 1
        valid = json.dumps(self.pack)
        for token in ('1' * 4301, '1e999999', '1.0'):
            self.path.write_text(valid.replace('"version": 1', '"version": ' + token),
                                 encoding='utf-8')
            with self.assertRaises(PolicyError):
                PolicySnapshot([self.path])

    def test_limits(self):
        self.path.write_bytes(b' ' * (MAX_TOTAL_BYTES + 1))
        with patch.object(Path, 'open', side_effect=AssertionError('oversized file opened')):
            with self.assertRaises(PolicyError):
                PolicySnapshot([self.path])
        self.write()
        with patch('policy_snapshot.MAX_TOTAL_BYTES', self.path.stat().st_size):
            with self.assertRaises(PolicyError):
                PolicySnapshot([self.path, self.path])
        with patch('policy_snapshot.MAX_RULES', 1):
            with self.assertRaises(PolicyError):
                PolicySnapshot([self.path, self.path])
        self.assertGreater(MAX_RULES, 1)


if __name__ == '__main__':
    unittest.main()

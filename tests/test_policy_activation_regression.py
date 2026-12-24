"""Independent regressions runnable against the original and corrected APIs."""

import inspect
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from policy_activation import ActivationError, PolicyStore, make_head
from policy_snapshot import PolicySnapshot, evaluate_advisory
from runtime_governance import RuntimeState

KEY = b'independent-synthetic-fixture-only-' * 2
NS = 'independent-local-review'
ZERO = '0' * 64


def make_candidate(snapshot, previous=None):
    fields = dict(namespace=NS, key=KEY, snapshot=snapshot,
                  epoch=1 if previous is None else previous.epoch + 1,
                  previous_digest=ZERO if previous is None else previous.digest)
    if 'previous_revision' in inspect.signature(make_head).parameters:
        fields['previous_revision'] = None if previous is None else previous.revision
    return make_head(**fields)


def request():
    return dict(current_state=RuntimeState.TRANSACTION,
                requested_next_state=RuntimeState.READ_ONLY,
                intent_class='PAYMENT', tool_name='synthetic',
                actor_identity_ok=True, approval_token_present=False,
                solvency_ok=True, reputation_tier='NORMAL')


def evaluate(store, snapshot, pin, **extra):
    fields = request() | extra
    if 'pin' in inspect.signature(store.evaluate).parameters:
        return store.evaluate(snapshot=snapshot, pin=pin, **fields)
    return store.evaluate(snapshot=snapshot, expected_epoch=pin.epoch,
                          expected_revision=pin.revision, **fields)


class IndependentActivationRegressions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'main.sqlite'
        self.a, self.b, self.c = [self.snapshot(x) for x in ('A', 'B', 'C')]
        self.store = PolicyStore(self.path, namespace=NS, key=KEY)
        self.first = make_candidate(self.a)
        self.second = make_candidate(self.b, self.first)
        self.store.create(snapshot=self.a, head=self.first)

    def snapshot(self, name):
        rule = dict(id=name, level='HARD', applies_in_states=[],
                    allowed_next_states=[], intent_classes=[],
                    violation_type='SYNTHETIC', required_action='REVIEW',
                    human_review_required=True, required_fields=[])
        path = self.root / (name + '.json')
        path.write_text(json.dumps(dict(pack=name, version=1, rules=[rule])),
                        encoding='utf-8')
        return PolicySnapshot([path])

    def commit(self):
        return self.store.activate(snapshot=self.b, head=self.second,
                                   prior=self.first.pin)

    def alternate_history(self):
        other = PolicyStore(self.root / 'alternate.sqlite', namespace=NS, key=KEY)
        first = make_candidate(self.c)
        second = make_candidate(self.b, first)
        other.create(snapshot=self.c, head=first)
        other.activate(snapshot=self.b, head=second, prior=first.pin)
        self.assertEqual(second.epoch, self.second.epoch)
        self.assertEqual(second.revision, self.second.revision)
        self.assertNotEqual(second.digest, self.second.digest)
        return other, second

    def test_retry_rejects_wrong_revision_after_commit(self):
        self.commit()
        wrong = replace(self.first.pin, revision=self.c.revision)
        with self.assertRaises(ActivationError):
            self.store.activate(snapshot=self.b, head=self.second, prior=wrong)
        self.assertEqual(self.commit(), self.second)

    def test_retry_rejects_wrong_predecessor_with_same_revision(self):
        self.commit()
        _, alternate = self.alternate_history()
        third = make_candidate(self.c, self.second)
        self.store.activate(snapshot=self.c, head=third, prior=self.second.pin)
        with self.assertRaises(ActivationError):
            self.store.activate(snapshot=self.c, head=third, prior=alternate.pin)
        self.assertEqual(self.store.read(snapshot=self.c, pin=third.pin), third)

    def test_pin_distinguishes_equal_epoch_revision_histories(self):
        self.commit()
        _, alternate = self.alternate_history()
        self.assertNotEqual(self.second.pin, alternate.pin)

    def test_read_rejects_alternate_authenticated_history(self):
        self.commit()
        other, alternate = self.alternate_history()
        with self.assertRaises(ActivationError):
            other.read(snapshot=self.b, pin=self.second.pin)
        self.assertEqual(other.read(snapshot=self.b, pin=alternate.pin), alternate)

    def test_advisory_rejects_alternate_history_before_evaluation(self):
        self.commit()
        other, _ = self.alternate_history()
        with patch('policy_activation.evaluate_advisory') as evaluator:
            with self.assertRaises(ActivationError):
                evaluate(other, self.b, self.second.pin)
            evaluator.assert_not_called()

    def test_reactivation_receipts_retain_epoch_and_digest(self):
        before = evaluate(self.store, self.a, self.first.pin)
        repeated = make_candidate(self.a, self.first)
        self.store.activate(snapshot=self.a, head=repeated, prior=self.first.pin)
        after = evaluate(self.store, self.a, repeated.pin)
        self.assertNotEqual(before, after, 'Reactivation lost its policy identity')
        self.assertEqual(before.pin, self.first.pin)
        self.assertEqual(after.pin, repeated.pin)
        self.assertEqual((before.pin.epoch, after.pin.epoch), (1, 2))
        self.assertEqual(before.pin.head_digest, self.first.digest)
        self.assertEqual(after.pin.head_digest, repeated.digest)
        expected = evaluate_advisory(snapshot=self.a,
                                     expected_revision=self.a.revision, **request())
        self.assertEqual(before.evaluation, expected)
        self.assertEqual(after.evaluation, expected)

    def test_silent_post_update_change_must_rollback(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TRIGGER alter_result AFTER UPDATE OF epoch ON policy_head '
                       'BEGIN UPDATE policy_head SET mac=zeroblob(32) WHERE slot=1; END')
        with self.assertRaises(ActivationError):
            self.commit()
        self.assertEqual(self.store.read(snapshot=self.a, pin=self.first.pin), self.first)

    def test_namespace_rejects_embedded_nul(self):
        with self.assertRaises(ActivationError):
            PolicyStore(self.path, namespace='test\x00suffix', key=KEY)

    def test_namespace_rejects_invalid_unicode_consistently(self):
        with self.assertRaises(ActivationError):
            PolicyStore(self.path, namespace='\ud800', key=KEY)

    def test_namespace_has_utf8_byte_bound(self):
        with self.assertRaises(ActivationError):
            PolicyStore(self.path, namespace='\u00e9' * 128, key=KEY)

    def test_unknown_source_argument_is_never_forwarded(self):
        with patch('policy_activation.evaluate_advisory') as evaluator:
            with self.assertRaises(ActivationError):
                evaluate(self.store, self.a, self.first.pin,
                         arbitrary_policy_path='untrusted.json')
            evaluator.assert_not_called()

    def test_existing_source_rejections_remain_effective(self):
        for extra in ({'policy_pack_paths': None}, {'policy_pack_paths': []},
                      {'policy_snapshot': self.b}):
            with self.subTest(extra=extra), self.assertRaises(ActivationError):
                evaluate(self.store, self.a, self.first.pin, **extra)


if __name__ == '__main__':
    unittest.main()

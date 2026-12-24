"""Synthetic local fixtures only."""

import hashlib
import hmac
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from unittest.mock import patch

from policy_activation import (
    ActivationError, AdvisoryReceipt, Head, Pin, PolicyStore, make_head,
)
from policy_snapshot import PolicySnapshot, evaluate_advisory
from runtime_governance import RuntimeState

ROOT = Path(__file__).resolve().parents[1]
KEY = b'synthetic-test-key-only-' * 2
NS = 'synthetic-local'
ZERO = '0' * 64
MAX_EPOCH = (1 << 63) - 1


def candidate(snapshot, previous=None, **changes):
    fields = dict(namespace=NS, key=KEY, snapshot=snapshot,
                  epoch=1 if previous is None else previous.epoch + 1,
                  previous_digest=ZERO if previous is None else previous.digest,
                  previous_revision=None if previous is None else previous.revision)
    return make_head(**(fields | changes))


def request():
    return dict(current_state=RuntimeState.TRANSACTION,
                requested_next_state=RuntimeState.READ_ONLY, intent_class='PAYMENT',
                tool_name='synthetic', actor_identity_ok=True,
                approval_token_present=False, solvency_ok=True,
                reputation_tier='NORMAL')


class ActivationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.path = self.directory / 'head.sqlite'
        self.a, self.b, self.c = [self.snapshot(name) for name in ('A', 'B', 'C')]
        self.store = self.reopen()
        self.first = candidate(self.a)
        self.second = candidate(self.b, self.first)
        self.store.create(snapshot=self.a, head=self.first)

    def snapshot(self, name):
        rule = dict(id=name, level='HARD', applies_in_states=[], allowed_next_states=[],
                    intent_classes=[], violation_type='SYNTHETIC', required_action='REVIEW',
                    human_review_required=True, required_fields=[])
        path = self.directory / (name + '.json')
        path.write_text(json.dumps(dict(pack=name, version=1, rules=[rule])),
                        encoding='utf-8')
        return PolicySnapshot([path])

    def reopen(self, key=KEY, namespace=NS):
        return PolicyStore(self.path, namespace=namespace, key=key)

    def advance(self):
        return self.store.activate(snapshot=self.b, head=self.second, prior=self.first.pin)

    def assert_current(self, snapshot, head):
        self.assertEqual(self.reopen().read(snapshot=snapshot, pin=head.pin), head)

    def test_explicit_creation_and_missing_database(self):
        with self.assertRaises(FileExistsError):
            self.store.create(snapshot=self.a, head=self.first)
        self.path.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            self.reopen().read(snapshot=self.a, pin=self.first.pin)
        with self.assertRaises(sqlite3.OperationalError):
            self.advance()
        self.assertFalse(self.path.exists())
        for snapshot, head in ((self.b, self.second), (self.b, self.first),
                               (self.a, replace(self.first, mac=bytes(32)))):
            with self.assertRaises(ActivationError):
                self.store.create(snapshot=snapshot, head=head)
            self.assertFalse(self.path.exists())

    def test_authenticated_format(self):
        for head in (self.first, self.second):
            fields = [NS, head.epoch, head.revision,
                      head.previous_digest, head.previous_revision]
            message = b'CFA-policy-activation-v2\x00' + json.dumps(
                fields, ensure_ascii=True, separators=(',', ':')
            ).encode('ascii')
            mac = hmac.digest(KEY, message, 'sha256')
            digest = hashlib.sha256(message + mac).hexdigest()
            self.assertEqual(head.message(), message)
            self.assertEqual(head.mac, mac)
            self.assertEqual(head.pin, Pin(head.epoch, head.revision, digest))

    def test_mac_key_namespace_and_stored_tampering(self):
        for store in (self.reopen(key=b'x' * 32), self.reopen(namespace='other')):
            with self.assertRaises(ActivationError):
                store.read(snapshot=self.a, pin=self.first.pin)
        for head in (replace(self.second, mac=bytes(32)),
                     replace(self.second, previous_revision=self.c.revision),
                     candidate(self.b, self.first, namespace='other'),
                     candidate(self.b, self.first, key=b'y' * 32)):
            with self.assertRaises(ActivationError):
                self.store.activate(snapshot=self.b, head=head, prior=self.first.pin)
        self.assert_current(self.a, self.first)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE policy_head SET mac=?', (bytes(32),))
        with self.assertRaises(ActivationError):
            self.store.read(snapshot=self.a, pin=self.first.pin)
        with self.assertRaises(ActivationError):
            self.advance()

    def test_stored_predecessor_revision_is_authenticated(self):
        self.advance()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE policy_head SET previous_revision=?',
                       (self.c.revision,))
        with self.assertRaises(ActivationError):
            self.store.read(snapshot=self.b, pin=self.second.pin)
        with self.assertRaises(ActivationError):
            self.advance()

    def test_exact_retry_stale_conflict_and_link(self):
        for head in (candidate(self.b, self.first, epoch=3),
                     candidate(self.b, self.first, previous_digest='f' * 64),
                     candidate(self.b, self.first, previous_revision=self.c.revision)):
            with self.assertRaises(ActivationError):
                self.store.activate(snapshot=self.b, head=head, prior=self.first.pin)
        self.assert_current(self.a, self.first)
        wrong_pins = [replace(self.first.pin, revision=self.c.revision),
                      replace(self.first.pin, head_digest='f' * 64),
                      replace(self.first.pin, epoch=2),
                      candidate(self.c).pin, None, (1, self.a.revision)]
        for prior in wrong_pins:
            with self.assertRaises(ActivationError):
                self.store.activate(snapshot=self.b, head=self.second, prior=prior)
        self.assertEqual(self.advance(), self.second)
        self.assertEqual(self.advance(), self.second)
        for prior in wrong_pins:
            with self.subTest(prior=prior), self.assertRaises(ActivationError):
                self.reopen().activate(snapshot=self.b, head=self.second, prior=prior)
        self.assert_current(self.b, self.second)
        with self.assertRaises(ActivationError):
            self.store.activate(snapshot=self.c, head=candidate(self.c, self.first),
                                prior=self.first.pin)
        third = candidate(self.c, self.second)
        self.store.activate(snapshot=self.c, head=third, prior=self.second.pin)
        with self.assertRaises(ActivationError):
            self.advance()
        self.assert_current(self.c, third)

    def test_same_epoch_revision_alternate_histories(self):
        self.advance()
        other = PolicyStore(self.directory / 'other.sqlite', namespace=NS, key=KEY)
        alternate_first = candidate(self.c)
        alternate_second = candidate(self.b, alternate_first)
        other.create(snapshot=self.c, head=alternate_first)
        other.activate(snapshot=self.b, head=alternate_second, prior=alternate_first.pin)
        self.assertEqual(self.second.epoch, alternate_second.epoch)
        self.assertEqual(self.second.revision, alternate_second.revision)
        self.assertNotEqual(self.second.pin, alternate_second.pin)
        for store, bad in ((self.store, alternate_second.pin),
                           (other, self.second.pin)):
            with self.assertRaises(ActivationError):
                store.read(snapshot=self.b, pin=bad)
            with patch('policy_activation.evaluate_advisory') as evaluate:
                with self.assertRaises(ActivationError):
                    store.evaluate(snapshot=self.b, pin=bad, **request())
                evaluate.assert_not_called()
        third = candidate(self.a, self.second)
        with self.assertRaises(ActivationError):
            other.activate(snapshot=self.a, head=third, prior=self.second.pin)
        self.assertEqual(other.read(snapshot=self.b, pin=alternate_second.pin),
                         alternate_second)

    def test_retained_database_rollback_requires_external_pin(self):
        retained = self.directory / 'retained.sqlite'
        shutil.copyfile(self.path, retained)
        trusted = self.advance().pin
        shutil.copyfile(retained, self.path)
        store = self.reopen()
        for snapshot in (self.a, self.b):
            with self.assertRaises(ActivationError):
                store.read(snapshot=snapshot, pin=trusted)
        self.assertEqual(store.read(snapshot=self.a, pin=self.first.pin), self.first)

    def test_competing_independent_connections(self):
        barrier = threading.Barrier(2)

        def run(snapshot):
            store = self.reopen()
            head = candidate(snapshot, self.first)
            barrier.wait(timeout=10)
            try:
                return store.activate(snapshot=snapshot, head=head, prior=self.first.pin)
            except ActivationError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, (self.b, self.c)))
        self.assertEqual(results.count(None), 1)
        winner = next(head for head in results if head is not None)
        snapshot = self.b if winner.revision == self.b.revision else self.c
        self.assert_current(snapshot, winner)

    def test_concurrent_identical_retry(self):
        barrier = threading.Barrier(2)

        def run(_):
            store = self.reopen()
            barrier.wait(timeout=10)
            return store.activate(snapshot=self.b, head=self.second, prior=self.first.pin)

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(run, range(2))), [self.second] * 2)
        self.assert_current(self.b, self.second)

    def test_post_update_verification_rolls_back(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TRIGGER corrupt AFTER UPDATE OF epoch ON policy_head '
                       'BEGIN UPDATE policy_head SET mac=zeroblob(32) WHERE slot=1; END')
        with self.assertRaises(ActivationError):
            self.advance()
        self.assert_current(self.a, self.first)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('DROP TRIGGER corrupt')
        self.assertEqual(self.advance(), self.second)

    def test_sql_failure_rolls_back(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TRIGGER abort_update AFTER UPDATE ON policy_head "
                       "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.advance()
        self.assert_current(self.a, self.first)

    def test_absent_row_fails_closed(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('DELETE FROM policy_head')
        with self.assertRaises(ActivationError):
            self.store.read(snapshot=self.a, pin=self.first.pin)
        with self.assertRaises(ActivationError):
            self.advance()

    def test_crash_after_update_before_commit(self):
        script = '''
import os, sqlite3, sys
from pathlib import Path
from unittest.mock import patch
from policy_activation import PolicyStore, make_head
from policy_snapshot import PolicySnapshot
path = Path(sys.argv[1])
key = b'synthetic-test-key-only-' * 2
store = PolicyStore(path, namespace='synthetic-local', key=key)
a, b = [PolicySnapshot([path.parent / name]) for name in ('A.json', 'B.json')]
first = make_head(namespace='synthetic-local', key=key, snapshot=a,
                  epoch=1, previous_digest='0' * 64)
second = make_head(namespace='synthetic-local', key=key, snapshot=b,
                   epoch=2, previous_digest=first.digest,
                   previous_revision=first.revision)
connect = sqlite3.connect
class CrashConnection(sqlite3.Connection):
    def execute(self, sql, *args):
        result = super().execute(sql, *args)
        if sql.startswith('UPDATE policy_head') and result.rowcount == 1:
            os._exit(73)
        return result
def crashing(*args, **kwargs):
    return connect(*args, factory=CrashConnection, **kwargs)
with patch('policy_activation.sqlite3.connect', crashing):
    store.activate(snapshot=b, head=second, prior=first.pin)
'''
        result = subprocess.run([sys.executable, '-c', script, str(self.path)],
                                cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 73, result.stderr)
        fresh = PolicySnapshot([self.directory / 'A.json'])
        self.assert_current(fresh, self.first)
        self.assertEqual(self.advance(), self.second)
        fresh = PolicySnapshot([self.directory / 'B.json'])
        self.assert_current(fresh, self.second)

    def test_expected_snapshot_and_advisory_parity(self):
        for snapshot, pin in ((self.b, self.first.pin),
                              (self.a, replace(self.first.pin, epoch=2)),
                              (self.a, replace(self.first.pin, revision=self.b.revision)),
                              (self.a, replace(self.first.pin, head_digest='f' * 64))):
            with self.assertRaises(ActivationError):
                self.store.evaluate(snapshot=snapshot, pin=pin, **request())
        with self.assertRaises(ActivationError):
            self.store.activate(snapshot=self.c, head=self.second, prior=self.first.pin)
        expected = evaluate_advisory(snapshot=self.a, expected_revision=self.a.revision,
                                     **request())
        with patch.object(Path, 'open', side_effect=AssertionError('pack reopened')):
            actual = self.store.evaluate(snapshot=self.a, pin=self.first.pin, **request())
        self.assertIs(type(actual), AdvisoryReceipt)
        self.assertEqual(actual.pin, self.first.pin)
        self.assertEqual(actual.evaluation, expected)
        with self.assertRaises(FrozenInstanceError):
            actual.pin = self.second.pin
        for source in ({'policy_pack_paths': []}, {'policy_pack_paths': None},
                       {'policy_snapshot': self.b}, {'path': str(self.path)},
                       {'expected_revision': self.a.revision}, {'expected_epoch': 1},
                       {'unknown_field': None}):
            with patch('policy_activation.evaluate_advisory') as evaluate:
                with self.assertRaises(ActivationError):
                    self.store.evaluate(snapshot=self.a, pin=self.first.pin,
                                        **request(), **source)
                evaluate.assert_not_called()
        with self.assertRaises(TypeError):
            self.store.evaluate(snapshot=self.a, expected_epoch=1,
                                expected_revision=self.a.revision, **request())

    def test_reactivated_revision_has_distinct_receipts(self):
        before = self.store.evaluate(snapshot=self.a, pin=self.first.pin, **request())
        repeated = candidate(self.a, self.first)
        self.store.activate(snapshot=self.a, head=repeated, prior=self.first.pin)
        after = self.reopen().evaluate(snapshot=self.a, pin=repeated.pin, **request())
        self.assertEqual(before.evaluation, after.evaluation)
        self.assertEqual((before.pin.epoch, after.pin.epoch), (1, 2))
        self.assertEqual(before.pin.revision, after.pin.revision)
        self.assertNotEqual(before.pin.head_digest, after.pin.head_digest)
        self.assertNotEqual(before, after)
        with self.assertRaises(ActivationError):
            self.store.evaluate(snapshot=self.a, pin=self.first.pin, **request())

    def test_receipt_identifies_selection_during_concurrent_change(self):
        def evaluate_then_advance(**kwargs):
            self.advance()
            return evaluate_advisory(**kwargs)

        with patch('policy_activation.evaluate_advisory', side_effect=evaluate_then_advance):
            receipt = self.store.evaluate(snapshot=self.a, pin=self.first.pin, **request())
        self.assertEqual(receipt.pin, self.first.pin)
        self.assert_current(self.b, self.second)

    def test_exact_types_and_bounds(self):
        class Derived(PolicySnapshot):
            pass

        for snapshot in (None, object(), Derived([self.directory / 'A.json'])):
            with self.assertRaises(TypeError):
                self.store.read(snapshot=snapshot, pin=self.first.pin)
            with self.assertRaises(TypeError):
                self.store.activate(snapshot=snapshot, head=self.second, prior=self.first.pin)
        for epoch in (True, False, 0, -1, 1.0, '1', 1 << 63):
            with self.assertRaises(ActivationError):
                Pin(epoch, self.a.revision, self.first.digest)
            with self.assertRaises(ActivationError):
                replace(self.second, epoch=epoch)
        self.assertEqual(Pin(MAX_EPOCH, self.a.revision, self.first.digest).epoch,
                         MAX_EPOCH)
        for value in (None, True, b'a' * 64, 'A' * 64, 'a' * 63, 'a' * 65,
                      'a' * 64 + '\n'):
            with self.assertRaises(ActivationError):
                replace(self.first.pin, revision=value)
            with self.assertRaises(ActivationError):
                replace(self.first.pin, head_digest=value)
            with self.assertRaises(ActivationError):
                replace(self.second, previous_revision=value)
        with self.assertRaises(ActivationError):
            replace(self.first.pin, head_digest=ZERO)
        for key in (True, 'x' * 32, b'short', b'x' * 31, bytearray(32)):
            with self.assertRaises(ActivationError):
                self.reopen(key=key)
        self.reopen(key=b'x' * 32)
        for namespace in ('', '  ', True, b'test', 'a\x00b', '\ud800',
                          'a' * 256, '\u00e9' * 128):
            with self.assertRaises(ActivationError):
                self.reopen(namespace=namespace)
        self.reopen(namespace='a' * 255)
        self.reopen(namespace='\u00e9' * 127 + 'a')
        for path in ('', ' ', None, ':memory:', 'a\x00b'):
            with self.assertRaises(ActivationError):
                PolicyStore(path, namespace=NS, key=KEY)
        for changes in (dict(mac=True), dict(mac=b'x'), dict(epoch=True),
                        dict(previous_digest=ZERO), dict(previous_digest='invalid'),
                        dict(previous_revision=None)):
            with self.assertRaises(ActivationError):
                replace(self.second, **changes)
        with self.assertRaises(ActivationError):
            replace(self.first, previous_revision=self.a.revision)
        with self.assertRaises(ActivationError):
            replace(self.first, previous_digest='a' * 64)
        with self.assertRaises(ActivationError):
            self.store.read(snapshot=self.a, pin=(1, self.a.revision))
        with self.assertRaises(TypeError):
            Pin(1, self.a.revision)
        with self.assertRaises(ActivationError):
            self.store.activate(snapshot=self.b, head=object(), prior=self.first.pin)
        self.assert_current(self.a, self.first)


if __name__ == '__main__':
    unittest.main()

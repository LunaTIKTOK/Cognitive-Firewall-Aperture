"""Offline integration tests, including abrupt exits of independent interpreters."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

if any(find_spec(n) is None for n in ('langchain_core', 'langgraph', 'pydantic')):
    raise unittest.SkipTest('Optional SDK dependencies absent')
if find_spec('langgraph.prebuilt') is None:
    raise unittest.SkipTest('Optional LangGraph prebuilt absent')

from langchain_core.messages import AIMessage
from langgraph.graph import END, START, MessagesState, StateGraph

from cfa_effect_reconciliation import EffectDispatch, SyntheticReceiver
from cfa_langchain_tool import AdvisoryFacts
from policy_activation import ActivationError, PolicyStore, make_head
from policy_snapshot import PolicySnapshot

ROOT = Path(__file__).resolve().parents[1]
POLICY_KEY = b'offline-policy-fixture-' * 2
EFFECT_KEY = b'offline-effect-fixture-' * 2
TEXT = 'Synthetic durable draft'
ARGS = {'text': TEXT}


def candidate(snapshot, prior=None):
    return make_head(namespace='pilot', key=POLICY_KEY, snapshot=snapshot,
        epoch=1 if prior is None else prior.epoch + 1,
        previous_digest='0' * 64 if prior is None else prior.digest,
        previous_revision=None if prior is None else prior.revision)


def owner_at(root, expiry):
    snapshot = PolicySnapshot([root / 'pack.json'])
    store = PolicyStore(root / 'sender.db', namespace='pilot', key=POLICY_KEY)
    receiver = SyntheticReceiver(root / 'receiver.db', 'lab', 'instance-01', EFFECT_KEY)
    return EffectDispatch(store, snapshot, candidate(snapshot).pin, 'grant-01',
        'owner', 'a' * 64, AdvisoryFacts(True, True, True, 'NORMAL'), TEXT,
        expiry, 'work-01', receiver)


def crash(root, expiry, phase):
    owner = owner_at(root, expiry)
    original = PolicyStore._connection
    deliver = SyntheticReceiver.deliver
    poll = SyntheticReceiver.poll

    @contextmanager
    def interrupted(store, *, write):
        with original(store, write=write) as db:
            yield db
            if write:
                row = db.execute('SELECT state FROM effect_outbox').fetchone()
                if phase == 'enqueue-before' and row == ('PENDING',):
                    assert db.in_transaction
                    assert db.execute('SELECT state FROM draft_permit').fetchone() == ('consumed',)
                    os._exit(71)
                if phase == 'ack-before' and row == ('ACKED',):
                    assert db.in_transaction
                    os._exit(74)
        if write and phase == 'ack-after' and row == ('ACKED',):
            os._exit(75)

    def stop_before_send(receiver, envelope, tag):
        assert poll(receiver, envelope, tag) is None
        assert owner.delivery_status()['state'] == 'UNKNOWN'
        os._exit(72)

    def lose_response(receiver, envelope, tag):
        receipt = deliver(receiver, envelope, tag)
        assert poll(receiver, envelope, tag) == receipt
        os._exit(73)

    with patch.object(PolicyStore, '_connection', interrupted):
        if phase == 'enqueue-before':
            owner.tool().invoke(ARGS)
        elif phase == 'before-send':
            with patch.object(SyntheticReceiver, 'deliver', stop_before_send):
                owner.recover(resend=True)
        elif phase == 'lost-response':
            with patch.object(SyntheticReceiver, 'deliver', lose_response):
                owner.recover(resend=True)
        elif phase == 'recover':
            result = owner.recover()
            print(json.dumps(result))
            return
        else:
            owner.recover(resend=True)
    raise AssertionError('Expected interruption point was not reached')


class EffectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.expiry = int(time.time()) + 3600
        rule = dict(id='pilot', level='HARD', applies_in_states=['READ_ONLY'],
            allowed_next_states=['TRANSACTION'], intent_classes=['DATA_ACCESS'],
            violation_type='SYNTHETIC', required_action='REVIEW',
            human_review_required=True, required_fields=[])
        (self.root / 'pack.json').write_text(json.dumps(
            dict(pack='pilot', version=1, rules=[rule])), encoding='utf-8')
        self.owner = self.fresh()
        self.head = candidate(self.owner.snapshot)
        self.owner.store.create(snapshot=self.owner.snapshot, head=self.head)
        self.owner.receiver.provision(sender_path=self.owner.store._path)
        self.owner.provision()
        self.owner.issue()

    def fresh(self):
        return owner_at(self.root, self.expiry)

    def enqueue(self):
        return self.owner.tool().invoke(ARGS)

    def message(self):
        with self.owner.store._connection(write=False) as db:
            return db.execute('SELECT envelope,tag FROM effect_outbox WHERE work_id=?',
                              (self.owner.work_id,)).fetchone()

    def counts(self, sender, receiver):
        with self.owner.store._connection(write=False) as db:
            for table in ('synthetic_draft', 'draft_receipt', 'effect_outbox'):
                self.assertEqual(db.execute('SELECT count(*) FROM ' + table).fetchone(),
                                 (sender,))
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
        with self.owner.receiver._connection(write=False) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM synthetic_effect').fetchone(),
                             (receiver,))
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))

    def child(self, phase, code=0):
        script = ('import runpy,sys; from pathlib import Path; '
                  'runpy.run_path(sys.argv[1])["crash"](Path(sys.argv[2]),'
                  'int(sys.argv[3]),sys.argv[4])')
        result = subprocess.run([sys.executable, '-c', script,
            str(Path(__file__).resolve()), str(self.root), str(self.expiry), phase],
            cwd=ROOT, capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, code, result.stderr)
        if not code:
            return json.loads(result.stdout.strip().splitlines()[-1])

    def rotate(self):
        head = candidate(self.owner.snapshot, self.head)
        self.owner.store.activate(snapshot=self.owner.snapshot, head=head, prior=self.head.pin)
        return replace(self.owner, pin=head.pin)

    def test_graph_and_original_tool_only_enqueue(self):
        tool = self.owner.tool()
        self.assertEqual(set(tool.tool_call_schema.model_json_schema()['properties']), {'text'})
        for key in ('work_id', 'receiver', 'key', 'recipient', 'grant_id', 'pin', 'resend'):
            with self.assertRaises(ValueError):
                tool.invoke(ARGS | {key: 'other'})
        with self.assertRaises(ActivationError):
            tool.invoke({'text': TEXT + ' '})
        self.counts(0, 0)
        builder = StateGraph(MessagesState)
        builder.add_node('tools', self.owner.node())
        builder.add_edge(START, 'tools')
        builder.add_edge('tools', END)
        calls = [dict(type='tool_call', name=tool.name, id=i, args=ARGS)
                 for i in ('first', 'second')]
        result = builder.compile().invoke({'messages': [AIMessage(content='', tool_calls=calls)]},
                                          config={'max_concurrency': 2})
        replies = result['messages'][1:]
        self.assertEqual(len(replies), 2)
        self.assertTrue(all(m.status == 'success' for m in replies))
        local = self.enqueue()
        self.assertTrue(all(json.loads(m.content) == local for m in replies))
        self.assertFalse(local['authorized'])
        self.assertEqual(self.owner.delivery_status()['state'], 'PENDING')
        self.counts(1, 0)

    def test_interruption_before_enqueue_commit(self):
        self.child('enqueue-before', 71)
        self.assertEqual(self.fresh().status()['state'], 'ready')
        self.counts(0, 0)
        self.enqueue()
        self.counts(1, 0)

    def test_interruption_before_send_then_lost_response(self):
        self.enqueue()
        self.child('before-send', 72)
        self.counts(1, 0)
        self.assertEqual(self.child('recover')['state'], 'UNKNOWN')
        self.counts(1, 0)
        self.child('lost-response', 73)
        self.counts(1, 1)
        self.assertEqual(self.fresh().delivery_status()['state'], 'UNKNOWN')
        result = self.child('recover')
        self.assertEqual(result['state'], 'ACKED')
        self.assertEqual(self.fresh().acknowledge(result['receipt']), result)
        self.assertEqual(self.fresh().recover(resend=True), result)
        self.counts(1, 1)

    def test_sender_ack_rollback_and_commit_response_loss(self):
        self.enqueue()
        self.child('ack-before', 74)
        self.assertEqual(self.fresh().delivery_status()['state'], 'UNKNOWN')
        self.counts(1, 1)
        self.child('ack-after', 75)
        saved = self.fresh().delivery_status()
        self.assertEqual(saved['state'], 'ACKED')
        self.assertEqual(self.child('recover'), saved)
        self.counts(1, 1)

    def test_concurrent_independent_receiver_transactions(self):
        self.enqueue()
        message = self.message()
        barrier = threading.Barrier(4)

        def attempt(_):
            owner = self.fresh()
            barrier.wait(timeout=10)
            return owner.receiver.deliver(*message)

        with ThreadPoolExecutor(max_workers=4) as pool:
            receipts = list(pool.map(attempt, range(4), timeout=25))
        self.assertEqual(len(set(receipts)), 1)
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.fresh().recover(resend=True),
                                    range(3), timeout=25))
        self.assertTrue(all(r['state'] == 'ACKED' and r['receipt'] == receipts[0]
                            for r in results))
        self.counts(1, 1)

    def test_failed_insert_rolls_back_and_work_survives_rotation(self):
        with self.owner.store._connection(write=True) as db:
            db.execute('CREATE TRIGGER fail BEFORE INSERT ON effect_outbox '
                       'BEGIN SELECT RAISE(IGNORE); END')
        with self.assertRaises(ActivationError):
            self.enqueue()
        self.assertEqual(self.owner.status()['state'], 'ready')
        self.counts(0, 0)
        with self.owner.store._connection(write=True) as db:
            db.execute('DROP TRIGGER fail')
        self.enqueue()
        other = replace(self.owner, grant_id='grant-02')
        other.issue()
        with self.assertRaises(sqlite3.IntegrityError):
            other.tool().invoke(ARGS)
        self.assertEqual(other.status()['state'], 'ready')
        current = self.rotate()
        for owner in (self.owner, current, other):
            with self.assertRaises(ActivationError):
                owner.tool().invoke(ARGS)
        newer = replace(current, grant_id='grant-03', text='Different approved draft')
        newer.issue()
        with self.assertRaises(sqlite3.IntegrityError):
            newer.tool().invoke({'text': newer.text})
        self.assertEqual(newer.status()['state'], 'ready')
        with self.assertRaises(ActivationError):
            newer.recover(resend=True)
        self.counts(1, 0)

    def test_historical_receipt_does_not_authorize_new_work(self):
        self.enqueue()
        self.owner.receiver.deliver(*self.message())
        self.rotate()
        self.assertTrue(self.owner.status()['stale'])
        with self.assertRaises(ActivationError):
            self.owner.revoke()
        with patch('cfa_atomic_dispatch.time.time_ns', return_value=self.expiry * 10**9):
            self.assertEqual(self.fresh().recover()['state'], 'ACKED')
            with self.assertRaises(ActivationError):
                self.enqueue()
        self.counts(1, 1)

    def test_stale_revoked_expired_and_failed_approval(self):
        denied = replace(self.owner, grant_id='denied', work_id='another',
                         facts=replace(self.owner.facts, approval_token_present=False))
        with self.assertRaises(ActivationError):
            denied.issue()
        with self.assertRaises(ActivationError):
            denied.tool().invoke(ARGS)
        revoked = replace(self.owner, grant_id='revoked', work_id='revoked-work')
        revoked.issue()
        revoked.revoke()
        with self.assertRaises(ActivationError):
            revoked.tool().invoke(ARGS)
        with self.assertRaises(ActivationError):
            revoked.recover(resend=True)
        expired = replace(self.owner, grant_id='expired', work_id='expired-work')
        expired.issue()
        with patch('cfa_atomic_dispatch.time.time_ns', return_value=self.expiry * 10**9):
            with self.assertRaises(ActivationError):
                expired.tool().invoke(ARGS)
        self.assertEqual(expired.status()['state'], 'expired')
        self.rotate()
        with self.assertRaises(ActivationError):
            self.enqueue()
        self.counts(0, 0)

    def test_exact_binding_tamper_and_unknown_receipt(self):
        self.enqueue()
        envelope, tag = self.message()
        receiver = self.owner.receiver
        for changes in (dict(work_id='different'), dict(principal='different'),
                        dict(text='different'), dict(evidence_digest='b' * 64),
                        dict(receiver=replace(receiver, recipient='foreign')),
                        dict(receiver=replace(receiver, instance='foreign')),
                        dict(receiver=replace(receiver, key=b'x' * 32))):
            other = replace(self.owner, **changes)
            for method in (other.status, other.delivery_status, other.recover):
                with self.assertRaises(ActivationError):
                    method()
        for altered, signature in ((envelope + ' ', tag), (envelope, b'x' * 32),
                                   ('x' * 16385, tag)):
            with self.assertRaises(ActivationError):
                receiver.deliver(altered, signature)
        for wrong in (replace(receiver, recipient='other'), replace(receiver, instance='other')):
            with self.assertRaises(ActivationError):
                wrong.deliver(envelope, tag)
        unknown = receiver._receipt(envelope, '0' * 32)
        for receipt in (unknown, '{}', None, 'x' * 16385):
            with self.assertRaises(ActivationError):
                self.owner.acknowledge(receipt)
        self.counts(1, 0)
        actual = receiver.deliver(envelope, tag)
        for change in (dict(grant_id='different'), dict(text='different'),
                       dict(pin=replace(self.owner.pin, head_digest='b' * 64))):
            conflicting = replace(self.owner, **change)
            altered = conflicting._binding()
            # Simulate a second validly authenticated producer with a conflicting binding.
            with self.assertRaises(ActivationError):
                receiver.deliver(altered, conflicting._tag(altered))
        for receipt in (unknown, actual + ' '):
            with self.assertRaises(ActivationError):
                self.owner.acknowledge(receipt)
        self.assertEqual(self.owner.acknowledge(actual)['state'], 'ACKED')
        self.counts(1, 1)

    def test_foreign_valid_receipt_and_timeout(self):
        self.enqueue()
        other = replace(self.owner, grant_id='grant-02', work_id='work-02')
        other.issue()
        other.tool().invoke(ARGS)
        foreign = other.recover(resend=True)['receipt']
        with self.assertRaises(ActivationError):
            self.owner.acknowledge(foreign)
        with patch.object(SyntheticReceiver, 'poll', side_effect=TimeoutError):
            self.assertEqual(self.owner.recover(resend=True)['state'], 'UNKNOWN')
        self.counts(2, 1)
        self.assertEqual(self.owner.recover()['state'], 'UNKNOWN')
        self.counts(2, 1)

    def test_missing_files_and_distinct_paths(self):
        with self.assertRaises(ActivationError):
            replace(self.owner, receiver=replace(self.owner.receiver, path=self.owner.store._path))
        with self.assertRaises(FileExistsError):
            self.owner.receiver.provision(sender_path=self.owner.store._path)
        self.enqueue()
        self.owner.receiver.path.unlink()
        self.assertEqual(self.owner.recover(resend=True)['state'], 'UNKNOWN')
        self.assertFalse(self.owner.receiver.path.exists())
        self.owner.store._path.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            self.owner.recover()
        self.assertFalse(self.owner.store._path.exists())

    def test_corrupt_readback_and_immutable_rows(self):
        self.enqueue()
        self.owner.recover(resend=True)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.owner.store._connection(write=True) as db:
                db.execute("UPDATE effect_outbox SET state='UNKNOWN',receipt=NULL")
        with self.assertRaises(sqlite3.IntegrityError):
            with self.owner.receiver._connection(write=True) as db:
                db.execute('DELETE FROM synthetic_effect')
        with self.owner.receiver._connection(write=True) as db:
            db.execute('DROP TRIGGER effect_fixed')
            db.execute("UPDATE synthetic_effect SET receipt='{}'")
        with self.assertRaises(ActivationError):
            self.owner.receiver.poll(*self.message())
        with self.owner.store._connection(write=True) as db:
            db.execute('DROP TRIGGER outbox_transition')
            db.execute("UPDATE effect_outbox SET receipt='{}'")
        with self.assertRaises(ActivationError):
            self.owner.delivery_status()
        with self.assertRaises(ActivationError):
            self.enqueue()


if __name__ == '__main__':
    unittest.main()

"""Offline native checkpoint experiments with independently reopened SQLite files."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, contextmanager
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from typing import TypedDict
from unittest.mock import patch

if any(find_spec(name) is None for name in ('langchain_core', 'langgraph', 'pydantic')):
    raise unittest.SkipTest('Optional SDK dependencies absent')
if find_spec('langgraph.checkpoint.sqlite') is None or find_spec('langgraph.prebuilt') is None:
    raise unittest.SkipTest('Optional SQLite checkpointer or prebuilt package absent')

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from cfa_checkpoint_recovery import CheckpointRecovery, ReconciliationRequired
from cfa_effect_reconciliation import EffectDispatch, SyntheticReceiver
from cfa_langchain_tool import AdvisoryFacts
from policy_activation import ActivationError, PolicyStore, make_head
from policy_snapshot import PolicySnapshot

ROOT = Path(__file__).resolve().parents[1]
POLICY_KEY = b'offline-policy-fixture-' * 2
EFFECT_KEY = b'offline-effect-fixture-' * 2
TEXT = 'Synthetic durable draft'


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


@contextmanager
def native_saver(path):
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True,
                                 check_same_thread=False)) as db:
        yield SqliteSaver(db, serde=JsonPlusSerializer(allowed_msgpack_modules=()))


class NaiveState(TypedDict):
    text: str


def naive(root, *, crash):
    path = root / 'naive-checkpoint.db'
    ledger = root / 'naive-ledger.db'
    if crash:
        with path.open('xb'):
            pass
        with closing(sqlite3.connect(ledger)) as db, db:
            db.execute('CREATE TABLE effects (text TEXT NOT NULL)')

    def append(state: NaiveState):
        with closing(sqlite3.connect(ledger.as_uri() + '?mode=rw', uri=True)) as db, db:
            db.execute('INSERT INTO effects VALUES (?)', (state['text'],))
        if crash:
            os._exit(80)
        return {'text': state['text']}

    builder = StateGraph(NaiveState)
    builder.add_node('append', append)
    builder.add_edge(START, 'append')
    builder.add_edge('append', END)
    config = {'configurable': {'thread_id': 'naive-synthetic-thread'}}
    with native_saver(path) as saver:
        graph = builder.compile(checkpointer=saver)
        return graph.invoke({'text': TEXT} if crash else None, config, durability='sync')


def child_main(root, expiry, phase):
    if phase.startswith('naive-'):
        return naive(root, crash=phase == 'naive-crash')
    owner = owner_at(root, expiry)
    runner = CheckpointRecovery(owner, root / 'checkpoint.db')
    if phase in ('resume', 'retry'):
        return runner.resume(resend=phase == 'retry')

    original_connection = PolicyStore._connection
    original_deliver = SyntheticReceiver.deliver
    original_poll = SyntheticReceiver.poll

    @contextmanager
    def interrupted(store, *, write):
        with original_connection(store, write=write) as db:
            yield db
            row = db.execute('SELECT state FROM effect_outbox').fetchone() if write else None
        if phase == 'after-enqueue' and row == ('PENDING',):
            os._exit(81)
        if phase == 'after-ack' and row == ('ACKED',):
            os._exit(84)

    def interrupted_delivery(receiver, envelope, tag):
        assert owner.delivery_status()['state'] == 'UNKNOWN'
        if phase == 'before-send':
            assert original_poll(receiver, envelope, tag) is None
            os._exit(82)
        receipt = original_deliver(receiver, envelope, tag)
        if phase == 'lost-response':
            assert original_poll(receiver, envelope, tag) == receipt
            os._exit(83)
        return receipt

    def before_enqueue(*args, **kwargs):
        os._exit(85)

    with patch.object(PolicyStore, '_connection', interrupted), \
            patch.object(SyntheticReceiver, 'deliver', interrupted_delivery):
        if phase == 'before-enqueue':
            with patch.object(EffectDispatch, 'tool', before_enqueue):
                runner.start(TEXT)
        else:
            runner.start(TEXT)
    raise AssertionError('Expected process interruption was not reached')


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / 'checkpoint.db'
        self.expiry = int(time.time()) + 3600
        rule = dict(id='pilot', level='HARD', applies_in_states=['READ_ONLY'],
            allowed_next_states=['TRANSACTION'], intent_classes=['DATA_ACCESS'],
            violation_type='SYNTHETIC', required_action='REVIEW',
            human_review_required=True, required_fields=[])
        (self.root / 'pack.json').write_text(json.dumps(
            dict(pack='pilot', version=1, rules=[rule])), encoding='utf-8')
        self.owner = owner_at(self.root, self.expiry)
        self.head = candidate(self.owner.snapshot)
        self.owner.store.create(snapshot=self.owner.snapshot, head=self.head)
        self.owner.receiver.provision(sender_path=self.owner.store._path)
        self.owner.provision()
        self.owner.issue()
        self.runner = CheckpointRecovery(self.owner, self.path)

    def child(self, phase, code=0):
        script = ('import json,runpy,sys; from pathlib import Path; '
                  'f=runpy.run_path(sys.argv[1])["child_main"]; '
                  'print(json.dumps(f(Path(sys.argv[2]),int(sys.argv[3]),sys.argv[4])))')
        result = subprocess.run([sys.executable, '-c', script,
            str(Path(__file__).resolve()), str(self.root), str(self.expiry), phase],
            cwd=ROOT, capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        if code == 0:
            return json.loads(result.stdout.strip().splitlines()[-1])

    @contextmanager
    def graph(self):
        with native_saver(self.path) as saver:
            yield self.runner._graph(saver, resend=False), self.runner._config()

    def counts(self, sender, receiver):
        with self.owner.store._connection(write=False) as db:
            for table in ('synthetic_draft', 'draft_receipt', 'effect_outbox'):
                self.assertEqual(db.execute('SELECT count(*) FROM ' + table).fetchone(),
                                 (sender,))
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
        with self.owner.receiver._connection(write=False) as db:
            rows = db.execute('SELECT work_id,effect,receipt FROM synthetic_effect').fetchall()
            self.assertEqual(len(rows), receiver)
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
        if rows:
            self.assertEqual(rows[0][:2], (self.owner.work_id, TEXT))
            return rows[0][2]

    def acknowledged(self, result):
        self.assertEqual(result['state'], 'ACKED')
        self.assertEqual(result, self.owner.delivery_status())
        self.assertEqual(result['receipt'], self.counts(1, 1))
        self.assertEqual(self.owner.acknowledge(result['receipt']), result)
        self.assertFalse(json.loads(result['receipt'])['body']['authorized'])
        self.assertEqual(self.child('resume'), result)
        with self.graph() as (graph, config):
            snapshot = graph.get_state(config)
            self.assertFalse(snapshot.next)
            self.assertEqual(snapshot.values, {'text': TEXT, 'completed': True})
        self.counts(1, 1)

    def rotate(self):
        head = candidate(self.owner.snapshot, self.head)
        self.owner.store.activate(snapshot=self.owner.snapshot, head=head, prior=self.head.pin)
        return replace(self.owner, pin=head.pin)

    def test_naive_native_graph_duplicates_after_lost_completion(self):
        def rows():
            with closing(sqlite3.connect(self.root / 'naive-ledger.db')) as db:
                return db.execute('SELECT text FROM effects').fetchall()

        self.child('naive-crash', 80)
        self.assertEqual(rows(), [(TEXT,)])
        self.child('naive-resume')
        self.assertEqual(rows(), [(TEXT,), (TEXT,)])

    def test_after_enqueue_before_graph_completion(self):
        self.child('after-enqueue', 81)
        self.assertEqual(self.owner.delivery_status()['state'], 'PENDING')
        self.counts(1, 0)
        with self.graph() as (graph, config):
            self.assertEqual(graph.get_state(config).next, ('enqueue',))
        self.acknowledged(self.child('resume'))

    def test_before_send_requires_explicit_owner_retry(self):
        self.child('before-send', 82)
        self.assertEqual(self.owner.delivery_status()['state'], 'UNKNOWN')
        self.counts(1, 0)
        with patch.object(SyntheticReceiver, 'deliver', side_effect=AssertionError('resend')):
            for _ in range(2):
                with self.assertRaises(ReconciliationRequired):
                    self.runner.resume()
        with self.graph() as (graph, config):
            self.assertEqual(graph.get_state(config).next, ('reconcile',))
        self.counts(1, 0)
        self.acknowledged(self.child('retry'))

    def test_receiver_commit_before_ack(self):
        self.child('lost-response', 83)
        receipt = self.counts(1, 1)
        self.assertEqual(self.owner.delivery_status()['state'], 'UNKNOWN')
        with patch.object(SyntheticReceiver, 'deliver', side_effect=AssertionError('resend')):
            result = self.runner.resume()
        self.assertEqual(result['receipt'], receipt)
        self.acknowledged(result)

    def test_after_ack_before_graph_completion(self):
        self.child('after-ack', 84)
        saved = self.owner.delivery_status()
        self.assertEqual(saved['state'], 'ACKED')
        with self.graph() as (graph, config):
            self.assertEqual(graph.get_state(config).next, ('reconcile',))
        result = self.child('resume')
        self.assertEqual(result, saved)
        self.acknowledged(result)

    def test_one_attempt_per_explicit_retry(self):
        self.child('before-send', 82)
        with patch.object(SyntheticReceiver, 'deliver', side_effect=TimeoutError) as deliver:
            with self.assertRaises(ReconciliationRequired):
                self.runner.resume(resend=True)
            self.assertEqual(deliver.call_count, 1)
            with self.assertRaises(ReconciliationRequired):
                self.runner.resume()
            self.assertEqual(deliver.call_count, 1)
        self.counts(1, 0)
        self.acknowledged(self.runner.resume(resend=True))

    def test_consumed_replay_survives_rotation_and_expiry(self):
        self.child('after-enqueue', 81)
        current = self.rotate()
        other = replace(current, grant_id='grant-02', work_id='work-02')
        other.issue()
        with patch('cfa_atomic_dispatch.time.time_ns', return_value=self.expiry * 10**9), \
                patch.object(EffectDispatch, 'tool', side_effect=AssertionError('reissued')):
            result = self.runner.resume()
            self.assertEqual(self.runner.resume(), result)
        self.assertEqual(other.status()['state'], 'ready')
        self.acknowledged(result)

    def test_unconsumed_expiry_is_latched(self):
        self.child('before-enqueue', 85)
        with patch('cfa_atomic_dispatch.time.time_ns', return_value=self.expiry * 10**9):
            with self.assertRaises(ActivationError):
                self.runner.resume()
        self.assertEqual(self.owner.status()['state'], 'expired')
        with self.assertRaises(ActivationError):
            self.runner.resume(resend=True)
        self.counts(0, 0)

    def test_unconsumed_revocation(self):
        self.child('before-enqueue', 85)
        self.owner.revoke()
        with self.assertRaises(ActivationError):
            self.runner.resume(resend=True)
        self.assertEqual(self.owner.status()['state'], 'revoked')
        self.counts(0, 0)

    def test_unconsumed_stale_policy(self):
        self.child('before-enqueue', 85)
        self.rotate()
        with self.assertRaises(ActivationError):
            self.runner.resume()
        self.assertEqual(self.owner.status()['state'], 'ready')
        self.counts(0, 0)

    def test_exact_proposal_and_owner_only_controls(self):
        for value in (TEXT + ' ', {'text': TEXT}, None, 1):
            with self.assertRaises(ActivationError):
                self.runner.start(value)
        self.assertFalse(self.path.exists())
        for key in ('resend', 'principal', 'grant_id', 'epoch', 'approval', 'key', 'path'):
            with self.assertRaises(TypeError):
                self.runner.start(TEXT, **{key: True})
        with self.assertRaises(TypeError):
            self.runner.resume(resend=1)
        self.counts(0, 0)

    def test_changed_binding_cannot_select_original_thread(self):
        self.child('before-enqueue', 85)
        receiver = self.owner.receiver
        for changes in (dict(text=TEXT + ' '), dict(principal='another'),
                        dict(evidence_digest='b' * 64), dict(work_id='work-02'),
                        dict(grant_id='grant-02'), dict(expires=self.expiry + 1),
                        dict(facts=replace(self.owner.facts, approval_token_present=False)),
                        dict(receiver=replace(receiver, key=b'x' * 32)),
                        dict(receiver=replace(receiver, instance='another'))):
            other = CheckpointRecovery(replace(self.owner, **changes), self.path)
            self.assertNotEqual(other._config(), self.runner._config())
            with self.assertRaises(ActivationError):
                other.resume(resend=True)
        self.counts(0, 0)

    def test_forged_payload_is_rejected_before_enqueue(self):
        self.child('before-enqueue', 85)
        with self.graph() as (graph, config):
            graph.update_state(config, {'text': 'Altered synthetic draft'}, as_node=START)
        with self.assertRaises(ActivationError):
            self.runner.resume(resend=True)
        self.assertEqual(self.owner.status()['state'], 'ready')
        self.counts(0, 0)

    def test_forged_routing_and_terminal_marker_do_not_authorize(self):
        self.child('before-enqueue', 85)
        with self.graph() as (graph, config):
            graph.update_state(config, {'completed': True}, as_node='enqueue')
        with self.assertRaises(ActivationError):
            self.runner.resume(resend=True)
        with self.graph() as (graph, config):
            graph.update_state(config, {'completed': True}, as_node='reconcile')
            self.assertFalse(graph.get_state(config).next)
        with self.assertRaises(ActivationError):
            self.runner.resume(resend=True)
        self.assertEqual(self.owner.status()['state'], 'ready')
        self.counts(0, 0)

    def test_terminal_checkpoint_cannot_substitute_for_verified_receipt(self):
        result = self.runner.start(TEXT)
        self.assertEqual(self.runner.resume(), result)
        with self.owner.store._connection(write=True) as db:
            db.execute('DROP TRIGGER outbox_transition')
            db.execute("UPDATE effect_outbox SET receipt='{}'")
        with self.assertRaises(ActivationError):
            self.runner.resume()
        self.counts(1, 1)

    def test_no_creation_on_resume_or_overwrite_on_start(self):
        with self.assertRaises(sqlite3.OperationalError):
            self.runner.resume()
        self.assertFalse(self.path.exists())
        self.path.touch()
        with self.assertRaises(ActivationError):
            self.runner.resume()
        self.assertEqual(self.path.stat().st_size, 0)
        with self.assertRaises(FileExistsError):
            self.runner.start(TEXT)
        self.path.unlink()
        result = self.runner.start(TEXT)
        with self.assertRaises(FileExistsError):
            self.runner.start(TEXT)
        self.assertEqual(self.runner.resume(), result)
        self.counts(1, 1)

    def test_storage_families_and_aliases(self):
        for base in (self.owner.store._path, self.owner.receiver.path):
            for suffix in ('', '-journal', '-wal', '-shm'):
                with self.assertRaises(ActivationError):
                    CheckpointRecovery(self.owner, Path(str(base) + suffix))
        sidecar = Path(str(self.path) + '-wal')
        sidecar.touch()
        with self.assertRaises(FileExistsError):
            self.runner.start(TEXT)
        sidecar.unlink()
        try:
            os.link(self.owner.receiver.path, sidecar)
        except OSError as exc:
            self.skipTest('Hard links unavailable: ' + str(exc))
        with self.assertRaises(ActivationError):
            self.runner.resume()
        sidecar.unlink()
        os.link(self.owner.store._path, self.path)
        with self.assertRaises(ActivationError):
            self.runner.start(TEXT)
        self.counts(0, 0)


if __name__ == '__main__':
    unittest.main()

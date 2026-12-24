"""Synthetic fixtures only. Exercise the installed CFA and optional SDK APIs."""

import asyncio
import hashlib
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
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

if any(find_spec(n) is None for n in ('langchain_core', 'langgraph', 'pydantic')):
    raise unittest.SkipTest('Optional SDK dependencies absent')
if find_spec('langgraph.prebuilt') is None:
    raise unittest.SkipTest('Optional LangGraph prebuilt absent')

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from pydantic import ValidationError

from cfa_atomic_dispatch import SyntheticDispatch
from cfa_langchain_tool import AdvisoryFacts
from policy_activation import ActivationError, PolicyStore, make_head
from policy_snapshot import PolicySnapshot, evaluate_advisory
from runtime_governance import RuntimeState

ROOT = Path(__file__).resolve().parents[1]
KEY = b'synthetic-test-key-only-' * 2
TEXT = 'Synthetic draft 01'
ARGS = {'text': TEXT}
NAME = 'synthetic_draft_append'
EVIDENCE = hashlib.sha256(b'synthetic evidence').hexdigest()


def store(path):
    return PolicyStore(path, namespace='synthetic', key=KEY)


def candidate(snapshot, prior=None):
    return make_head(namespace='synthetic', key=KEY, snapshot=snapshot,
                     epoch=1 if prior is None else prior.epoch + 1,
                     previous_digest='0' * 64 if prior is None else prior.digest,
                     previous_revision=None if prior is None else prior.revision)


def scope(path, expiry):
    snapshot = PolicySnapshot([path.parent / 'initial.json'])
    return SyntheticDispatch(store(path), snapshot, candidate(snapshot).pin,
                             'grant-01', 'synthetic-owner', EVIDENCE,
                             AdvisoryFacts(True, True, True, 'NORMAL'), TEXT, expiry)


def call(identifier, **changes):
    return dict(type='tool_call', name=NAME, id=identifier, args=ARGS | changes)


def graph(owner):
    node = owner.node()
    if not isinstance(node, ToolNode):
        raise TypeError('Expected native ToolNode')
    builder = StateGraph(MessagesState)
    builder.add_node('tools', node)
    builder.add_edge(START, 'tools')
    builder.add_edge('tools', END)
    return builder.compile()


def crash(path, expiry, phase):
    owner = scope(path, expiry)
    original = PolicyStore._connection

    @contextmanager
    def interrupted(self, *, write):
        try:
            with original(self, write=write) as db:
                yield db
                if write:
                    row = db.execute('SELECT state,draft,receipt FROM draft_permit').fetchone()
                    if not db.in_transaction or row[:2] != ('consumed', TEXT) or not row[2]:
                        raise AssertionError('Incomplete precommit state')
                    if phase == 'before':
                        os._exit(73)
                    if phase == 'rollback':
                        raise RuntimeError('Force rollback')
        except RuntimeError:
            if phase == 'rollback':
                os._exit(75)
            raise
        if write and phase == 'after':
            os._exit(74)

    with patch.object(PolicyStore, '_connection', interrupted):
        owner.tool().invoke(ARGS)
    raise AssertionError('Crash point missed')


class DispatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'policy.sqlite'
        self.expiry = int(time.time()) + 3600
        snapshot = self.pack('initial', ['TRANSACTION'])
        self.head = candidate(snapshot)
        self.owner = scope(self.path, self.expiry)
        self.owner.store.create(snapshot=snapshot, head=self.head)
        self.owner.provision()

    def pack(self, name, allowed):
        rule = dict(id=name, level='HARD', applies_in_states=['READ_ONLY'],
                    allowed_next_states=allowed, intent_classes=['DATA_ACCESS'],
                    violation_type='SYNTHETIC', required_action='REVIEW',
                    human_review_required=True, required_fields=[])
        path = self.path.parent / (name + '.json')
        path.write_text(json.dumps(dict(pack=name, version=1, rules=[rule])),
                        encoding='utf-8')
        return PolicySnapshot([path])

    def fresh(self):
        return scope(self.path, self.expiry)

    def rows(self, count):
        with store(self.path)._connection(write=False) as db:
            self.assertEqual(db.execute('SELECT draft FROM synthetic_draft').fetchall(),
                             [(TEXT,)] * count)
            self.assertEqual(db.execute('SELECT count(*) FROM draft_receipt').fetchone(),
                             (count,))
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))

    def rotate(self, snapshot):
        head = candidate(snapshot, self.head)
        store(self.path).activate(snapshot=snapshot, head=head, prior=self.head.pin)
        return replace(self.owner, snapshot=snapshot, pin=head.pin)

    def evaluate(self, owner):
        return evaluate_advisory(snapshot=owner.snapshot,
            expected_revision=owner.pin.revision, current_state=RuntimeState.READ_ONLY,
            requested_next_state=RuntimeState.TRANSACTION, intent_class='DATA_ACCESS',
            tool_name=NAME, context={}, **asdict(owner.facts))

    def test_actual_evaluator_contract_and_owner_approval(self):
        result = self.evaluate(self.owner)
        self.assertEqual(result.revision, self.head.revision)
        self.assertEqual(result.decision.status, 'ALLOW')
        self.assertIs(result.decision.current_state, RuntimeState.READ_ONLY)
        self.assertIs(result.decision.next_state, RuntimeState.TRANSACTION)
        unapproved = replace(self.owner, facts=replace(self.owner.facts,
                                                       approval_token_present=False))
        # DATA_ACCESS does not trigger FIN-001. The pilot must enforce approval itself.
        self.assertEqual(self.evaluate(unapproved).decision.status, 'ALLOW')
        with self.assertRaisesRegex(ActivationError, 'approval'):
            unapproved.issue()
        unidentified = replace(self.owner, facts=replace(self.owner.facts,
                                                        actor_identity_ok=False))
        result = self.evaluate(unidentified)
        self.assertEqual(result.decision.status, 'DENY')
        self.assertIs(result.decision.next_state, RuntimeState.HUMAN_REVIEW)
        with self.assertRaises(ActivationError):
            unidentified.issue()
        self.assertEqual(self.owner.status(), {'state': 'missing'})
        self.rows(0)

    def test_real_pack_denial(self):
        denied = self.rotate(self.pack('deny', ['READ_ONLY']))
        result = self.evaluate(denied)
        self.assertEqual(result.revision, denied.pin.revision)
        self.assertEqual(result.decision.status, 'DENY')
        self.assertIs(result.decision.next_state, RuntimeState.HUMAN_REVIEW)
        with self.assertRaisesRegex(ActivationError, 'Advisory'):
            denied.issue()
        with self.assertRaises(ActivationError):
            denied.tool().invoke(ARGS)
        self.rows(0)

    def test_recheck_even_on_replay_and_malformed_decisions(self):
        self.owner.issue()
        good = self.evaluate(self.owner)
        bad = [replace(good, revision='f' * 64)]
        for change in (dict(status='DENY'), dict(status='ALLOW_WITH_JUSTIFICATION'),
                       dict(current_state=RuntimeState.TRANSACTION),
                       dict(next_state=RuntimeState.READ_ONLY), dict(next_state='TRANSACTION'),
                       dict(human_review_required=0), dict(violated_policies=[object()]),
                       dict(correction_requirement=object())):
            bad.append(replace(good, decision=replace(good.decision, **change)))
        for count in (0, 1):
            for result in bad:
                with self.subTest(result=result, count=count), patch(
                        'cfa_atomic_dispatch.evaluate_advisory', return_value=result):
                    with self.assertRaises(ActivationError):
                        self.owner.tool().invoke(ARGS)
            self.rows(count)
            if not count:
                self.owner.tool().invoke(ARGS)

    def test_native_parallel_calls_and_async_graph(self):
        self.owner.issue()
        tool = self.owner.tool()
        self.assertIsInstance(tool, StructuredTool)
        for model in (tool.get_input_schema(), tool.tool_call_schema):
            schema = model.model_json_schema()
            self.assertEqual(set(schema['properties']), {'text'})
            self.assertEqual(schema['required'], ['text'])
            self.assertIs(schema['additionalProperties'], False)
        app = graph(self.owner)
        message = AIMessage(content='', tool_calls=[call('one'), call('two')])
        result = app.invoke({'messages': [message]}, config={'max_concurrency': 2})
        replies = result['messages'][1:]
        self.assertEqual([m.tool_call_id for m in replies], ['one', 'two'])
        self.assertTrue(all(isinstance(m, ToolMessage) and m.status == 'success'
                            for m in replies))
        receipt = json.loads(replies[0].content)
        self.assertEqual(json.loads(replies[1].content), receipt)
        self.assertIs(receipt['authorized'], False)
        self.assertEqual(receipt['next_state'], 'TRANSACTION')
        self.assertEqual(receipt['grant_id'], self.owner.grant_id)
        self.assertEqual(self.fresh().tool().invoke(ARGS), receipt)
        self.assertEqual(asyncio.run(tool.ainvoke(ARGS)), receipt)
        result = asyncio.run(app.ainvoke({'messages': [AIMessage(
            content='', tool_calls=[call('three')])]}))
        reply = result['messages'][-1]
        self.assertEqual(reply.tool_call_id, 'three')
        self.assertEqual(json.loads(reply.content), receipt)
        self.assertEqual(self.owner.status()['receipt'], receipt)
        self.rows(1)

    def test_batch_correlation_rejects_before_first_effect(self):
        self.owner.issue()
        app = graph(self.owner)
        for calls in ([call('same'), call('same')], [call('ok'), call('bad', grant_id='x')],
                      [call('ok'), call('bad') | {'name': 'unregistered'}]):
            message = AIMessage(content='', tool_calls=calls)
            with self.assertRaises(ValueError):
                app.invoke({'messages': [message]})
            self.rows(0)
        with self.assertRaises(ValueError):
            self.owner.node()._parse_input([call('one') | {'extra': True}])
        self.rows(0)

    def test_strict_public_entry_points(self):
        class Derived(str):
            pass

        self.owner.issue()
        tool = self.owner.tool()
        invalid = [None, TEXT, [], {}, {'text': Derived(TEXT)}, {Derived('text'): TEXT},
                   call('a') | {'extra': 1}, call('a') | {'name': 'other'},
                   call('a') | {'id': ''}, call('a') | {'args': []},
                   call('a') | {'type': 'fake'}, call('a', grant_id='grant-01')]
        invalid += [{'text': value} for value in (1, True, b'a', None, '', ' ',
                                                 'a\n', 'a\x00', 'é', 'x' * 257)]
        invalid += [ARGS | {key: True} for key in ('grant_id', 'principal', 'pin',
            'facts', 'evidence_digest', 'callbacks', 'config', 'store', 'unknown',
            'approval_token_present', 'context', 'expires', 'now', 'authority',
            'current_state', 'requested_next_state', 'tool_call_id', 'authorized')]
        with patch.object(StructuredTool, 'invoke') as invoke:
            for value in invalid:
                with self.subTest(value=repr(value)), self.assertRaises(ValidationError):
                    tool.invoke(value)
            invoke.assert_not_called()
        bad = ARGS | {'grant_id': 'other'}
        for method in ('run', 'ainvoke', 'arun'):
            with patch.object(StructuredTool, method) as base:
                with self.assertRaises(ValidationError):
                    result = getattr(tool, method)(bad)
                    if method.startswith('a'):
                        asyncio.run(result)
                base.assert_not_called()
        with self.assertRaises(ValueError):
            tool.run(ARGS, tool_call_id='')
        self.rows(0)

    def test_missing_and_exact_owner_binding(self):
        with self.assertRaises(ActivationError):
            self.owner.tool().invoke(ARGS)
        self.assertEqual(self.owner.status(), {'state': 'missing'})
        self.owner.issue()
        for changes in (dict(grant_id='other'), dict(principal='other'),
                        dict(evidence_digest='f' * 64), dict(expires=self.expiry + 1),
                        dict(text=TEXT + ' '),
                        dict(facts=replace(self.owner.facts, approval_token_present=False)),
                        dict(facts=replace(self.owner.facts, solvency_ok=False)),
                        dict(snapshot=self.pack('other', ['TRANSACTION'])),
                        dict(pin=replace(self.head.pin, head_digest='f' * 64))):
            with self.subTest(changes=changes), self.assertRaises(ActivationError):
                other = replace(self.owner, **changes)
                other.tool().invoke({'text': other.text})
        with self.assertRaises(ActivationError):
            self.owner.tool().invoke({'text': TEXT + ' '})
        with self.assertRaises(ActivationError):
            replace(self.owner, principal='other').status()
        with self.assertRaises(ActivationError):
            replace(self.owner, expires=self.expiry + 1).revoke()
        for expiry in (True, 0, -1, 1.5, 1 << 63):
            with self.assertRaises(ValueError):
                replace(self.owner, expires=expiry)
        self.assertEqual(self.owner.status()['state'], 'ready')
        self.rows(0)

    def test_independent_digest_reconstruction(self):
        self.owner.issue()
        receipt = self.owner.tool().invoke(ARGS)
        expected = dict(version=2, grant_id='grant-01', principal='synthetic-owner',
            evidence_digest=EVIDENCE, facts=asdict(self.owner.facts),
            pin=asdict(self.head.pin), expires=self.expiry,
            effect=dict(action=NAME, target='local.synthetic_draft', text=TEXT),
            policy=dict(current_state='READ_ONLY', requested_next_state='TRANSACTION',
                        intent_class='DATA_ACCESS', tool_name=NAME, context={},
                        require_synthetic_approval=True))
        encoded = json.dumps(expected, sort_keys=True, separators=(',', ':')).encode('ascii')
        self.assertEqual(receipt['digest'], hashlib.sha256(
            b'CFA-local-synthetic-draft-v2\x00' + encoded).hexdigest())
        with store(self.path)._connection(write=False) as db:
            self.assertEqual(db.execute('SELECT binding,digest FROM draft_permit').fetchone(),
                             (encoded.decode('ascii'), receipt['digest']))

    def test_expiry_latches_across_clock_rewind(self):
        self.owner.issue()
        with patch('cfa_atomic_dispatch.time.time_ns', return_value=self.expiry * 10**9):
            with self.assertRaisesRegex(ActivationError, 'Expired'):
                self.owner.tool().invoke(ARGS)
        self.assertEqual(self.fresh().status()['state'], 'expired')
        with self.assertRaises(ActivationError):
            self.fresh().tool().invoke(ARGS)
        with self.assertRaises(sqlite3.IntegrityError):
            replace(self.owner, expires=self.expiry + 100).issue()
        self.rows(0)

    def test_terminal_states_and_replace_cannot_revive(self):
        self.owner.issue()
        self.owner.revoke()
        with self.assertRaises(ActivationError):
            self.owner.tool().invoke(ARGS)
        with self.assertRaises(sqlite3.IntegrityError):
            self.owner.issue()
        for sql in ("UPDATE draft_permit SET state='ready'", 'DELETE FROM draft_permit',
                    "UPDATE draft_permit SET expires=expires+1",
                    "INSERT OR REPLACE INTO draft_permit SELECT grant_id,binding,digest,expires,'ready',NULL,NULL FROM draft_permit"):
            with self.assertRaises(sqlite3.IntegrityError):
                with store(self.path)._connection(write=True) as db:
                    db.execute(sql)
        self.assertEqual(self.owner.status()['state'], 'revoked')
        self.rows(0)

    def test_consumed_immutable_and_no_reissue(self):
        self.owner.issue()
        receipt = self.owner.tool().invoke(ARGS)
        for sql in ("UPDATE draft_permit SET draft='other'",
                    "UPDATE draft_permit SET receipt='{}'",
                    "UPDATE draft_permit SET state='ready',draft=NULL,receipt=NULL"):
            with self.assertRaises(sqlite3.IntegrityError):
                with store(self.path)._connection(write=True) as db:
                    db.execute(sql)
        with self.assertRaises(sqlite3.IntegrityError):
            self.owner.issue()
        with self.assertRaises(ActivationError):
            self.owner.revoke()
        self.assertEqual(self.fresh().status()['receipt'], receipt)
        self.rows(1)

    def test_corrupt_receipt_fails_closed_on_status_and_replay(self):
        self.owner.issue()
        self.owner.tool().invoke(ARGS)
        with store(self.path)._connection(write=True) as db:
            db.execute('DROP TRIGGER draft_transition')
            db.execute("UPDATE draft_permit SET receipt='{}'")
        with self.assertRaises(ActivationError):
            self.owner.status()
        with self.assertRaises(ActivationError):
            self.owner.tool().invoke(ARGS)
        self.rows(1)

    def test_rotation_first_same_revision_and_no_rebinding(self):
        self.owner.issue()
        old = self.owner.tool()
        current = self.rotate(self.owner.snapshot)
        for attempted in (old, current.tool()):
            with self.assertRaises(ActivationError):
                attempted.invoke(ARGS)
        self.assertTrue(self.owner.status()['stale'])
        with self.assertRaises(sqlite3.IntegrityError):
            current.issue()
        self.owner.revoke()
        self.assertEqual(self.owner.status()['state'], 'revoked')
        self.rows(0)

    def test_dispatch_holds_writer_until_activation_or_revoke_can_run(self):
        self.owner.issue()
        entered = threading.Event()
        release = threading.Event()
        started = threading.Event()
        snapshot = self.pack('rotated', [])

        def paused(**kwargs):
            result = evaluate_advisory(**kwargs)
            entered.set()
            if not release.wait(10):
                raise AssertionError('Timed out waiting for activation attempt')
            return result

        def activate():
            started.set()
            return self.rotate(snapshot)

        with patch('cfa_atomic_dispatch.evaluate_advisory', side_effect=paused):
            with ThreadPoolExecutor(max_workers=2) as pool:
                dispatch = pool.submit(self.owner.tool().invoke, ARGS)
                try:
                    self.assertTrue(entered.wait(10))
                    activation = pool.submit(activate)
                    self.assertTrue(started.wait(10))
                    with closing(sqlite3.connect(self.path, timeout=0, isolation_level=None)) as probe:
                        with self.assertRaises(sqlite3.OperationalError):
                            probe.execute('BEGIN IMMEDIATE')
                    self.assertFalse(activation.done())
                finally:
                    release.set()
                receipt = dispatch.result(timeout=10)
                activation.result(timeout=10)
        status = self.owner.status()
        self.assertTrue(status['stale'])
        self.assertEqual(status['receipt'], receipt)
        with self.assertRaises(ActivationError):
            self.owner.tool().invoke(ARGS)
        self.rows(1)

    def test_competing_text_and_independent_connections(self):
        self.owner.issue()
        barrier = threading.Barrier(3)

        def attempt(text):
            tool = self.fresh().tool()
            barrier.wait(timeout=10)
            try:
                return tool.invoke({'text': text})
            except ActivationError:
                return None

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(attempt, [TEXT, 'Other draft', TEXT], timeout=20))
        self.assertIsNotNone(results[0])
        self.assertIsNone(results[1])
        self.assertEqual(results[0], results[2])
        self.rows(1)

    def test_revocation_race(self):
        self.owner.issue()
        barrier = threading.Barrier(2)

        def attempt(revoke):
            owner = self.fresh()
            barrier.wait(timeout=10)
            try:
                if revoke:
                    owner.revoke()
                else:
                    owner.tool().invoke(ARGS)
                return True
            except ActivationError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            revoked, consumed = pool.map(attempt, [True, False], timeout=20)
        self.assertNotEqual(revoked, consumed)
        self.assertEqual(self.owner.status()['state'], 'revoked' if revoked else 'consumed')
        self.rows(int(consumed))

    def test_missing_schema_or_database_never_recreated(self):
        with self.assertRaises(sqlite3.OperationalError):
            self.owner.provision()
        self.owner.issue()
        with store(self.path)._connection(write=True) as db:
            db.execute('DROP TABLE draft_permit')
        with self.assertRaises(sqlite3.OperationalError):
            self.owner.tool().invoke(ARGS)
        with self.assertRaises(sqlite3.OperationalError):
            self.owner.status()
        self.path.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            self.owner.tool().invoke(ARGS)
        self.assertFalse(self.path.exists())

    def test_abort_and_silently_ignored_update(self):
        self.owner.issue()
        for action, error in (("ABORT,'synthetic failure'", sqlite3.IntegrityError),
                              ('IGNORE', ActivationError)):
            with store(self.path)._connection(write=True) as db:
                db.execute('CREATE TRIGGER fail BEFORE UPDATE ON draft_permit '
                           'BEGIN SELECT RAISE(' + action + '); END')
            with self.assertRaises(error):
                self.owner.tool().invoke(ARGS)
            self.rows(0)
            self.assertEqual(self.owner.status()['state'], 'ready')
            with store(self.path)._connection(write=True) as db:
                db.execute('DROP TRIGGER fail')

    def child(self, phase, code):
        script = ('import runpy,sys; from pathlib import Path; '
                  'runpy.run_path(sys.argv[1])["crash"](Path(sys.argv[2]),'
                  'int(sys.argv[3]),sys.argv[4])')
        result = subprocess.run([sys.executable, '-c', script, str(Path(__file__).resolve()),
                                 str(self.path), str(self.expiry), phase], cwd=ROOT,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, code, result.stderr)

    def test_exit_before_commit_and_after_rollback(self):
        self.owner.issue()
        for phase, code in (('before', 73), ('rollback', 75)):
            self.child(phase, code)
            self.assertEqual(self.fresh().status()['state'], 'ready')
            self.rows(0)
        receipt = self.fresh().tool().invoke(ARGS)
        self.assertEqual(self.fresh().status()['receipt'], receipt)
        self.rows(1)

    def test_exit_after_commit_and_historical_recovery(self):
        self.owner.issue()
        self.child('after', 74)
        fresh = self.fresh()
        status = fresh.status()
        self.assertEqual(status['state'], 'consumed')
        self.assertEqual(fresh.tool().invoke(ARGS), status['receipt'])
        with patch('cfa_atomic_dispatch.time.time_ns', return_value=self.expiry * 10**9):
            with self.assertRaises(ActivationError):
                fresh.tool().invoke(ARGS)
            self.assertEqual(fresh.status()['receipt'], status['receipt'])
            self.assertTrue(fresh.status()['expired'])
        current = self.rotate(self.pack('changed', []))
        for owner in (fresh, current):
            with self.assertRaises(ActivationError):
                owner.tool().invoke(ARGS)
        historical = fresh.status()
        self.assertTrue(historical['stale'])
        self.assertEqual(historical['receipt'], status['receipt'])
        self.rows(1)


if __name__ == '__main__':
    unittest.main()

"""Exercise the optional SDK against real local SQLite policy heads."""

import asyncio
import hashlib
import json
import secrets
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, asdict, replace
from importlib.util import find_spec
from pathlib import Path
from typing import get_args
from unittest.mock import patch

if find_spec('langchain_core') is None or find_spec('pydantic') is None:
    raise unittest.SkipTest('Optional LangChain dependencies are absent')

from langchain_core.tools import StructuredTool
from pydantic import ValidationError

from cfa_langchain_tool import AdvisoryFacts, AdvisoryProposal, build_advisory_tool
from intent_classification import IntentClass
from policy_activation import ActivationError, PolicyStore, make_head
from policy_snapshot import PolicySnapshot
from runtime_governance import RuntimeState


class AdvisoryFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'policy.sqlite'
        self.key = secrets.token_bytes(32)
        self.store = self.reopen()
        self.snapshot = self.pack('initial', ['READ_ONLY'])
        self.head = self.candidate(self.snapshot)
        self.store.create(snapshot=self.snapshot, head=self.head)
        self.facts = AdvisoryFacts(True, False, True, 'NORMAL')
        self.request = dict(current_state='TRANSACTION',
                            requested_next_state='READ_ONLY',
                            intent_class='DATA_ACCESS', tool_name='synthetic.read')
        self.tool = self.bind()

    def reopen(self):
        return PolicyStore(self.path, namespace='synthetic', key=self.key)

    def pack(self, name, allowed):
        rule = dict(id=name, level='HARD', applies_in_states=[],
                    allowed_next_states=allowed, intent_classes=[],
                    violation_type='SYNTHETIC', required_action='REVIEW',
                    human_review_required=True, required_fields=[])
        path = self.root / (name + '.json')
        path.write_text(json.dumps(dict(pack=name, version=1, rules=[rule])),
                        encoding='utf-8')
        return PolicySnapshot([path])

    def candidate(self, snapshot, prior=None):
        return make_head(namespace='synthetic', key=self.key, snapshot=snapshot,
                         epoch=1 if prior is None else prior.epoch + 1,
                         previous_digest='0' * 64 if prior is None else prior.digest,
                         previous_revision=None if prior is None else prior.revision)

    def bind(self, **changes):
        config = dict(store=self.store, snapshot=self.snapshot, pin=self.head.pin,
                      principal='synthetic-owner', facts=self.facts)
        return build_advisory_tool(**(config | changes))


class AdvisoryToolTests(AdvisoryFixture):
    def test_real_schema_and_invoke(self):
        self.assertIsInstance(self.tool, StructuredTool)
        self.assertIs(self.tool.args_schema, AdvisoryProposal)
        self.assertEqual(self.tool.name, 'cfa_advisory_preflight')
        for model in (self.tool.get_input_schema(), self.tool.tool_call_schema):
            schema = model.model_json_schema()
            self.assertEqual(set(schema['properties']), set(self.request))
            self.assertEqual(set(schema['required']), set(self.request))
            self.assertIs(schema['additionalProperties'], False)
            for field in ('current_state', 'requested_next_state'):
                self.assertEqual(set(schema['properties'][field]['enum']),
                                 {state.value for state in RuntimeState})
            self.assertEqual(set(schema['properties']['intent_class']['enum']),
                             set(get_args(IntentClass)))
            name = schema['properties']['tool_name']
            self.assertEqual((name['minLength'], name['maxLength']), (1, 128))
            self.assertIn('pattern', name)
        result = self.tool.invoke(self.request)
        self.assertIs(type(result), dict)
        self.assertEqual(result['status'], 'ALLOW')
        self.assertEqual(result['next_state'], 'READ_ONLY')
        self.assertIs(result['authorized'], False)
        self.assertEqual(result['pin'], asdict(self.head.pin))
        self.assertEqual(set(result), {'status', 'next_state', 'authorized',
                                       'human_review_required', 'pin', 'digest'})
        self.assertNotIn('synthetic-owner', json.dumps(result))
        self.assertEqual(asyncio.run(self.tool.ainvoke(self.request)), result)
        self.assertEqual(self.tool.invoke(dict(reversed(list(self.request.items())))),
                         result)

    def test_strict_invocation(self):
        class Text(str):
            pass

        class Mapping(dict):
            pass

        # Canonical envelopes now have positive coverage in the runtime suite.
        # Keep malformed routing and all original invalid proposal cases here.
        malformed = {'type': 'tool_call', 'name': 'wrong_tool',
                     'id': 'synthetic', 'args': self.request}
        invalid = ['raw', None, [], malformed, Mapping(self.request),
                   {Text(k): v for k, v in self.request.items()},
                   AdvisoryProposal.model_validate(self.request)]
        for field in self.request:
            invalid.append({k: v for k, v in self.request.items() if k != field})
            for value in (None, True, 1, 1.0, [], {}, b'READ_ONLY', '', ' ',
                          'x' * 129, Text(self.request[field])):
                invalid.append(self.request | {field: value})
        for field in ('principal', 'store', 'snapshot', 'pin', 'facts', 'context',
                      'policy_pack_paths', 'soft_override_justification', 'unknown',
                      'authorized', 'tool_call_id', 'callbacks', 'config',
                      *asdict(self.facts)):
            invalid.append(self.request | {field: True})
        for field, value in [('current_state', RuntimeState.TRANSACTION),
                             ('current_state', 'transaction'),
                             ('requested_next_state', 'UNKNOWN'),
                             ('intent_class', 'INVALID'), ('intent_class', 'PAYMENT '),
                             ('tool_name', 'read\n'), ('tool_name', 'a\x00b'),
                             ('tool_name', '../read'), ('tool_name', '\ud800'),
                             ('tool_name', 'a b')]:
            invalid.append(self.request | {field: value})
        with patch.object(PolicyStore, 'evaluate') as evaluate:
            for value in invalid:
                with self.subTest(value=repr(value)), self.assertRaises(ValidationError):
                    self.tool.invoke(value)
            with self.assertRaises(ValidationError):
                asyncio.run(self.tool.ainvoke(malformed))
            evaluate.assert_not_called()
        self.assertEqual(self.tool.invoke(self.request | {'tool_name': 'x' * 128})
                         ['status'], 'ALLOW')

    def test_owner_types_and_immutable_facts(self):
        for field in ('actor_identity_ok', 'approval_token_present', 'solvency_ok'):
            for bad in (1, 'true', None):
                with self.assertRaises(TypeError):
                    replace(self.facts, **{field: bad})
        for bad in ('', ' ', 'x' * 129, 'A\x00B', True):
            with self.assertRaises(ValueError):
                replace(self.facts, reputation_tier=bad)
            with self.assertRaises(ValueError):
                self.bind(principal=bad)
        for field in ('store', 'snapshot', 'pin', 'facts'):
            with self.assertRaises(TypeError):
                self.bind(**{field: None})
        with self.assertRaises(FrozenInstanceError):
            self.facts.approval_token_present = True
        original = asdict(self.facts)
        payment = self.request | {'intent_class': 'PAYMENT'}
        self.assertEqual(self.tool.invoke(payment)['status'], 'DENY')
        approved = self.bind(facts=replace(self.facts, approval_token_present=True))
        self.assertEqual(approved.invoke(payment)['status'], 'ALLOW')
        self.assertEqual(self.tool.invoke(payment)['status'], 'DENY')
        self.assertEqual(asdict(self.facts), original)

    def test_canonical_digest_and_independent_bindings(self):
        result = self.tool.invoke(self.request)
        receipt = {k: v for k, v in result.items() if k != 'digest'}
        payload = dict(request=self.request, principal='synthetic-owner',
                       facts=asdict(self.facts), receipt=receipt)
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True,
                             separators=(',', ':'), allow_nan=False).encode('ascii')
        self.assertEqual(result['digest'], hashlib.sha256(
            b'CFA-langchain-advisory-v1\x00' + encoded).hexdigest())
        variants = [self.bind(principal='other').invoke(self.request)]
        for field, value in dict(actor_identity_ok=False, approval_token_present=True,
                                 solvency_ok=False, reputation_tier='HIGH_RISK').items():
            variants.append(self.bind(facts=replace(self.facts, **{field: value}))
                            .invoke(self.request))
        for field, value in dict(current_state='DRAFTING',
                                 requested_next_state='HUMAN_REVIEW',
                                 intent_class='DATA_EXPORT', tool_name='other').items():
            variants.append(self.tool.invoke(self.request | {field: value}))
        self.assertEqual(len({r['digest'] for r in [result, *variants]}),
                         len(variants) + 1)
        self.assertTrue(all(r['authorized'] is False for r in variants))

    def test_change_restart_and_no_fallback(self):
        first = self.tool.invoke(self.request)
        fresh = PolicySnapshot([self.root / 'initial.json'])
        self.assertEqual(self.bind(store=self.reopen(), snapshot=fresh)
                         .invoke(self.request), first)
        changed = self.pack('changed', [])
        second = self.candidate(changed, self.head)
        self.store.activate(snapshot=changed, head=second, prior=self.head.pin)
        with patch('policy_activation.evaluate_advisory') as evaluate:
            with self.assertRaises(ActivationError):
                self.tool.invoke(self.request)
            with self.assertRaises(ActivationError):
                self.bind(store=self.reopen())
            with self.assertRaises(ActivationError):
                self.bind(snapshot=changed, pin=replace(second.pin, head_digest='f' * 64))
            evaluate.assert_not_called()
        current = self.bind(store=self.reopen(), snapshot=changed, pin=second.pin)
        result = current.invoke(self.request)
        self.assertEqual(result['status'], 'DENY')
        self.assertTrue(result['human_review_required'])
        self.assertEqual(result['pin'], asdict(second.pin))
        self.assertNotEqual(first['digest'], result['digest'])
        self.path.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            current.invoke(self.request)
        self.assertFalse(self.path.exists())

    def test_reactivation_changes_digest_without_changing_outcome(self):
        before = self.tool.invoke(self.request)
        repeated = self.candidate(self.snapshot, self.head)
        self.store.activate(snapshot=self.snapshot, head=repeated, prior=self.head.pin)
        after = self.bind(pin=repeated.pin).invoke(self.request)
        self.assertEqual(before['status'], after['status'])
        self.assertEqual(before['pin']['revision'], after['pin']['revision'])
        self.assertNotEqual(before['digest'], after['digest'])
        with self.assertRaises(ActivationError):
            self.tool.invoke(self.request)

    def test_shared_tool_concurrent_sqlite_reads(self):
        barrier = threading.Barrier(4)
        original = self.request.copy()
        expected = self.tool.invoke(self.request)

        def run(_):
            barrier.wait(timeout=10)
            return self.tool.invoke(self.request)

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(run, range(4), timeout=20)), [expected] * 4)
        self.assertEqual(self.request, original)
        self.assertEqual(self.facts, AdvisoryFacts(True, False, True, 'NORMAL'))
        self.assertEqual(self.reopen().read(snapshot=self.snapshot, pin=self.head.pin),
                         self.head)


if __name__ == '__main__':
    unittest.main()

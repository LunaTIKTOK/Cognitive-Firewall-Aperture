"""Regression tests for native LangChain ingress and selected-head semantics."""

import asyncio
import json
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict
from importlib.util import find_spec
from unittest.mock import patch

if find_spec('langchain_core') is None or find_spec('pydantic') is None:
    raise unittest.SkipTest('Optional LangChain dependencies are absent')

from langchain_core.messages.tool import ToolCall, ToolMessage
from pydantic import ValidationError

import policy_activation
from policy_activation import ActivationError, PolicyStore

if __package__:
    from . import test_cfa_langchain_tool as fixtures
else:
    import test_cfa_langchain_tool as fixtures


class AdvisoryRuntimeTests(fixtures.AdvisoryFixture):
    def call(self, call_id='synthetic', **changes):
        return ToolCall(name=self.tool.name, type='tool_call', id=call_id,
                        args=self.request.copy()) | changes

    def assert_message(self, message, call_id, expected):
        self.assertIsInstance(message, ToolMessage)
        self.assertEqual(message.tool_call_id, call_id)
        self.assertEqual(message.name, self.tool.name)
        self.assertEqual(message.status, 'success')
        self.assertIsNone(message.artifact)
        self.assertIs(type(message.content), str)
        receipt = json.loads(message.content)
        self.assertEqual(receipt, expected)
        self.assertIs(receipt['authorized'], False)
        self.assertNotIn('synthetic-owner', message.content)
        self.assertNotIn('approval_token_present', message.content)

    def test_native_call_sync_and_async(self):
        # The original invoke/ainvoke reject this exact valid envelope.
        expected = self.tool.invoke(self.request)
        self.assertIs(type(expected), dict)
        for call_id in ('synthetic', 'call_A-1.2:3', 'x' * 128):
            call = self.call(call_id)
            original = deepcopy(call)
            with self.subTest(call_id=call_id, method='invoke'):
                self.assert_message(self.tool.invoke(call), call_id, expected)
            with self.subTest(call_id=call_id, method='ainvoke'):
                self.assert_message(asyncio.run(self.tool.ainvoke(call)),
                                    call_id, expected)
            self.assertEqual(call, original)
        self.assertEqual(asyncio.run(self.tool.ainvoke(self.request)), expected)

    def test_run_and_arun_validate_before_sdk_processing(self):
        expected = self.tool.invoke(self.request)
        self.assertEqual(self.tool.run(self.request), expected)
        self.assertEqual(asyncio.run(self.tool.arun(self.request)), expected)
        self.assert_message(self.tool.run(self.request, tool_call_id='run_1'),
                            'run_1', expected)
        self.assert_message(asyncio.run(self.tool.arun(
            self.request, tool_call_id='run_2')), 'run_2', expected)

        class BadDict(dict):
            def items(self):
                raise AssertionError('SDK inspected unvalidated input')

        class Text(str):
            pass

        with patch.object(PolicyStore, 'evaluate') as evaluate:
            for value in (BadDict(self.request), self.call(), 'raw', None, [],
                          self.request | {'principal': 'other'},
                          self.request | {'tool_name': Text('read')}):
                for method in ('run', 'arun'):
                    with self.subTest(method=method, kind=type(value).__name__):
                        with self.assertRaises(ValidationError):
                            if method == 'run':
                                self.tool.run(value)
                            else:
                                asyncio.run(self.tool.arun(value))
            for bad in ('', ' ', 'x' * 129, 'a\n', True, 1, Text('valid')):
                with self.subTest(call_id=repr(bad)):
                    with self.assertRaises(ValueError):
                        self.tool.run(self.request, tool_call_id=bad)
                    with self.assertRaises(ValueError):
                        asyncio.run(self.tool.arun(self.request, tool_call_id=bad))
            evaluate.assert_not_called()

    def test_malformed_envelopes_never_evaluate(self):
        class Text(str):
            pass

        class Mapping(dict):
            pass

        call = self.call()
        invalid = [Mapping(call), self.call(args=Mapping(self.request)),
                   self.call(args=self.call()), self.call(args=None),
                   self.call(args=[]), self.call(args='{}'),
                   self.call(args=self.request | {'tool_name': Text('read')}),
                   self.call(args={Text(k): v for k, v in self.request.items()}),
                   {Text(k): v for k, v in call.items()},
                   self.call(name='other'), self.call(name=Text(self.tool.name)),
                   self.call(type='TOOL_CALL'), self.call(type=Text('tool_call')),
                   self.call(name=None), self.call(type=True),
                   self.call(args=self.request | {'current_state': 'UNKNOWN'})]
        for key in call:
            invalid.append({k: v for k, v in call.items() if k != key})
        for key in self.request:
            invalid.append(self.call(args={k: v for k, v in self.request.items()
                                           if k != key}))
        for bad in (None, True, 1, 1.5, [], {}, b'id', '', ' ', 'a b',
                    'a\n', 'a\x00b', '../id', '\ud800', 'é', 'x' * 129,
                    Text('valid')):
            invalid.append(self.call(bad))
        for field in ('principal', 'facts', 'store', 'snapshot', 'pin', 'context',
                      'config', 'callbacks', 'metadata', 'authorized', 'digest',
                      'tool_call_id', 'policy_pack_paths', 'unknown',
                      'soft_override_justification', *asdict(self.facts)):
            invalid.append(call | {field: True})
            invalid.append(self.call(args=self.request | {field: True}))
        with patch.object(PolicyStore, 'evaluate') as evaluate:
            for index, value in enumerate(invalid):
                with self.subTest(index=index, method='invoke'):
                    with self.assertRaises(ValidationError):
                        self.tool.invoke(value)
                with self.subTest(index=index, method='ainvoke'):
                    with self.assertRaises(ValidationError):
                        asyncio.run(self.tool.ainvoke(value))
            evaluate.assert_not_called()

    def test_transport_cannot_change_owner_facts_or_request(self):
        request = self.request | {'intent_class': 'PAYMENT'}
        expected = self.tool.invoke(request)
        self.assertEqual(expected['status'], 'DENY')
        config = {'metadata': {'principal': 'other', 'authorized': True},
                  'configurable': {'approval_token_present': True}}
        original = PolicyStore.evaluate
        with patch.object(PolicyStore, 'evaluate', autospec=True,
                          side_effect=original) as evaluate:
            message = self.tool.invoke(self.call(args=request), config=config)
            self.assert_message(message, 'synthetic', expected)
            evaluate.assert_called_once()
            supplied = evaluate.call_args.kwargs
            self.assertIs(supplied['snapshot'], self.snapshot)
            self.assertEqual(supplied['pin'], self.head.pin)
            self.assertEqual(supplied['current_state'].value, request['current_state'])
            self.assertEqual(supplied['requested_next_state'].value,
                             request['requested_next_state'])
            for key in ('intent_class', 'tool_name'):
                self.assertEqual(supplied[key], request[key])
            for key, value in asdict(self.facts).items():
                self.assertEqual(supplied[key], value)
            self.assertEqual(set(supplied), {'snapshot', 'pin', *request,
                                             *asdict(self.facts)})

    def test_errors_propagate_without_success_message(self):
        self.tool.invoke(self.request)
        changed = self.pack('changed', [])
        second = self.candidate(changed, self.head)
        self.store.activate(snapshot=changed, head=second, prior=self.head.pin)
        with patch('policy_activation.evaluate_advisory') as evaluate:
            with self.assertRaises(ActivationError):
                self.tool.invoke(self.call())
            with self.assertRaises(ActivationError):
                asyncio.run(self.tool.ainvoke(self.call()))
            with self.assertRaises(ActivationError):
                self.tool.run(self.request)
            with self.assertRaises(ActivationError):
                asyncio.run(self.tool.arun(self.request))
            evaluate.assert_not_called()
        self.path.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            self.tool.invoke(self.call())
        with self.assertRaises(sqlite3.OperationalError):
            asyncio.run(self.tool.ainvoke(self.call()))
        self.assertFalse(self.path.exists())

    def test_activation_after_selection_preserves_selected_receipt(self):
        expected = self.tool.invoke(self.request)
        changed = self.pack('changed', [])
        second = self.candidate(changed, self.head)
        original = policy_activation.evaluate_advisory

        def activate_after_read(**kwargs):
            self.store.activate(snapshot=changed, head=second, prior=self.head.pin)
            return original(**kwargs)

        with patch('policy_activation.evaluate_advisory',
                   side_effect=activate_after_read) as evaluate:
            message = self.tool.invoke(self.call())
            evaluate.assert_called_once()
        self.assert_message(message, 'synthetic', expected)
        self.assertEqual(self.store.read(snapshot=changed, pin=second.pin), second)
        with self.assertRaises(ActivationError):
            self.tool.invoke(self.call())
        current = self.bind(snapshot=changed, pin=second.pin)
        self.assertEqual(current.invoke(self.request)['status'], 'DENY')

    def test_bounded_mixed_calls_keep_ids_and_receipts_separate(self):
        count = 4
        barrier = threading.Barrier(count)
        requests = [self.request | {'tool_name': f'read_{i}',
                                    'intent_class': 'PAYMENT' if i % 2 else 'DATA_ACCESS'}
                    for i in range(count)]
        expected = [self.tool.invoke(request) for request in requests]
        self.assertEqual(len({r['digest'] for r in expected}), count)
        calls = [self.call(f'call_{i}', args=requests[i]) for i in range(count)]
        original = deepcopy(calls)

        def worker(i):
            barrier.wait(timeout=10)
            if i % 2:
                return asyncio.run(self.tool.ainvoke(calls[i]))
            return self.tool.invoke(calls[i])

        with ThreadPoolExecutor(max_workers=count) as pool:
            futures = [pool.submit(worker, i) for i in range(count)]
            for i, future in enumerate(futures):
                self.assert_message(future.result(timeout=20), f'call_{i}', expected[i])
        self.assertEqual(calls, original)
        self.assertEqual(self.reopen().read(snapshot=self.snapshot, pin=self.head.pin),
                         self.head)


if __name__ == '__main__':
    unittest.main()

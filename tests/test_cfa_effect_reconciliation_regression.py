"""Offline regressions for receiver storage, configuration and provisioning."""

import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

if __package__:
    from . import test_cfa_effect_reconciliation as fixture
else:
    import test_cfa_effect_reconciliation as fixture

from cfa_effect_reconciliation import SyntheticReceiver
from policy_activation import ActivationError, PolicyStore


class ReconciliationRegressionTests(unittest.TestCase):
    setUp = fixture.EffectTests.setUp
    fresh = fixture.EffectTests.fresh
    enqueue = fixture.EffectTests.enqueue
    counts = fixture.EffectTests.counts

    def test_receiver_cannot_be_sender_rollback_journal(self):
        sender = self.owner.store._path
        target = Path(str(sender) + '-journal')
        receiver = replace(self.owner.receiver, path=target)
        with self.assertRaises(ActivationError):
            receiver.provision(sender_path=sender)
        self.assertFalse(target.exists())

    def test_sender_cannot_be_receiver_rollback_journal(self):
        target = self.root / 'second.db'
        sender = Path(str(target) + '-journal')
        sender.write_bytes(b'synthetic sentinel')
        receiver = replace(self.owner.receiver, path=target)
        with self.assertRaises(ActivationError):
            receiver.provision(sender_path=sender)
        self.assertFalse(target.exists())
        self.assertEqual(sender.read_bytes(), b'synthetic sentinel')

    def test_reconstruction_rejects_journal_alias(self):
        target = Path(str(self.owner.store._path) + '-journal')
        with self.assertRaises(ActivationError):
            replace(self.owner, receiver=replace(self.owner.receiver, path=target))

    def test_wrong_transport_key_cannot_consume_ready_permit(self):
        other = replace(self.owner, receiver=replace(self.owner.receiver, key=b'x' * 32))
        with self.assertRaises(ActivationError):
            other.tool().invoke(fixture.ARGS)
        self.assertEqual(self.owner.status()['state'], 'ready')
        self.counts(0, 0)
        self.enqueue()
        self.assertEqual(self.owner.recover(resend=True)['state'], 'ACKED')
        self.counts(1, 1)

    def test_wrong_transport_key_cannot_revoke_ready_permit(self):
        other = replace(self.owner, receiver=replace(self.owner.receiver, key=b'x' * 32))
        with self.assertRaises(ActivationError):
            other.revoke()
        self.assertEqual(self.owner.status()['state'], 'ready')

    def test_incomplete_receiver_schema_rejected_before_sender_provision(self):
        receiver = self.owner.receiver
        with receiver._connection(write=True) as db:
            db.execute('DROP TABLE synthetic_effect')
            db.execute('CREATE TABLE synthetic_effect (work_id TEXT)')
        store = PolicyStore(self.root / 'second-sender.db', namespace='pilot',
                            key=fixture.POLICY_KEY)
        store.create(snapshot=self.owner.snapshot, head=self.head)
        other = replace(self.owner, store=store)
        with self.assertRaises(ActivationError):
            other.provision()
        with store._connection(write=False) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='draft_permit'").fetchone())

    def test_missing_receiver_guard_rejects_delivery(self):
        self.enqueue()
        with self.owner.receiver._connection(write=True) as db:
            db.execute('DROP TRIGGER effect_fixed')
        with self.assertRaises(ActivationError):
            self.owner.recover(resend=True)
        self.assertEqual(self.owner.delivery_status()['state'], 'UNKNOWN')
        with closing(sqlite3.connect(self.owner.receiver.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM synthetic_effect').fetchone(), (0,))

    def test_missing_sender_guard_rejects_tool_invocation(self):
        with self.owner.store._connection(write=True) as db:
            db.execute('DROP TRIGGER outbox_keep')
        with self.assertRaises(ActivationError):
            self.enqueue()
        with self.owner.store._connection(write=False) as db:
            self.assertEqual(db.execute('SELECT state FROM draft_permit').fetchone(), ('ready',))
            self.assertEqual(db.execute('SELECT count(*) FROM effect_outbox').fetchone(), (0,))


    def test_distinct_storage_tolerates_disappearing_receiver_journal(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        from cfa_effect_reconciliation import _distinct_storage

        sender = self.owner.store._path
        target = self.owner.receiver.path
        journal = Path(str(target) + '-journal')
        journal.write_bytes(b'synthetic journal')
        original_exists = Path.exists
        original_stat = Path.stat

        def disappearing_exists(path, *args, **kwargs):
            present = original_exists(path, *args, **kwargs)
            if path == journal and present:
                journal.unlink()
            return present

        with patch.object(Path, 'exists', disappearing_exists):
            _distinct_storage(sender, target)

        journal.write_bytes(b'synthetic journal')
        removed = False

        def disappearing_stat(path, *args, **kwargs):
            nonlocal removed
            if path == journal and not removed:
                journal.unlink()
                removed = True
            return original_stat(path, *args, **kwargs)

        with patch.object(Path, 'stat', disappearing_stat):
            _distinct_storage(sender, target)
        self.assertTrue(removed)
        self.assertFalse(journal.exists())

        alias = self.root / 'sender-hardlink.db'
        alias.hardlink_to(sender)
        with self.assertRaises(ActivationError):
            _distinct_storage(sender, alias)

        self.enqueue()
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(self.owner.recover, resend=True) for _ in range(8)]
            for future in futures:
                self.assertEqual(future.result(timeout=30)['state'], 'ACKED')
        self.counts(1, 1)

if __name__ == '__main__':
    unittest.main()

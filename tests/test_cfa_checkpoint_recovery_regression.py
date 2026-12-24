"""Offline regression tests for native saver setup during restore."""

from __future__ import annotations

import runpy
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

# Load the existing fixture by filename without requiring tests to be a package
# or importing its TestCase into this module's discovery namespace.
_fixture = runpy.run_path(str(Path(__file__).with_name(
    'test_cfa_checkpoint_recovery.py')))

from cfa_checkpoint_recovery import CheckpointRecovery
from cfa_effect_reconciliation import EffectDispatch, SyntheticReceiver
from policy_activation import ActivationError


class RestoreRegressionTests(unittest.TestCase):
    def setUp(self):
        case = _fixture['CheckpointTests']()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.case = case
        self.runner = case.runner
        self.path = case.path

    def legacy_database(self, thread=None, namespace=''):
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute('PRAGMA journal_mode=DELETE').fetchone(),
                             ('delete',))
            db.executescript('''
                CREATE TABLE checkpoints (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL DEFAULT '',
                    checkpoint_id TEXT NOT NULL,
                    parent_checkpoint_id TEXT,
                    type TEXT,
                    checkpoint BLOB,
                    metadata BLOB,
                    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
                );
                CREATE TABLE writes (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL DEFAULT '',
                    checkpoint_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    channel TEXT NOT NULL,
                    type TEXT,
                    value BLOB,
                    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
                );
            ''')
            if thread is not None:
                db.execute('''INSERT INTO checkpoints
                    (thread_id, checkpoint_ns, checkpoint_id, type, checkpoint, metadata)
                    VALUES (?, ?, ?, ?, ?, ?)''',
                    (thread, namespace, 'legacy-01', 'json', b'{}', b'{}'))

    def database_state(self):
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True)) as db:
            return (
                db.execute('PRAGMA journal_mode').fetchone(),
                db.execute('PRAGMA table_info(writes)').fetchall(),
                db.execute('SELECT * FROM checkpoints').fetchall(),
                db.execute('SELECT * FROM writes').fetchall(),
            )

    def rejected_without_migration(self):
        before = self.database_state()
        self.assertEqual(before[0], ('delete',))
        self.assertNotIn('task_path', [column[1] for column in before[1]])
        with patch.object(EffectDispatch, 'tool', side_effect=AssertionError('enqueue')), \
                patch.object(EffectDispatch, 'recover', side_effect=AssertionError('recover')), \
                patch.object(SyntheticReceiver, 'deliver', side_effect=AssertionError('send')):
            with self.assertRaisesRegex(ActivationError, 'Missing original checkpoint thread'):
                self.runner.resume(resend=True)
        self.assertEqual(self.case.owner.status()['state'], 'ready')
        self.case.counts(0, 0)
        self.assertEqual(self.database_state(), before)

    def test_empty_legacy_saver_is_not_migrated(self):
        self.legacy_database()
        self.rejected_without_migration()

    def test_other_thread_is_not_migrated(self):
        self.legacy_database('unrelated-synthetic-thread')
        self.rejected_without_migration()

    def test_matching_thread_in_other_namespace_is_not_migrated(self):
        thread = self.runner._config()['configurable']['thread_id']
        self.legacy_database(thread, 'synthetic-child')
        self.rejected_without_migration()

    def test_matching_native_thread_continues_and_replays(self):
        self.case.child('after-enqueue', 81)
        self.assertEqual(self.case.owner.delivery_status()['state'], 'PENDING')
        result = CheckpointRecovery(self.case.owner, self.path).resume()
        self.assertEqual(result['state'], 'ACKED')
        self.assertEqual(result['receipt'], self.case.counts(1, 1))
        with patch.object(SyntheticReceiver, 'deliver', side_effect=AssertionError('resend')):
            self.assertEqual(self.runner.resume(), result)
        self.case.counts(1, 1)

    def test_missing_file_stays_absent(self):
        with self.assertRaises(sqlite3.OperationalError):
            self.runner.resume()
        self.assertFalse(self.path.exists())
        self.case.counts(0, 0)


if __name__ == '__main__':
    unittest.main()

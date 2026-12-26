"""Owner-only recovery of an abandoned empty native LangGraph checkpoint.

Scope: trusted, isolated, offline synthetic owner using the supplied CFA modules.
The owner must independently establish the abandoned path's provenance, verify
that the old runner is quiescent, and exclude concurrent filesystem changes.
An empty file proves neither ownership nor abandonment.

Recovery preserves the original file and starts the identical EffectDispatch
binding through native CheckpointRecovery.start at a fresh sibling path.
No checkpoint contents or sidecars are copied, removed, repaired, or migrated.
No grant is issued, renewed, or replaced. Existing cryptography, durable effect
identity, reconciliation, and sender transaction authority checks remain intact.

Preflight rejects unavailable authority before starting. The native sender
transaction must recheck authority and fail closed if it changes afterward.
A failure after exclusive creation can leave another checkpoint requiring
owner inspection. There is no atomic transaction across the filesystem and
the ledgers, hostile-filesystem protection, distributed coordination, or
production guarantee.

Self-tests use isolated temporary fixtures and synthetic keys. Interruption is
an injected Python exception immediately after exclusive creation, not a
process exit or power-loss simulation. Authority tests exercise real revocation, authenticated policy rotation,
and expiry under a controlled clock. Preflight status evaluation can persist
an expiry tombstone in the sender ledger. A separate test revokes the grant
after successful preflight and before native replacement start. Injected
status responses provide additional defensive branch coverage.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
import time
import unittest
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

if any(find_spec(name) is None for name in (
        'langchain_core', 'langgraph', 'pydantic')):
    raise unittest.SkipTest('Optional SDK dependencies absent')
if (find_spec('langgraph.checkpoint.sqlite') is None
        or find_spec('langgraph.prebuilt') is None):
    raise unittest.SkipTest('Optional SQLite checkpointer or prebuilt package absent')

from cfa_checkpoint_recovery import CheckpointRecovery, ReconciliationRequired
from cfa_effect_reconciliation import EffectDispatch, SyntheticReceiver, _distinct_storage
from cfa_langchain_tool import AdvisoryFacts
from policy_activation import ActivationError, PolicyStore, make_head
from policy_snapshot import PolicySnapshot


_SIDECARS = ('-journal', '-wal', '-shm')


def _reject(message: str):
    raise ActivationError(message)


def _entry(path: Path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _ordinary_path(path: Path, *, fresh: bool = False):
    """Require an unambiguous absolute path through ordinary directories."""
    if type(path) is not type(Path()) or not path.is_absolute():
        _reject('Expected an absolute native Path')
    if not path.name or '..' in path.parts:
        _reject('Ambiguous storage path')

    for component in path.parts[1:]:
        if (component.endswith((' ', '.')) or ':' in component
                or '\x00' in component):
            _reject('Ambiguous storage component')

    for directory in reversed(path.parents):
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, 'st_file_attributes', 0)
                & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
            _reject('Indirect storage directory')

    if path.parent.resolve(strict=True) != path.parent:
        _reject('Noncanonical storage directory')

    info = _entry(path)
    if fresh:
        if info is not None:
            raise FileExistsError(str(path))
        return None

    if (info is None or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0)
            & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
        _reject('Expected a direct, singly linked regular file')
    if path.resolve(strict=True) != path:
        _reject('Noncanonical storage file')
    return info


def _family(path: Path):
    return (path, *(path.with_name(path.name + suffix) for suffix in _SIDECARS))


def _checkpoint_path(path: Path, *, fresh: bool):
    info = _ordinary_path(path, fresh=fresh)
    if path.name.casefold().endswith(_SIDECARS):
        _reject('A SQLite sidecar cannot be a checkpoint')
    for sidecar in _family(path)[1:]:
        if _entry(sidecar) is not None:
            _reject('Checkpoint sidecar present')
    return info


def _separate_families(*paths: Path):
    names = set()
    for index, path in enumerate(paths):
        for previous in paths[:index]:
            _distinct_storage(previous, path)
        for member in _family(path):
            key = os.path.normcase(str(member)).casefold()
            if key in names:
                _reject('Overlapping SQLite storage families')
            names.add(key)


def recover_abandoned(
    runner: CheckpointRecovery,
    *,
    abandoned: Path,
    replacement: Path,
    text: str,
    owner_selected: bool,
    quiescent: bool,
):
    """Start the original ready grant once at a fresh owner-selected sibling.

    The runner binds the expected abandoned path and original dispatch.
    Both confirmations must come from the trusted owner, never the proposal.
    """
    if type(runner) is not CheckpointRecovery or type(runner.owner) is not EffectDispatch:
        raise TypeError('Expected the exact native runner and dispatch')
    if owner_selected is not True or quiescent is not True:
        _reject('Explicit owner selection and quiescence required')

    owner = runner.owner
    if type(text) is not str or text != owner.text:
        _reject('Expected the exact original synthetic proposal')
    if (type(abandoned) is not type(Path())
            or type(replacement) is not type(Path())
            or type(runner.path) is not type(Path())
            or str(abandoned) != str(runner.path)):
        _reject('Unexpected abandoned checkpoint path')
    if str(replacement.parent) != str(abandoned.parent):
        _reject('Expected a fresh sibling checkpoint')

    original = _checkpoint_path(abandoned, fresh=False)
    if original.st_size != 0:
        _reject('Only an abandoned zero-byte checkpoint is eligible')
    _checkpoint_path(replacement, fresh=True)

    sender, receiver = owner.store._path, owner.receiver.path
    _ordinary_path(sender)
    _ordinary_path(receiver)
    _separate_families(sender, receiver, abandoned, replacement)

    status = owner.status()
    if (status.get('state') != 'ready'
            or status.get('expired') is not False
            or status.get('stale') is not False
            or status.get('revoked', False) is not False):
        _reject('Original grant unavailable, expired, revoked, stale, or consumed')

    return CheckpointRecovery(owner, replacement).start(text)


POLICY_KEY = b'offline-policy-fixture-' * 2
EFFECT_KEY = b'offline-effect-fixture-' * 2
TEXT = 'Synthetic durable draft'


def candidate(snapshot, prior=None):
    return make_head(
        namespace='pilot',
        key=POLICY_KEY,
        snapshot=snapshot,
        epoch=1 if prior is None else prior.epoch + 1,
        previous_digest='0' * 64 if prior is None else prior.digest,
        previous_revision=None if prior is None else prior.revision,
    )


def owner_at(root, expiry):
    snapshot = PolicySnapshot([root / 'pack.json'])
    store = PolicyStore(root / 'sender.db', namespace='pilot', key=POLICY_KEY)
    receiver = SyntheticReceiver(
        root / 'receiver.db', 'lab', 'instance-01', EFFECT_KEY)
    return EffectDispatch(
        store, snapshot, candidate(snapshot).pin, 'grant-01',
        'owner', 'a' * 64, AdvisoryFacts(True, True, True, 'NORMAL'),
        TEXT, expiry, 'work-01', receiver,
    )


class InjectedInterruption(Exception):
    """Test-only exception at the native start/_run boundary."""


class AbandonedCheckpointTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / 'checkpoint.db'
        self.fresh = self.root / 'replacement.db'
        self.expiry = int(time.time()) + 3600
        rule = dict(
            id='pilot', level='HARD', applies_in_states=['READ_ONLY'],
            allowed_next_states=['TRANSACTION'], intent_classes=['DATA_ACCESS'],
            violation_type='SYNTHETIC', required_action='REVIEW',
            human_review_required=True, required_fields=[],
        )
        (self.root / 'pack.json').write_text(json.dumps(
            dict(pack='pilot', version=1, rules=[rule])), encoding='utf-8')
        self.owner = owner_at(self.root, self.expiry)
        self.head = candidate(self.owner.snapshot)
        self.owner.store.create(snapshot=self.owner.snapshot, head=self.head)
        self.owner.receiver.provision(sender_path=self.owner.store._path)
        self.owner.provision()
        self.owner.issue()
        self.runner = CheckpointRecovery(self.owner, self.path)
        self.interrupt(self.runner)

    def interrupt(self, runner):
        def stop(instance, initial, *, resend):
            self.assertIs(instance, runner)
            self.assertEqual(initial, {'text': TEXT})
            self.assertIs(resend, False)
            self.assertEqual(instance.path.stat().st_size, 0)
            raise InjectedInterruption

        with patch.object(CheckpointRecovery, '_run', stop):
            with self.assertRaises(InjectedInterruption):
                runner.start(TEXT)

    def rescue(self, **changes):
        args = dict(
            abandoned=self.path, replacement=self.fresh, text=TEXT,
            owner_selected=True, quiescent=True,
        )
        args.update(changes)
        return recover_abandoned(self.runner, **args)

    def snapshot(self):
        result = {}
        for path in self.root.rglob('*'):
            info = path.lstat()
            identity = (info.st_dev, info.st_ino, info.st_mode,
                        info.st_nlink, info.st_size, info.st_mtime_ns)
            if stat.S_ISLNK(info.st_mode):
                content = os.readlink(path)
            elif stat.S_ISREG(info.st_mode):
                content = path.read_bytes()
            else:
                content = None
            result[str(path.relative_to(self.root))] = (identity, content)
        return result

    def rejected(self, **changes):
        before = self.snapshot()
        with self.assertRaises((ActivationError, FileExistsError, TypeError)):
            self.rescue(**changes)
        self.assertEqual(self.snapshot(), before)

    def counts(self, sender, receiver):
        with closing(sqlite3.connect(
                self.owner.store._path.as_uri() + '?mode=ro', uri=True)) as db:
            for table in ('synthetic_draft', 'draft_receipt', 'effect_outbox'):
                self.assertEqual(
                    db.execute('SELECT count(*) FROM ' + table).fetchone(),
                    (sender,))
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))

        with closing(sqlite3.connect(
                self.owner.receiver.path.as_uri() + '?mode=ro', uri=True)) as db:
            rows = db.execute(
                'SELECT work_id,effect,receipt FROM synthetic_effect').fetchall()
            self.assertEqual(len(rows), receiver)
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
        if rows:
            self.assertEqual(rows[0][:2], (self.owner.work_id, TEXT))
            return rows[0][2]

    def test_interruption_strands_native_start_and_resume(self):
        self.assertEqual(self.path.read_bytes(), b'')
        with self.assertRaises(FileExistsError):
            self.runner.start(TEXT)
        with self.assertRaises(ActivationError):
            self.runner.resume()
        self.assertEqual(self.path.read_bytes(), b'')
        self.assertEqual(self.owner.status()['state'], 'ready')
        self.counts(0, 0)

    def test_rescue_and_independent_native_resume(self):
        original = self.snapshot()[self.path.name]
        binding = self.owner._binding()
        result = self.rescue()
        self.assertEqual(result['state'], 'ACKED')
        self.assertEqual(result, self.owner.delivery_status())
        self.assertEqual(result['receipt'], self.counts(1, 1))
        self.assertFalse(json.loads(result['receipt'])['body']['authorized'])
        self.assertEqual(self.owner._binding(), binding)
        self.assertGreater(self.fresh.stat().st_size, 0)
        self.assertFalse(self.path.samefile(self.fresh))

        reopened = owner_at(self.root, self.expiry)
        resumed = CheckpointRecovery(reopened, self.fresh)
        self.assertEqual(resumed._config(), self.runner._config())
        self.assertEqual(resumed.resume(), result)
        self.assertEqual(resumed.resume(), result)
        self.assertEqual(self.counts(1, 1), result['receipt'])
        self.assertEqual(self.snapshot()[self.path.name], original)
        self.assertEqual(self.path.read_bytes(), b'')

    def test_exact_text_and_explicit_owner_confirmations(self):
        for changes in (
            dict(text=TEXT + ' '), dict(text=None), dict(text=TEXT.encode()),
            dict(owner_selected=False), dict(owner_selected=1),
            dict(quiescent=False), dict(quiescent=1),
        ):
            with self.subTest(changes=changes):
                self.rejected(**changes)

    def test_wrong_missing_and_ambiguous_paths(self):
        other = self.root / 'unrelated.db'
        other.touch()
        for changes in (
            dict(abandoned=other),
            dict(abandoned=self.root / 'missing.db'),
            dict(abandoned=Path('checkpoint.db')),
            dict(replacement=Path('replacement.db')),
            dict(replacement=self.path),
            dict(replacement=self.root / '..' / self.root.name / 'other.db'),
            dict(replacement=self.root / 'nested' / 'other.db'),
        ):
            with self.subTest(changes=changes):
                self.rejected(**changes)
        missing = self.root / 'absent.db'
        self.runner = CheckpointRecovery(self.owner, missing)
        self.rejected(abandoned=missing)

    def test_nonempty_original_is_never_recovered(self):
        with self.path.open('ab') as stream:
            stream.write(b'\x00')
        self.rejected()

    def test_existing_replacement_and_ledger_aliases(self):
        self.fresh.write_bytes(b'preserve this file')
        self.rejected()
        for ledger in (self.owner.store._path, self.owner.receiver.path):
            for target in _family(ledger):
                with self.subTest(target=target):
                    self.rejected(replacement=target)
            self.rejected(abandoned=ledger)

    def test_checkpoint_sidecars_and_sidecar_names(self):
        for base in (self.path, self.fresh):
            for sidecar in _family(base)[1:]:
                with self.subTest(sidecar=sidecar):
                    sidecar.write_bytes(b'preserve sidecar')
                    self.rejected()
                    sidecar.unlink()
        for suffix in _SIDECARS:
            self.rejected(replacement=self.root / ('other.db' + suffix))

    def test_symlinks_and_dangling_sidecars(self):
        link = self.root / 'link.db'
        try:
            link.symlink_to(self.path)
        except (OSError, NotImplementedError) as error:
            self.skipTest(str(error))
        self.rejected(replacement=link)
        bound = self.runner
        self.runner = CheckpointRecovery(self.owner, link)
        self.rejected(abandoned=link)
        self.runner = bound

        dangling = self.root / 'replacement.db-wal'
        dangling.symlink_to(self.root / 'missing.db')
        self.rejected()

    def test_hardlinked_original_and_ledger(self):
        alias = self.root / 'alias.db'
        try:
            os.link(self.path, alias)
        except (OSError, NotImplementedError) as error:
            self.skipTest(str(error))
        self.rejected()
        alias.unlink()
        os.link(self.owner.store._path, alias)
        self.rejected(replacement=alias)
        self.rejected()

    def test_unavailable_authority_preflight(self):
        ready = self.owner.status()
        self.assertEqual(ready['state'], 'ready')
        for change in (
            dict(stale=True), dict(expired=True), dict(state='revoked'),
            dict(revoked=True), dict(state='consumed'), dict(state='unknown'),
        ):
            with self.subTest(change=change):
                status = {**ready, **change}
                with patch.object(EffectDispatch, 'status', return_value=status):
                    self.rejected()

    def test_real_consumption_cannot_authorize_another_start(self):
        result = self.rescue()
        self.assertEqual(self.owner.status()['state'], 'consumed')
        self.rejected(replacement=self.root / 'second.db')
        self.assertEqual(self.counts(1, 1), result['receipt'])
        self.assertEqual(self.path.read_bytes(), b'')


    def test_real_revocation_rejects_recovery(self):
        self.owner.revoke()
        self.assertEqual(self.owner.status()['state'], 'revoked')
        self.rejected()
        self.assertEqual(self.path.read_bytes(), b'')
        self.assertIsNone(_entry(self.fresh))
        self.counts(0, 0)

    def test_real_policy_rotation_rejects_stale_grant(self):
        head = candidate(self.owner.snapshot, self.head)
        self.owner.store.activate(
            snapshot=self.owner.snapshot, head=head, prior=self.head.pin)
        self.assertIs(self.owner.status()['stale'], True)
        self.rejected()
        self.assertEqual(self.path.read_bytes(), b'')
        self.assertIsNone(_entry(self.fresh))
        self.counts(0, 0)

    def test_real_expiry_persists_tombstone(self):
        original = self.snapshot()[self.path.name]
        self.assertEqual(self.owner.status()['state'], 'ready')
        with patch('cfa_atomic_dispatch.time.time_ns',
                   return_value=self.expiry * 10**9):
            with self.assertRaises(ActivationError):
                self.rescue()
        reopened = owner_at(self.root, self.expiry)
        status = reopened.status()
        self.assertEqual(status['state'], 'expired')
        self.assertEqual(self.snapshot()[self.path.name], original)
        self.assertEqual(self.path.read_bytes(), b'')
        for member in _family(self.fresh):
            self.assertIsNone(_entry(member))
        self.counts(0, 0)

    def test_revocation_between_preflight_and_native_start(self):
        original = self.snapshot()[self.path.name]
        native_start = CheckpointRecovery.start
        replacement_starts = []

        def revoke_before_start(instance, text):
            if instance.path == self.fresh:
                self.assertIs(instance.owner, self.owner)
                self.assertEqual(text, TEXT)
                replacement_starts.append(instance.path)
                self.owner.revoke()
            return native_start(instance, text)

        with patch.object(CheckpointRecovery, 'start', revoke_before_start):
            with self.assertRaises(ActivationError):
                self.rescue()
        self.assertEqual(replacement_starts, [self.fresh])
        self.assertEqual(self.owner.status()['state'], 'revoked')
        self.assertEqual(self.snapshot()[self.path.name], original)
        self.assertEqual(self.path.read_bytes(), b'')
        self.counts(0, 0)


if __name__ == '__main__':
    unittest.main(argv=['abandoned_checkpoint_selftest'])

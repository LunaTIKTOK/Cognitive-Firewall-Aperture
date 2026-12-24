"""Offline synthetic enqueue and independently durable effect reconciliation."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .cfa_atomic_dispatch import SyntheticDispatch, _SCHEMA, _canonical
from .cfa_langchain_tool import _identifier
from .policy_activation import ActivationError

_SEND = b'CFA-synthetic-committed-envelope-v1\x00'
_ACK = b'CFA-synthetic-effect-receipt-v1\x00'
_PIN = b'CFA-synthetic-transport-pin-v1\x00'
_MAX = 16384

_OUTBOX = (
    '''CREATE TABLE effect_outbox (
        work_id TEXT PRIMARY KEY NOT NULL, grant_id TEXT NOT NULL UNIQUE,
        envelope TEXT NOT NULL, tag BLOB NOT NULL CHECK(length(tag)=32),
        state TEXT NOT NULL CHECK(state IN ('PENDING','UNKNOWN','ACKED')),
        receipt TEXT,
        CHECK((state='ACKED')=(receipt IS NOT NULL)))''',
    '''CREATE TRIGGER outbox_initial BEFORE INSERT ON effect_outbox
       WHEN NEW.state<>'PENDING' OR EXISTS(SELECT 1 FROM effect_outbox
         WHERE work_id=NEW.work_id OR grant_id=NEW.grant_id)
       BEGIN SELECT RAISE(ABORT,'reserved work or grant'); END''',
    '''CREATE TRIGGER outbox_transition BEFORE UPDATE ON effect_outbox
       WHEN OLD.state='ACKED' OR NEW.state NOT IN ('UNKNOWN','ACKED')
         OR NEW.work_id IS NOT OLD.work_id OR NEW.grant_id IS NOT OLD.grant_id
         OR NEW.envelope IS NOT OLD.envelope OR NEW.tag IS NOT OLD.tag
         OR NEW.rowid IS NOT OLD.rowid
       BEGIN SELECT RAISE(ABORT,'invalid outbox transition'); END''',
    '''CREATE TRIGGER outbox_keep BEFORE DELETE ON effect_outbox
       BEGIN SELECT RAISE(ABORT,'reserved work'); END''',
)

_RECEIVER = (
    '''CREATE TABLE receiver_identity (
        slot INTEGER PRIMARY KEY CHECK(slot=1), recipient TEXT NOT NULL,
        instance TEXT NOT NULL, key_check BLOB NOT NULL)''',
    '''CREATE TABLE synthetic_effect (
        work_id TEXT PRIMARY KEY NOT NULL, envelope TEXT NOT NULL,
        tag BLOB NOT NULL, effect TEXT NOT NULL, receipt TEXT NOT NULL UNIQUE)''',
    '''CREATE TRIGGER effect_once BEFORE INSERT ON synthetic_effect
       WHEN EXISTS(SELECT 1 FROM synthetic_effect
                   WHERE work_id=NEW.work_id OR receipt=NEW.receipt)
       BEGIN SELECT RAISE(ABORT,'reserved effect'); END''',
    '''CREATE TRIGGER effect_keep BEFORE DELETE ON synthetic_effect
       BEGIN SELECT RAISE(ABORT,'immutable effect'); END''',
    '''CREATE TRIGGER effect_fixed BEFORE UPDATE ON synthetic_effect
       BEGIN SELECT RAISE(ABORT,'immutable effect'); END''',
)


def _check_schema(db, statements):
    for statement in statements:
        _, kind, name, _ = statement.split(None, 3)
        row = db.execute('SELECT sql FROM main.sqlite_master WHERE type=? AND name=?',
                         (kind.lower(), name)).fetchone()
        if row is None or type(row[0]) is not str or row[0].strip() != statement.strip():
            raise ActivationError('Missing or incompatible synthetic schema: ' + name)


def _distinct_storage(sender, target):
    def family(path):
        names = set()
        identities = set()
        resolved = path.resolve()
        for base in dict.fromkeys((path, resolved)):
            for suffix in ('', '-journal', '-wal', '-shm'):
                entry = Path(str(base) + suffix)
                names.add(entry.resolve() if suffix else resolved)
                try:
                    info = entry.stat()
                except FileNotFoundError:
                    continue
                identities.add((info.st_dev, info.st_ino))
        return names, identities

    sender_names, sender_ids = family(sender)
    target_names, target_ids = family(target)
    if not sender_names.isdisjoint(target_names) or not sender_ids.isdisjoint(target_ids):
        raise ActivationError('Sender and receiver storage must be distinct')


def _bounded(value):
    if type(value) is not str or not 1 <= len(value) <= _MAX or not value.isascii():
        raise ActivationError('Invalid bounded synthetic message')
    return value


def _mac(key, domain, message):
    return hmac.digest(key, domain + _bounded(message).encode('ascii'), 'sha256')


def _verify(actual, expected):
    if type(actual) is not bytes or len(actual) != 32 or not hmac.compare_digest(actual, expected):
        raise ActivationError('Synthetic authentication failed')


@dataclass(frozen=True, slots=True)
class SyntheticReceiver:
    """Trusted owner-selected endpoint. Never expose this object to graph inputs."""

    path: Path
    recipient: str
    instance: str
    key: bytes = field(repr=False)

    def __post_init__(self):
        if not isinstance(self.path, Path) or not self.path.is_absolute():
            raise ActivationError('Expected an absolute receiver path')
        _identifier(self.recipient)
        _identifier(self.instance)
        if type(self.key) is not bytes or not 32 <= len(self.key) <= 128:
            raise ActivationError('Expected 32–128 synthetic receiver key bytes')

    def _identity(self):
        return _canonical([self.recipient, self.instance])

    def _transport_pin(self):
        return _mac(self.key, _PIN, self._identity()).hex()

    @contextmanager
    def _connection(self, *, write, creating=False):
        uri = self.path.as_uri() + '?mode=rw'
        with closing(sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)) as db:
            if db.execute('PRAGMA journal_mode=DELETE').fetchone() != ('delete',):
                raise ActivationError('DELETE journal required')
            db.execute('PRAGMA synchronous=EXTRA')
            if db.execute('PRAGMA synchronous').fetchone() != (3,):
                raise ActivationError('EXTRA synchronization required')
            with db:
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                if not creating:
                    _check_schema(db, _RECEIVER)
                    self._check_identity(db)
                yield db

    def _check_identity(self, db):
        rows = db.execute('SELECT slot,recipient,instance,key_check FROM receiver_identity LIMIT 2').fetchall()
        if len(rows) != 1 or rows[0][:3] != (1, self.recipient, self.instance):
            raise ActivationError('Unexpected receiver identity')
        _verify(rows[0][3], _mac(self.key, b'CFA-synthetic-receiver-v1\x00', self._identity()))

    def provision(self, *, sender_path: Path):
        """Explicit exclusive creation. Use a fresh, independently assigned instance ID."""
        sender = Path(sender_path).absolute()
        sender.resolve(strict=True)
        _distinct_storage(sender, self.path)
        with self.path.open('xb'):
            pass
        with self._connection(write=True, creating=True) as db:
            for statement in _RECEIVER:
                db.execute(statement)
            _check_schema(db, _RECEIVER)
            check = _mac(self.key, b'CFA-synthetic-receiver-v1\x00', self._identity())
            db.execute('INSERT INTO receiver_identity VALUES (1,?,?,?)',
                       (self.recipient, self.instance, check))
            self._check_identity(db)

    def _authenticate(self, envelope, tag):
        _verify(tag, _mac(self.key, _SEND, envelope))
        try:
            data = json.loads(envelope)
            if (type(data) is not dict or set(data) != {'version', 'work_id', 'recipient',
                    'instance', 'transport_pin', 'owner'} or _canonical(data) != envelope
                    or type(data['version']) is not int or data['version'] != 2
                    or data['recipient'] != self.recipient or data['instance'] != self.instance
                    or type(data['transport_pin']) is not str
                    or not hmac.compare_digest(data['transport_pin'], self._transport_pin())):
                raise ActivationError('Wrong synthetic recipient or format')
            work = _identifier(data['work_id'])
            owner = data['owner']
            _identifier(owner['grant_id'])
            text = owner['effect']['text']
            if (type(text) is not str or not 1 <= len(text) <= 256 or not text.strip()
                    or not text.isascii() or not text.isprintable()):
                raise ActivationError('Invalid synthetic effect')
            return work, text
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            raise ActivationError('Invalid committed envelope') from exc

    def _receipt(self, envelope, nonce):
        if (type(nonce) is not str or len(nonce) != 32
                or any(c not in '0123456789abcdef' for c in nonce)):
            raise ActivationError('Invalid receipt identifier')
        body = dict(envelope_sha256=hashlib.sha256(_bounded(envelope).encode('ascii')).hexdigest(),
                    recipient=self.recipient, instance=self.instance, nonce=nonce,
                    outcome='synthetic_effect_recorded', authorized=False)
        return _canonical(dict(body=body, mac=_mac(self.key, _ACK, _canonical(body)).hex()))

    def validate(self, envelope, receipt):
        try:
            supplied = json.loads(_bounded(receipt))
            expected = self._receipt(_bounded(envelope), supplied['body']['nonce'])
            if not hmac.compare_digest(receipt, expected):
                raise ActivationError('Receipt binding mismatch')
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            raise ActivationError('Invalid synthetic receipt') from exc
        return receipt

    def _read(self, db, work, envelope, tag, text):
        row = db.execute('SELECT envelope,tag,effect,receipt FROM synthetic_effect WHERE work_id=?',
                         (work,)).fetchone()
        if row is None:
            return None
        if row[0] != envelope or row[2] != text:
            raise ActivationError('Conflicting receiver work binding')
        _verify(row[1], tag)
        return self.validate(envelope, row[3])

    def poll(self, envelope, tag):
        work, text = self._authenticate(envelope, tag)
        with self._connection(write=False) as db:
            return self._read(db, work, envelope, tag, text)

    def deliver(self, envelope, tag):
        work, text = self._authenticate(envelope, tag)
        with self._connection(write=True) as db:
            receipt = self._read(db, work, envelope, tag, text)
            if receipt is None:
                receipt = self._receipt(envelope, secrets.token_hex(16))
                result = db.execute('INSERT INTO synthetic_effect VALUES (?,?,?,?,?)',
                                    (work, envelope, tag, text, receipt))
                if result.rowcount != 1 or self._read(db, work, envelope, tag, text) != receipt:
                    raise ActivationError('Effect readback failed')
        return receipt


@dataclass(frozen=True, slots=True)
class EffectDispatch(SyntheticDispatch):
    """The inherited tool consumes a permit and enqueues. Only the owner delivers."""

    work_id: str
    receiver: SyntheticReceiver = field(repr=False)

    def __post_init__(self):
        SyntheticDispatch.__post_init__(self)
        _identifier(self.work_id)
        if type(self.receiver) is not SyntheticReceiver:
            raise TypeError('Expected exact synthetic receiver')
        if hmac.compare_digest(self.receiver.key, self.store._key):
            raise ActivationError('Use a separate synthetic transport key')
        self._separate()
        _bounded(self._binding())

    def _separate(self):
        _distinct_storage(self.store._path, self.receiver.path)

    def _binding(self):
        return _canonical(dict(version=2, work_id=self.work_id,
            recipient=self.receiver.recipient, instance=self.receiver.instance,
            transport_pin=self.receiver._transport_pin(),
            owner=json.loads(SyntheticDispatch._binding(self))))

    def _tag(self, envelope):
        return _mac(self.receiver.key, _SEND, envelope)

    def provision(self):
        self._separate()
        with self.receiver._connection(write=False):
            pass
        with self.store._connection(write=True) as db:
            self._current(db)
            for statement in _SCHEMA + _OUTBOX:
                db.execute(statement)
            _check_schema(db, _SCHEMA + _OUTBOX)

    def _outbox(self, db):
        rows = db.execute('''SELECT work_id,grant_id,envelope,tag,state,receipt
            FROM effect_outbox WHERE work_id=? OR grant_id=? LIMIT 2''',
            (self.work_id, self.grant_id)).fetchall()
        if len(rows) != 1 or rows[0][:3] != (self.work_id, self.grant_id, self._binding()):
            raise ActivationError('Missing or conflicting committed outbox')
        _, _, envelope, tag, state, receipt = rows[0]
        _verify(tag, self._tag(envelope))
        if state == 'ACKED':
            self.receiver.validate(envelope, receipt)
        elif state not in ('PENDING', 'UNKNOWN') or receipt is not None:
            raise ActivationError('Invalid outbox state')
        return envelope, tag, state, receipt

    def _row(self, db):
        _check_schema(db, _SCHEMA + _OUTBOX)
        state = SyntheticDispatch._row(self, db)
        if state == 'consumed':
            self._outbox(db)
        elif db.execute('SELECT 1 FROM effect_outbox WHERE grant_id=?',
                        (self.grant_id,)).fetchone() is not None:
            raise ActivationError('Outbox without consumed permit')
        return state

    def _transition(self, db, state):
        if state == 'consumed':
            envelope = self._binding()
            result = db.execute('''INSERT INTO effect_outbox
                VALUES (?,?,?,?,'PENDING',NULL)''',
                (self.work_id, self.grant_id, envelope, self._tag(envelope)))
            if result.rowcount != 1:
                raise ActivationError('Enqueue failed')
        SyntheticDispatch._transition(self, db, state)

    def _committed(self, db):
        self.store._load(db)
        if self._row(db) != 'consumed':
            raise ActivationError('No committed enqueue')
        return self._outbox(db)

    def delivery_status(self):
        with self.store._connection(write=False) as db:
            _, _, state, receipt = self._committed(db)
        return dict(work_id=self.work_id, state=state, receipt=receipt)

    def _record(self, db, state, receipt=None):
        envelope, tag, old, previous = self._committed(db)
        if old == 'ACKED':
            if receipt is not None and not hmac.compare_digest(previous, receipt):
                raise ActivationError('Conflicting acknowledgement')
            return envelope, tag, old, previous
        result = db.execute('''UPDATE effect_outbox SET state=?,receipt=?
            WHERE work_id=? AND grant_id=? AND state=?''',
            (state, receipt, self.work_id, self.grant_id, old))
        row = self._committed(db)
        if result.rowcount != 1 or row != (envelope, tag, state, receipt):
            raise ActivationError('Outbox update failed')
        return row

    def acknowledge(self, receipt):
        """Owner-only. Require an exact receipt actually stored by this receiver."""
        self._separate()
        with self.store._connection(write=False) as db:
            envelope, tag, _, _ = self._committed(db)
        self.receiver.validate(envelope, receipt)
        known = self.receiver.poll(envelope, tag)
        if known is None or not hmac.compare_digest(known, receipt):
            raise ActivationError('Unknown or foreign receipt')
        with self.store._connection(write=True) as db:
            self._record(db, 'ACKED', receipt)
        return self.delivery_status()

    def recover(self, *, resend=False):
        """Poll once. Explicit resend permits at most one exact delivery attempt."""
        if type(resend) is not bool:
            raise TypeError('Expected an explicit boolean')
        self._separate()
        with self.store._connection(write=True) as db:
            envelope, tag, state, receipt = self._record(db, 'UNKNOWN')
        if state == 'ACKED':
            return self.delivery_status()
        try:
            receipt = self.receiver.poll(envelope, tag)
            if receipt is None and resend:
                receipt = self.receiver.deliver(envelope, tag)
            if receipt is not None:
                return self.acknowledge(receipt)
        except (TimeoutError, sqlite3.OperationalError):
            pass
        return self.delivery_status()

"""Local synthetic authenticated policy activation. Advisory use only."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .policy_snapshot import AdvisoryEvaluation, PolicySnapshot, evaluate_advisory

_DOMAIN = b'CFA-policy-activation-v2\x00'
_ZERO = '0' * 64
_MAX_EPOCH = (1 << 63) - 1
_MAX_NAMESPACE_BYTES = 255
_HEX = re.compile(r'[0-9a-f]{64}')
_REQUEST_FIELDS = frozenset({
    'current_state', 'requested_next_state', 'intent_class', 'tool_name',
    'actor_identity_ok', 'approval_token_present', 'solvency_ok',
    'reputation_tier',
})


class ActivationError(ValueError):
    """Invalid, unauthenticated or unexpected policy head."""


def _epoch(value: int) -> None:
    if type(value) is not int or not 1 <= value <= _MAX_EPOCH:
        raise ActivationError('Expected a positive SQLite integer epoch')


def _digest(value: str) -> None:
    if type(value) is not str or not _HEX.fullmatch(value):
        raise ActivationError('Expected a lowercase SHA-256 digest')


def _namespace(value: str) -> None:
    if (type(value) is not str or len(value) > _MAX_NAMESPACE_BYTES
            or not value.strip() or '\x00' in value):
        raise ActivationError('Invalid namespace')
    try:
        encoded = value.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ActivationError('Invalid namespace encoding') from exc
    if len(encoded) > _MAX_NAMESPACE_BYTES:
        raise ActivationError('Namespace exceeds 255 UTF-8 bytes')


def _key(value: bytes) -> None:
    if type(value) is not bytes or len(value) < 32:
        raise ActivationError('Expected at least 32 synthetic key bytes')


def _revision(snapshot: PolicySnapshot) -> str:
    if type(snapshot) is not PolicySnapshot:
        raise TypeError('Expected an exact PolicySnapshot')
    revision = getattr(snapshot, 'revision', None)
    _digest(revision)
    return revision


@dataclass(frozen=True, slots=True)
class Pin:
    epoch: int
    revision: str
    head_digest: str

    def __post_init__(self) -> None:
        _epoch(self.epoch)
        _digest(self.revision)
        _digest(self.head_digest)
        if self.head_digest == _ZERO:
            raise ActivationError('Reserved head digest')


@dataclass(frozen=True, slots=True)
class Head:
    namespace: str
    epoch: int
    revision: str
    previous_digest: str
    mac: bytes
    previous_revision: str | None = None

    def __post_init__(self) -> None:
        _namespace(self.namespace)
        _epoch(self.epoch)
        _digest(self.revision)
        _digest(self.previous_digest)
        if self.epoch == 1:
            if self.previous_digest != _ZERO or self.previous_revision is not None:
                raise ActivationError('Invalid genesis link')
        else:
            _digest(self.previous_revision)
            if self.previous_digest == _ZERO:
                raise ActivationError('Missing predecessor digest')
        if type(self.mac) is not bytes or len(self.mac) != 32:
            raise ActivationError('Expected a 32-byte MAC')

    @property
    def pin(self) -> Pin:
        return Pin(self.epoch, self.revision, self.digest)

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.message() + self.mac).hexdigest()

    def message(self) -> bytes:
        fields = [self.namespace, self.epoch, self.revision,
                  self.previous_digest, self.previous_revision]
        return _DOMAIN + json.dumps(
            fields, ensure_ascii=True, separators=(',', ':')
        ).encode('ascii')


@dataclass(frozen=True, slots=True)
class AdvisoryReceipt:
    """Identity of the selected policy and its advisory outcome only."""

    pin: Pin
    evaluation: AdvisoryEvaluation


def make_head(*, namespace: str, key: bytes, snapshot: PolicySnapshot,
              epoch: int, previous_digest: str,
              previous_revision: str | None = None) -> Head:
    """Provision an authenticated candidate using a synthetic shared key."""
    _key(key)
    fields = (namespace, epoch, _revision(snapshot), previous_digest)
    unsigned = Head(*fields, bytes(32), previous_revision)
    mac = hmac.digest(key, unsigned.message(), 'sha256')
    return Head(*fields, mac, previous_revision)


class PolicyStore:
    """One owner-configured local database per namespace."""

    def __init__(self, path: str | Path, *, namespace: str, key: bytes):
        _namespace(namespace)
        _key(key)
        if not isinstance(path, (str, Path)):
            raise ActivationError('Expected a local database path')
        name = str(path)
        if not name.strip() or '\x00' in name or name == ':memory:':
            raise ActivationError('Expected a local database path')
        self._path = Path(path).absolute()
        self._namespace = namespace
        self._key = key

    @contextmanager
    def _connection(self, *, write: bool) -> Iterator[sqlite3.Connection]:
        uri = self._path.as_uri() + '?mode=rw'
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
            if db.execute('PRAGMA journal_mode=DELETE').fetchone() != ('delete',):
                raise ActivationError('DELETE journal required')
            db.execute('PRAGMA synchronous=EXTRA')
            if db.execute('PRAGMA synchronous').fetchone() != (3,):
                raise ActivationError('EXTRA synchronization required')
            with db:
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                yield db

    def _verify(self, head: Head) -> None:
        if type(head) is not Head or head.namespace != self._namespace:
            raise ActivationError('Unexpected head or namespace')
        expected = hmac.digest(self._key, head.message(), 'sha256')
        if not hmac.compare_digest(head.mac, expected):
            raise ActivationError('Invalid head MAC')

    def _load(self, db: sqlite3.Connection) -> Head:
        rows = db.execute(
            'SELECT slot, namespace, epoch, revision, previous_digest, mac, '
            'previous_revision FROM policy_head LIMIT 2'
        ).fetchall()
        if len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] != 1:
            raise ActivationError('Expected exactly one policy head')
        head = Head(*rows[0][1:])
        self._verify(head)
        return head

    def _candidate(self, snapshot: PolicySnapshot, head: Head) -> None:
        revision = _revision(snapshot)
        self._verify(head)
        if head.revision != revision:
            raise ActivationError('Snapshot revision mismatch')

    @staticmethod
    def _check_pin(head: Head, pin: Pin) -> None:
        if type(pin) is not Pin or head.pin != pin:
            raise ActivationError('Unexpected committed policy head')

    def create(self, *, snapshot: PolicySnapshot, head: Head) -> Head:
        """Exclusively create a new database with an authenticated genesis."""
        self._candidate(snapshot, head)
        if head.epoch != 1:
            raise ActivationError('Genesis must have epoch 1')
        with self._path.open('xb'):
            pass
        with self._connection(write=True) as db:
            db.execute('CREATE TABLE policy_head ('
                       'slot INTEGER PRIMARY KEY CHECK(slot=1), '
                       'namespace TEXT NOT NULL, epoch INTEGER NOT NULL, '
                       'revision TEXT NOT NULL, previous_digest TEXT NOT NULL, '
                       'mac BLOB NOT NULL, previous_revision TEXT)')
            db.execute('INSERT INTO policy_head VALUES (1,?,?,?,?,?,?)',
                       (head.namespace, head.epoch, head.revision,
                        head.previous_digest, head.mac, head.previous_revision))
            if self._load(db) != head:
                raise ActivationError('Genesis verification failed')
        return head

    def read(self, *, snapshot: PolicySnapshot, pin: Pin) -> Head:
        revision = _revision(snapshot)
        with self._connection(write=False) as db:
            head = self._load(db)
            self._check_pin(head, pin)
            if revision != head.revision:
                raise ActivationError('Snapshot revision mismatch')
        return head

    def activate(self, *, snapshot: PolicySnapshot, head: Head, prior: Pin) -> Head:
        self._candidate(snapshot, head)
        if (type(prior) is not Pin or head.epoch != prior.epoch + 1
                or head.previous_revision != prior.revision
                or head.previous_digest != prior.head_digest):
            raise ActivationError('Expected the exact authenticated predecessor')
        with self._connection(write=True) as db:
            current = self._load(db)
            if current == head:
                return current
            self._check_pin(current, prior)
            result = db.execute(
                'UPDATE policy_head SET epoch=?, revision=?, previous_digest=?, '
                'mac=?, previous_revision=? '
                'WHERE slot=1 AND epoch=? AND revision=? AND mac=?',
                (head.epoch, head.revision, head.previous_digest, head.mac,
                 head.previous_revision, current.epoch, current.revision,
                 current.mac),
            )
            if result.rowcount != 1 or self._load(db) != head:
                raise ActivationError('Head changed during activation')
        return head

    def evaluate(self, *, snapshot: PolicySnapshot, pin: Pin,
                 **request: Any) -> AdvisoryReceipt:
        if request.keys() - _REQUEST_FIELDS:
            raise ActivationError('Unexpected advisory request field')
        head = self.read(snapshot=snapshot, pin=pin)
        evaluation = evaluate_advisory(
            snapshot=snapshot, expected_revision=head.revision, **request
        )
        return AdvisoryReceipt(pin=head.pin, evaluation=evaluation)

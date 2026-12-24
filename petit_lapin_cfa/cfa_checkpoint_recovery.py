"""Native synchronous LangGraph recovery for the offline CFA synthetic outbox."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypedDict

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from .cfa_effect_reconciliation import EffectDispatch, _distinct_storage
from .policy_activation import ActivationError

_DOMAIN = b'CFA-synthetic-checkpoint-v1\x00'
_SIDECARS = ('-journal', '-wal', '-shm')


class ReconciliationRequired(ActivationError):
    """The original committed delivery remains uncertain after one recovery pass."""


class _State(TypedDict, total=False):
    text: str
    completed: bool


@dataclass(frozen=True, slots=True)
class CheckpointRecovery:
    """Owner-only runner. Give an agent access solely to the proposal argument."""

    owner: EffectDispatch = field(repr=False)
    path: Path = field(repr=False)

    def __post_init__(self):
        if type(self.owner) is not EffectDispatch:
            raise TypeError('Expected exact synthetic effect dispatch')
        if not isinstance(self.path, Path) or not self.path.is_absolute():
            raise ActivationError('Expected an absolute checkpoint path')
        self._separate()

    def _separate(self):
        sender = self.owner.store._path
        receiver = self.owner.receiver.path
        _distinct_storage(sender, receiver)
        _distinct_storage(sender, self.path)
        _distinct_storage(receiver, self.path)

    def _config(self):
        # The existing canonical envelope binds the complete original proposal,
        # grant, policy pin, work identity and authenticated transport identity.
        binding = self.owner._binding().encode('ascii')
        thread = hashlib.sha256(_DOMAIN + binding).hexdigest()
        return {'configurable': {'thread_id': thread}}

    def _check_text(self, text):
        if type(text) is not str or text != self.owner.text:
            raise ActivationError('Expected the exact original synthetic proposal')

    def _acknowledged(self):
        if self.owner.status()['state'] != 'consumed':
            raise ActivationError('No committed original grant')
        result = self.owner.delivery_status()
        if result['state'] != 'ACKED':
            raise ReconciliationRequired('Original delivery is not acknowledged')
        return result

    def _graph(self, saver, *, resend):
        owner = self.owner
        retry_available = resend

        def enqueue(state: _State):
            self._check_text(state.get('text'))
            status = owner.status()
            if status['state'] == 'consumed':
                owner.delivery_status()
            elif (status['state'] == 'ready' and not status['expired']
                  and not status['stale']):
                owner.tool().invoke({'text': owner.text})
                owner.delivery_status()
            else:
                raise ActivationError('Original grant unavailable or stale')
            return {'completed': False}

        def reconcile(state: _State):
            nonlocal retry_available
            self._check_text(state.get('text'))
            if owner.status()['state'] != 'consumed':
                raise ActivationError('No committed original grant')
            delivery = owner.delivery_status()
            if delivery['state'] != 'ACKED':
                attempt = delivery['state'] == 'PENDING' or retry_available
                retry_available = False
                owner.recover(resend=attempt)
            self._acknowledged()
            return {'completed': True}

        builder = StateGraph(_State)
        builder.add_node('enqueue', enqueue)
        builder.add_node('reconcile', reconcile)
        builder.add_edge(START, 'enqueue')
        builder.add_edge('enqueue', 'reconcile')
        builder.add_edge('reconcile', END)
        return builder.compile(checkpointer=saver)

    def start(self, text: str):
        """Start once in a fresh owner-selected file with the exact proposal."""
        self._check_text(text)
        self._separate()
        for base in {self.path, self.path.resolve()}:
            for suffix in _SIDECARS:
                sidecar = Path(str(base) + suffix)
                if sidecar.exists() or sidecar.is_symlink():
                    raise FileExistsError(str(sidecar))
        with self.path.open('xb'):
            pass
        return self._run({'text': text}, resend=False)

    def resume(self, *, resend: bool = False):
        """Owner-only continuation. Explicitly allow at most one uncertain resend."""
        if type(resend) is not bool:
            raise TypeError('Expected an explicit boolean')
        return self._run(None, resend=resend)

    def _run(self, initial, *, resend):
        self._separate()
        config = self._config()
        uri = self.path.as_uri() + '?mode=rw'
        with closing(sqlite3.connect(uri, uri=True, timeout=5,
                                     check_same_thread=False)) as db:
            if initial is None:
                # Even a saver read runs setup, which can enable WAL and migrate
                # writes. Establish thread membership before allowing setup.
                tables = {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                if not {'checkpoints', 'writes'} <= tables:
                    raise ActivationError('Missing native checkpoint schema')
                thread = config['configurable']['thread_id']
                if db.execute(
                        'SELECT 1 FROM main.checkpoints '
                        'WHERE thread_id=? AND checkpoint_ns=? LIMIT 1',
                        (thread, '')).fetchone() is None:
                    raise ActivationError('Missing original checkpoint thread')
            saver = SqliteSaver(db, serde=JsonPlusSerializer(
                allowed_msgpack_modules=()))
            graph = self._graph(saver, resend=resend)
            if initial is None:
                if saver.get_tuple(config) is None:
                    raise ActivationError('Missing original checkpoint thread')
                snapshot = graph.get_state(config)
                self._check_text(snapshot.values.get('text'))
                if not snapshot.next:
                    return self._acknowledged()
            graph.invoke(initial, config, durability='sync')
            # Graph output and terminal checkpoints are never effect receipts.
            return self._acknowledged()

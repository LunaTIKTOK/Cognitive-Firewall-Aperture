"""One synthetic SQLite draft per owner-issued grant. No external dispatch."""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass
from typing import Any, Literal

from langchain_core.tools import StructuredTool
from langgraph.prebuilt import ToolNode
from pydantic import Field, field_validator

from .cfa_langchain_tool import AdvisoryFacts, _StrictObject, _identifier, _plain_input
from .policy_activation import ActivationError, Pin, PolicyStore
from .policy_snapshot import AdvisoryEvaluation, PolicySnapshot, evaluate_advisory
from .runtime_governance import GovernanceDecision, RuntimeState

_NAME = 'synthetic_draft_append'
_DOMAIN = b'CFA-local-synthetic-draft-v2\x00'
_FROM = RuntimeState.READ_ONLY
_TO = RuntimeState.TRANSACTION
_INTENT = 'DATA_ACCESS'

_SCHEMA = (
    '''CREATE TABLE draft_permit (
        grant_id TEXT PRIMARY KEY NOT NULL,
        binding TEXT NOT NULL,
        digest TEXT NOT NULL,
        expires INTEGER NOT NULL CHECK(typeof(expires)='integer' AND expires>0),
        state TEXT NOT NULL CHECK(state IN ('ready','revoked','expired','consumed')),
        draft TEXT,
        receipt TEXT,
        CHECK((state='consumed' AND draft IS NOT NULL AND receipt IS NOT NULL)
           OR (state<>'consumed' AND draft IS NULL AND receipt IS NULL))
    )''',
    '''CREATE TRIGGER draft_initial BEFORE INSERT ON draft_permit
       WHEN NEW.state<>'ready' OR EXISTS(
           SELECT 1 FROM draft_permit WHERE grant_id=NEW.grant_id)
       BEGIN SELECT RAISE(ABORT,'invalid or reused grant'); END''',
    '''CREATE TRIGGER draft_no_delete BEFORE DELETE ON draft_permit
       BEGIN SELECT RAISE(ABORT,'reserved grant'); END''',
    '''CREATE TRIGGER draft_transition BEFORE UPDATE ON draft_permit
       WHEN OLD.state<>'ready' OR NEW.state NOT IN ('consumed','revoked','expired')
         OR NEW.grant_id IS NOT OLD.grant_id OR NEW.binding IS NOT OLD.binding
         OR NEW.digest IS NOT OLD.digest OR NEW.expires IS NOT OLD.expires
         OR NEW.rowid IS NOT OLD.rowid
       BEGIN SELECT RAISE(ABORT,'invalid permit transition'); END''',
    '''CREATE VIEW synthetic_draft AS
       SELECT grant_id,draft FROM draft_permit WHERE state='consumed' ''',
    '''CREATE VIEW draft_receipt AS
       SELECT grant_id,receipt FROM draft_permit WHERE state='consumed' ''',
)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, allow_nan=False,
                      sort_keys=True, separators=(',', ':'))


def _digest(binding: str) -> str:
    return hashlib.sha256(_DOMAIN + binding.encode('ascii')).hexdigest()


class _Draft(_StrictObject):
    text: str = Field(min_length=1, max_length=256, pattern=r'^[ -~]+$')

    @field_validator('text', mode='before')
    @classmethod
    def bounded(cls, value):
        if (type(value) is not str or not 1 <= len(value) <= 256
                or not value.strip() or re.fullmatch(r'[ -~]+', value) is None):
            raise ValueError('Expected nonblank printable ASCII text')
        return value


class _Call(_StrictObject):
    type: Literal['tool_call']
    name: Literal['synthetic_draft_append']
    id: str
    args: _Draft

    @field_validator('type', 'name', 'id', mode='before')
    @classmethod
    def identifier(cls, value):
        return _identifier(value)

    @field_validator('args', mode='before')
    @classmethod
    def plain(cls, value):
        if type(value) is not dict:
            raise ValueError('Expected plain tool arguments')
        return value


def _input(value, *, envelope=False):
    value = _plain_input(value)
    model = _Call if envelope and 'type' in value else _Draft
    return model.model_validate(value).model_dump()


class _Tool(StructuredTool):
    @property
    def tool_call_schema(self):
        return _Draft

    def invoke(self, input: Any, config=None, **kwargs):
        return super().invoke(_input(input, envelope=True), config=config, **kwargs)

    async def ainvoke(self, input: Any, config=None, **kwargs):
        return await super().ainvoke(_input(input, envelope=True), config=config, **kwargs)

    def run(self, tool_input, *args, tool_call_id=None, **kwargs):
        if tool_call_id is not None:
            _identifier(tool_call_id)
        return super().run(_input(tool_input), *args, tool_call_id=tool_call_id, **kwargs)

    async def arun(self, tool_input, *args, tool_call_id=None, **kwargs):
        if tool_call_id is not None:
            _identifier(tool_call_id)
        return await super().arun(_input(tool_input), *args,
                                  tool_call_id=tool_call_id, **kwargs)


class _DraftNode(ToolNode):
    """Validate the complete parsed batch before ToolNode starts any workers."""

    def _parse_input(self, input):
        calls, kind = super()._parse_input(input)
        checked = [_Call.model_validate(_plain_input(c)).model_dump() for c in calls]
        if len({c['id'] for c in checked}) != len(checked):
            raise ValueError('Duplicate tool-call ID in batch')
        return checked, kind


@dataclass(frozen=True, slots=True)
class SyntheticDispatch:
    """Trusted synthetic owner configuration. Never populate from graph state."""

    store: PolicyStore
    snapshot: PolicySnapshot
    pin: Pin
    grant_id: str
    principal: str
    evidence_digest: str
    facts: AdvisoryFacts
    text: str
    expires: int

    def __post_init__(self):
        if (type(self.store) is not PolicyStore or type(self.snapshot) is not PolicySnapshot
                or type(self.pin) is not Pin or type(self.facts) is not AdvisoryFacts):
            raise TypeError('Expected exact owner configuration types')
        _identifier(self.grant_id)
        _identifier(self.principal)
        if (type(self.evidence_digest) is not str
                or re.fullmatch(r'[0-9a-f]{64}', self.evidence_digest) is None):
            raise ValueError('Expected a lowercase SHA-256 evidence digest')
        _input({'text': self.text})
        if type(self.expires) is not int or not 0 < self.expires < 1 << 63:
            raise ValueError('Expected positive SQLite integer Unix seconds')
        if self.snapshot.revision != self.pin.revision:
            raise ActivationError('Owner snapshot and pin disagree')

    def _binding(self):
        return _canonical(dict(
            version=2, grant_id=self.grant_id, principal=self.principal,
            evidence_digest=self.evidence_digest, facts=asdict(self.facts),
            pin=asdict(self.pin), expires=self.expires,
            effect=dict(action=_NAME, target='local.synthetic_draft', text=self.text),
            policy=dict(current_state=_FROM.value, requested_next_state=_TO.value,
                        intent_class=_INTENT, tool_name=_NAME, context={},
                        require_synthetic_approval=True)))

    def _receipt(self):
        return dict(action=_NAME, grant_id=self.grant_id, pin=asdict(self.pin),
                    digest=_digest(self._binding()), authorized=False,
                    next_state=_TO.value, outcome='synthetic_draft_recorded')

    def _current(self, db):
        head = self.store._load(db)
        self.store._check_pin(head, self.pin)
        if self.snapshot.revision != head.revision:
            raise ActivationError('Snapshot revision mismatch')
        return head

    def _policy(self, head):
        if self.facts.approval_token_present is not True:
            raise ActivationError('Synthetic owner approval required')
        result = evaluate_advisory(
            snapshot=self.snapshot, expected_revision=head.revision,
            current_state=_FROM, requested_next_state=_TO,
            intent_class=_INTENT, tool_name=_NAME, context={}, **asdict(self.facts))
        if (type(result) is not AdvisoryEvaluation or type(result.revision) is not str
                or result.revision != head.revision):
            raise ActivationError('Advisory revision mismatch')
        decision = result.decision
        if (type(decision) is not GovernanceDecision
                or type(decision.status) is not str or decision.status != 'ALLOW'
                or decision.current_state is not _FROM or decision.next_state is not _TO
                or decision.human_review_required is not False
                or decision.correction_requirement is not None
                or type(decision.violated_policies) is not list
                or decision.violated_policies):
            raise ActivationError('Advisory policy rejected the draft')

    def _expired(self):
        return time.time_ns() >= self.expires * 1_000_000_000

    def _row(self, db):
        row = db.execute('''SELECT binding,digest,expires,state,draft,receipt
                            FROM draft_permit WHERE grant_id=?''',
                         (self.grant_id,)).fetchone()
        if row is None:
            return None
        binding, digest, expires, state, draft, receipt = row
        if (binding != self._binding() or digest != _digest(self._binding())
                or type(expires) is not int or expires != self.expires
                or state not in ('ready', 'revoked', 'expired', 'consumed')):
            raise ActivationError('Permit binding mismatch')
        if state == 'consumed':
            if draft != self.text or receipt != _canonical(self._receipt()):
                raise ActivationError('Inconsistent committed outcome')
        elif draft is not None or receipt is not None:
            raise ActivationError('Unexpected draft or receipt')
        return state

    def _transition(self, db, state):
        binding = self._binding()
        draft = self.text if state == 'consumed' else None
        receipt = _canonical(self._receipt()) if state == 'consumed' else None
        changed = db.execute('''UPDATE draft_permit SET state=?,draft=?,receipt=?
            WHERE grant_id=? AND binding=? AND digest=? AND expires=? AND state='ready'
              AND draft IS NULL AND receipt IS NULL''',
            (state, draft, receipt, self.grant_id, binding, _digest(binding), self.expires))
        if changed.rowcount != 1 or self._row(db) != state:
            raise ActivationError('Permit transition failed')

    def provision(self):
        """Owner-only, once in an existing authenticated database."""
        with self.store._connection(write=True) as db:
            self._current(db)
            for statement in _SCHEMA:
                db.execute(statement)

    def issue(self):
        """Reserve a fresh ID for exactly the immutable owner configuration."""
        with self.store._connection(write=True) as db:
            head = self._current(db)
            self._policy(head)
            if self._expired():
                raise ActivationError('Expired permit')
            binding = self._binding()
            result = db.execute('''INSERT INTO draft_permit
                (grant_id,binding,digest,expires,state) VALUES (?,?,?,?,'ready')''',
                (self.grant_id, binding, _digest(binding), self.expires))
            if result.rowcount != 1 or self._row(db) != 'ready':
                raise ActivationError('Permit issuance failed')

    def revoke(self):
        """Cancel the exact historical grant even after policy rotation."""
        with self.store._connection(write=True) as db:
            self.store._load(db)
            if self._row(db) != 'ready':
                raise ActivationError('Permit unavailable')
            self._transition(db, 'revoked')

    def status(self):
        """Recover using the original owner binding. Latch observed ready expiry."""
        with self.store._connection(write=True) as db:
            head = self.store._load(db)
            state = self._row(db)
            if state is None:
                return {'state': 'missing'}
            expired = state == 'expired' or self._expired()
            if state == 'ready' and expired:
                self._transition(db, 'expired')
                state = 'expired'
            return dict(state=state, stale=head.pin != self.pin, expired=expired,
                        receipt=self._receipt() if state == 'consumed' else None)

    def _append(self, *, text: str):
        if _input({'text': text})['text'] != self.text:
            raise ActivationError('Unexpected synthetic draft')
        expired = False
        with self.store._connection(write=True) as db:
            head = self._current(db)
            state = self._row(db)
            if state not in ('ready', 'consumed'):
                raise ActivationError('Permit unavailable')
            self._policy(head)
            expired = self._expired()
            if expired:
                if state == 'ready':
                    self._transition(db, 'expired')
            elif state == 'ready':
                self._transition(db, 'consumed')
        # Raise outside the transaction so the expiry tombstone survives rejection.
        if expired:
            raise ActivationError('Expired permit')
        return self._receipt()

    def tool(self) -> StructuredTool:
        return _Tool.from_function(
            func=self._append, name=_NAME, args_schema=_Draft,
            description='Record one exact owner-approved synthetic local draft.')

    def node(self) -> ToolNode:
        return _DraftNode([self.tool()], handle_tool_errors='Synthetic draft rejected.')

"""Owner-only MCP transport boundary for committed synthetic effects.

The trusted host supplies identity independently of MCP tool arguments.
Only ReceiverBoundary.handle belongs behind the MCP adapter. The trusted
owner retains the dispatch, controls retries, and acknowledges stored receipts.

Operation proofs authenticate request contents under the existing receiver
key. They provide neither remote caller authentication nor replay prevention.

This module provides no network transport, grant issuance, arbitrary external
effects, or remote exactly-once guarantee.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Iterable, Literal, Mapping, TypedDict

from .cfa_effect_reconciliation import EffectDispatch, SyntheticReceiver, _MAX, _bounded
from .cfa_langchain_tool import _identifier
from .policy_activation import ActivationError


class EffectRequest(TypedDict):
    """The complete set of MCP tool arguments."""

    operation: Literal["deliver", "lookup"]
    envelope: str
    tag: str
    proof: str


class EffectResponse(TypedDict):
    """A missing receipt is valid only for a successful lookup."""

    receipt: str | None


_Operation = Literal["deliver", "lookup"]
_RequestKey = tuple[str, str]
_ParsedRequest = tuple[_Operation, str, bytes, bytes]

_REQUEST_KEYS = frozenset({"operation", "envelope", "tag", "proof"})
_HEX = re.compile(r"[0-9a-f]{64}")
_MAX_TEXT = _MAX
_PROOF_DOMAIN = b"cfa.synthetic.mcp.operation-proof\x00"
_PROOF_VERSION = 1


def _hex_schema() -> dict[str, object]:
    return {
        "type": "string",
        "minLength": 64,
        "maxLength": 64,
        "pattern": "^[0-9a-f]{64}$",
    }


REQUEST_SCHEMA = {
    "type": "object",
    "properties": {
        "operation": {
            "type": "string",
            "enum": ["deliver", "lookup"],
        },
        "envelope": {
            "type": "string",
            "minLength": 1,
            "maxLength": _MAX_TEXT,
        },
        "tag": _hex_schema(),
        "proof": _hex_schema(),
    },
    "required": ["operation", "envelope", "tag", "proof"],
    "additionalProperties": False,
}

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "receipt": {
            "anyOf": [
                {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": _MAX_TEXT,
                },
                {"type": "null"},
            ],
        },
    },
    "required": ["receipt"],
    "additionalProperties": False,
}


def _text(value: object) -> str:
    if type(value) is not str or not 1 <= len(value) <= _MAX_TEXT:
        raise ActivationError("Invalid synthetic transport text")
    return _bounded(value)


def _hex_bytes(value: object) -> bytes:
    if (
        type(value) is not str
        or len(value) != 64
        or _HEX.fullmatch(value) is None
    ):
        raise ActivationError("Invalid synthetic transport digest")
    return bytes.fromhex(value)


def _proof(
    receiver: SyntheticReceiver,
    operation: _Operation,
    envelope: str,
    tag: bytes,
) -> bytes:
    payload = json.dumps(
        [_PROOF_VERSION, operation, envelope, tag.hex()],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    return hmac.digest(
        receiver.key,
        _PROOF_DOMAIN + payload,
        hashlib.sha256,
    )


def _request(
    receiver: SyntheticReceiver,
    operation: _Operation,
    envelope: str,
    tag: bytes,
) -> EffectRequest:
    envelope = _text(envelope)
    if type(tag) is not bytes or len(tag) != 32:
        raise ActivationError("Invalid committed synthetic tag")

    return {
        "operation": operation,
        "envelope": envelope,
        "tag": tag.hex(),
        "proof": _proof(receiver, operation, envelope, tag).hex(),
    }


def _parse_request(arguments: object) -> _ParsedRequest:
    if (
        type(arguments) is not dict
        or len(arguments) != len(_REQUEST_KEYS)
        or any(type(key) is not str for key in arguments)
        or arguments.keys() != _REQUEST_KEYS
    ):
        raise ActivationError("Invalid synthetic request fields")

    operation = arguments["operation"]
    if type(operation) is not str or operation not in ("deliver", "lookup"):
        raise ActivationError("Invalid synthetic operation")

    return (
        operation,
        _text(arguments["envelope"]),
        _hex_bytes(arguments["tag"]),
        _hex_bytes(arguments["proof"]),
    )


def _parse_response(response: object) -> str | None:
    if (
        type(response) is not dict
        or len(response) != 1
        or any(type(key) is not str for key in response)
        or response.keys() != {"receipt"}
    ):
        raise ActivationError("Invalid synthetic response fields")

    receipt = response["receipt"]
    return None if receipt is None else _text(receipt)


@dataclass(frozen=True, slots=True)
class ApprovedWork:
    """Immutable host configuration derived from committed owner work."""

    principal: str
    work_id: str
    envelope: str = field(repr=False)
    receiver: SyntheticReceiver = field(repr=False)

    def __post_init__(self) -> None:
        _identifier(self.principal)
        _identifier(self.work_id)
        envelope = _text(self.envelope)
        if type(self.receiver) is not SyntheticReceiver:
            raise TypeError("Expected exact synthetic receiver")
        try:
            data = json.loads(envelope)
            if (
                json.dumps(data, ensure_ascii=True, allow_nan=False,
                           sort_keys=True, separators=(",", ":")) != envelope
                or data["owner"]["principal"] != self.principal
                or data["work_id"] != self.work_id
                or data["recipient"] != self.receiver.recipient
                or data["instance"] != self.receiver.instance
                or type(data["transport_pin"]) is not str
                or not data["transport_pin"].isascii()
                or not hmac.compare_digest(data["transport_pin"],
                                           self.receiver._transport_pin())
            ):
                raise ActivationError("Approved route binding mismatch")
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            raise ActivationError("Invalid approved route envelope") from exc

    @classmethod
    def from_dispatch(cls, dispatch: EffectDispatch) -> ApprovedWork:
        """Snapshot an exact committed dispatch without changing its state."""
        if type(dispatch) is not EffectDispatch:
            raise TypeError("Expected exact effect dispatch")
        if type(dispatch.receiver) is not SyntheticReceiver:
            raise TypeError("Expected exact synthetic receiver")

        dispatch._separate()
        with dispatch.store._connection(write=False) as db:
            envelope, tag, _, _ = dispatch._committed(db)
            work_id, _ = dispatch.receiver._authenticate(envelope, tag)
            if work_id != dispatch.work_id:
                raise ActivationError("Unexpected committed work identity")

            return cls(dispatch.principal, work_id, envelope, dispatch.receiver)


@dataclass(frozen=True, slots=True, init=False)
class ReceiverBoundary:
    """Trusted host allowlist for a narrow synthetic MCP tool."""

    _routes: Mapping[_RequestKey, ApprovedWork] = field(repr=False)

    def __init__(self, approved: Iterable[ApprovedWork]) -> None:
        routes: dict[_RequestKey, ApprovedWork] = {}
        identities: set[_RequestKey] = set()

        for item in approved:
            if type(item) is not ApprovedWork:
                raise TypeError("Expected exact approved work")

            identity = (item.principal, item.work_id)
            route = (item.principal, item.envelope)
            if identity in identities or route in routes:
                raise ActivationError("Duplicate synthetic work configuration")

            identities.add(identity)
            routes[route] = item

        object.__setattr__(self, "_routes", MappingProxyType(routes))

    def handle(
        self,
        arguments: object,
        *,
        principal: str,
    ) -> EffectResponse:
        """Handle MCP arguments using identity supplied by the trusted host."""
        if type(principal) is not str:
            raise ActivationError("Invalid synthetic principal")
        _identifier(principal)

        operation, envelope, tag, proof = _parse_request(arguments)
        approved = self._routes.get((principal, envelope))
        if approved is None:
            raise ActivationError("Unapproved synthetic work")

        receiver = approved.receiver
        expected = _proof(receiver, operation, envelope, tag)
        if not hmac.compare_digest(proof, expected):
            raise ActivationError("Invalid synthetic operation proof")

        work_id, _ = receiver._authenticate(envelope, tag)
        if (work_id != approved.work_id
                or json.loads(envelope)["owner"]["principal"] != principal):
            raise ActivationError("Unexpected synthetic work identity")

        if operation == "lookup":
            receipt = receiver.poll(envelope, tag)
            return {"receipt": None if receipt is None else _text(receipt)}

        return {"receipt": _text(receiver.deliver(envelope, tag))}


@dataclass(frozen=True, slots=True)
class _LookupTicket:
    """Retain the original owner request and its immutable contents."""

    request: EffectRequest = field(repr=False)
    snapshot: _ParsedRequest = field(repr=False)

    def verify(self, request: object) -> None:
        if request is not self.request or _parse_request(request) != self.snapshot:
            raise ActivationError("Lookup does not match the issued request")


@dataclass(slots=True, eq=False)
class OwnerBoundary:
    """Trusted owner session for one dispatch.

    Retry permission exists only in memory. A new session must issue and
    complete a fresh passive lookup before preparing any resend. The owner
    retains the original request object while transporting its JSON contents.
    """

    dispatch: EffectDispatch = field(repr=False)
    _lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    _issued: _LookupTicket | None = field(default=None, init=False, repr=False)
    _missing: _LookupTicket | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if type(self.dispatch) is not EffectDispatch:
            raise TypeError("Expected exact effect dispatch")
        if type(self.dispatch.receiver) is not SyntheticReceiver:
            raise TypeError("Expected exact synthetic receiver")

    def _clear(self) -> None:
        self._issued = None
        self._missing = None

    def _check_lookup(
        self,
        ticket: _LookupTicket,
        envelope: str,
        tag: bytes,
        state: str,
    ) -> None:
        if state != "UNKNOWN":
            raise ActivationError("Lookup requires unknown delivery state")

        expected = _request(self.dispatch.receiver, "lookup", envelope, tag)
        if ticket.snapshot != _parse_request(expected):
            raise ActivationError("Lookup does not match committed work")

    def prepare_send(self) -> EffectRequest:
        """Commit PENDING to UNKNOWN before releasing the first delivery."""
        with self._lock:
            self._clear()
            dispatch = self.dispatch
            dispatch._separate()

            with dispatch.store._connection(write=True) as db:
                _, _, state, _ = dispatch._committed(db)
                if state != "PENDING":
                    raise ActivationError("First send requires pending work")
                envelope, tag, _, _ = dispatch._record(db, "UNKNOWN")

            return _request(dispatch.receiver, "deliver", envelope, tag)

    def prepare_lookup(self) -> EffectRequest:
        """Issue a fresh passive lookup and invalidate prior retry permission."""
        with self._lock:
            self._clear()
            dispatch = self.dispatch
            dispatch._separate()

            with dispatch.store._connection(write=False) as db:
                envelope, tag, state, _ = dispatch._committed(db)
                if state != "UNKNOWN":
                    raise ActivationError("Lookup requires unknown delivery state")

            request = _request(dispatch.receiver, "lookup", envelope, tag)
            self._issued = _LookupTicket(request, _parse_request(request))
            return request

    def complete_lookup(
        self,
        *,
        lookup_request: object,
        lookup_response: object,
    ) -> EffectResponse:
        """Verify the completed exchange against the actual local receiver.

        Only a verified local miss grants one explicit resend attempt.
        Failed completion consumes the outstanding lookup.
        """
        with self._lock:
            ticket = self._issued
            self._clear()
            if ticket is None:
                raise ActivationError("No outstanding owner lookup")

            ticket.verify(lookup_request)
            receipt = _parse_response(lookup_response)
            dispatch = self.dispatch
            dispatch._separate()

            with dispatch.store._connection(write=False) as db:
                envelope, tag, state, _ = dispatch._committed(db)
                self._check_lookup(ticket, envelope, tag, state)
                actual = dispatch.receiver.poll(envelope, tag)

                if actual is not None:
                    actual = _text(actual)
                if receipt != actual:
                    raise ActivationError("Lookup disagrees with stored receipt")

            if actual is None:
                self._missing = ticket

            return {"receipt": actual}

    def prepare_resend(self, *, lookup_request: object) -> EffectRequest:
        """Consume one verified miss and recheck the receiver before retrying."""
        with self._lock:
            ticket = self._missing
            self._missing = None
            if ticket is None:
                raise ActivationError("Retry requires a verified missing lookup")

            ticket.verify(lookup_request)
            dispatch = self.dispatch
            dispatch._separate()

            with dispatch.store._connection(write=True) as db:
                envelope, tag, state, _ = dispatch._committed(db)
                self._check_lookup(ticket, envelope, tag, state)

                if dispatch.receiver.poll(envelope, tag) is not None:
                    raise ActivationError("Effect already recorded by receiver")

                envelope, tag, _, _ = dispatch._record(db, "UNKNOWN")

            return _request(dispatch.receiver, "deliver", envelope, tag)

    def acknowledge(self, response: object) -> dict[str, str | None]:
        """Accept only an actual stored receipt through dispatch reconciliation."""
        with self._lock:
            self._clear()
            receipt = _parse_response(response)
            if receipt is None:
                raise ActivationError("Acknowledgement requires a stored receipt")

            return self.dispatch.acknowledge(receipt)

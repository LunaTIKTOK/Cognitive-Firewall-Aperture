from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import threading
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol

TokenStatus = Literal["issued", "pending", "consumed", "expired", "revoked"]


@dataclass(frozen=True)
class GovernanceToken:
    token_id: str
    key_id: str
    agent_id: str
    intent: str
    tool_name: str
    policy_ids: list[str]
    payload_hash: str
    issued_at: str
    expires_at: str
    nonce: str
    signature: str


class UsedTokenStore(Protocol):
    """Replay/token lifecycle store interface.

    Production deployments should use a persistent shared implementation so
    token state is durable across restarts and horizontally scaled workers.
    """

    def get_status(self, token_id: str) -> TokenStatus | None:
        ...

    def set_issued(self, token: GovernanceToken) -> None:
        ...

    def mark_pending(self, token_id: str) -> bool:
        ...

    def mark_consumed(self, token_id: str) -> bool:
        ...

    def mark_revoked(self, token_id: str) -> bool:
        ...


class InMemoryUsedTokenStore:
    """Non-persistent token lifecycle store for local development and tests."""

    def __init__(self) -> None:
        self._status: dict[str, TokenStatus] = {}
        self._expiry: dict[str, str] = {}
        self._lock = threading.Lock()

    def _status_locked(self, token_id: str) -> TokenStatus | None:
        if token_id not in self._status:
            return None
        stored = self._status[token_id]
        current = _effective_token_status(stored, self._expiry.get(token_id))
        if current == "expired" and stored in ("issued", "pending"):
            self._status[token_id] = "expired"
        return current

    def get_status(self, token_id: str) -> TokenStatus | None:
        with self._lock:
            return self._status_locked(token_id)

    def set_issued(self, token: GovernanceToken) -> None:
        with self._lock:
            if token.token_id not in self._status:
                self._status[token.token_id] = "issued"
                self._expiry[token.token_id] = token.expires_at

    def _transition(self, token_id: str, target: TokenStatus) -> bool:
        with self._lock:
            current = self._status_locked(token_id)
            if current not in _TOKEN_PREDECESSORS[target]:
                return False
            self._status[token_id] = target
            return True

    def mark_pending(self, token_id: str) -> bool:
        return self._transition(token_id, "pending")

    def mark_consumed(self, token_id: str) -> bool:
        return self._transition(token_id, "consumed")

    def mark_revoked(self, token_id: str) -> bool:
        return self._transition(token_id, "revoked")


_TOKEN_PREDECESSORS: dict[TokenStatus, tuple[TokenStatus, ...]] = {
    "pending": ("issued",),
    "consumed": ("issued", "pending"),
    "revoked": ("issued", "pending"),
}


def _effective_token_status(status: object, expires_at: object) -> TokenStatus:
    """Preserve stored terminal states regardless of expiry metadata.

    Invalid active records and unknown statuses appear revoked without
    rewriting the record. Only valid active records can become expired.
    """
    if status == "consumed":
        return "consumed"
    if status == "revoked":
        return "revoked"
    if status == "expired":
        return "expired"
    if status not in ("issued", "pending") or not isinstance(expires_at, str):
        return "revoked"
    try:
        expiry = _parse_iso8601(expires_at)
    except (ValueError, OverflowError):
        return "revoked"
    if expiry <= datetime.now(timezone.utc):
        return "expired"
    return "issued" if status == "issued" else "pending"


class SQLiteUsedTokenStore:
    """Persistent lifecycle store shared through one authoritative SQLite file."""

    def __init__(self, path: str) -> None:
        self._path = path
        with closing(sqlite3.connect(self._path)) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS token_status (
                    token_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    def _update_status(
        self, conn: sqlite3.Connection, token_id: str, status: TokenStatus
    ) -> None:
        conn.execute(
            "UPDATE token_status SET status = ?, updated_at = ? WHERE token_id = ?",
            (status, self._now_iso(), token_id),
        )

    def _status_in_transaction(
        self, conn: sqlite3.Connection, token_id: str
    ) -> TokenStatus | None:
        row = conn.execute(
            "SELECT status, expires_at FROM token_status WHERE token_id = ?",
            (token_id,),
        ).fetchone()
        if row is None:
            return None
        stored, expires_at = row
        current = _effective_token_status(stored, expires_at)
        if current == "expired" and stored in ("issued", "pending"):
            self._update_status(conn, token_id, "expired")
        return current

    def get_status(self, token_id: str) -> TokenStatus | None:
        with closing(sqlite3.connect(self._path)) as conn, conn:
            # Reading can persist expiry, so reserve the writer before reading.
            conn.execute("BEGIN IMMEDIATE")
            return self._status_in_transaction(conn, token_id)

    def set_issued(self, token: GovernanceToken) -> None:
        with closing(sqlite3.connect(self._path)) as conn, conn:
            conn.execute(
                """
                INSERT INTO token_status(token_id, status, expires_at, updated_at)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(token_id) DO NOTHING
                """,
                (token.token_id, "issued", token.expires_at, self._now_iso()),
            )

    def _transition(self, token_id: str, target: TokenStatus) -> bool:
        with closing(sqlite3.connect(self._path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._status_in_transaction(conn, token_id)
            if current not in _TOKEN_PREDECESSORS[target]:
                return False
            self._update_status(conn, token_id, target)
            return True

    def mark_pending(self, token_id: str) -> bool:
        return self._transition(token_id, "pending")

    def mark_consumed(self, token_id: str) -> bool:
        return self._transition(token_id, "consumed")

    def mark_revoked(self, token_id: str) -> bool:
        return self._transition(token_id, "revoked")


def create_used_token_store_from_env() -> UsedTokenStore:
    backend = os.environ.get("TOKEN_STORE_BACKEND", "memory").lower()
    if backend == "sqlite":
        return SQLiteUsedTokenStore(os.environ.get("TOKEN_STORE_SQLITE_PATH", "token_store.db"))
    return InMemoryUsedTokenStore()


def compute_payload_hash(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _canonical_payload(token: GovernanceToken) -> str:
    payload = {
        "agent_id": token.agent_id,
        "expires_at": token.expires_at,
        "intent": token.intent,
        "issued_at": token.issued_at,
        "key_id": token.key_id,
        "nonce": token.nonce,
        "payload_hash": token.payload_hash,
        "policy_ids": list(token.policy_ids),
        "token_id": token.token_id,
        "tool_name": token.tool_name,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sign_token_payload(payload: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def build_token(
    *,
    key_id: str,
    agent_id: str,
    intent: str,
    tool_name: str,
    policy_ids: list[str],
    payload_hash: str,
    secret: str,
    ttl_seconds: int = 300,
    now: datetime | None = None,
) -> GovernanceToken:
    issued = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    expires = issued + timedelta(seconds=ttl_seconds)
    token = GovernanceToken(
        token_id=f"gtok_{uuid.uuid4().hex}",
        key_id=key_id,
        agent_id=agent_id,
        intent=intent,
        tool_name=tool_name,
        policy_ids=sorted(set(policy_ids)),
        payload_hash=payload_hash,
        issued_at=issued.isoformat(),
        expires_at=expires.isoformat(),
        nonce=uuid.uuid4().hex,
        signature="",
    )
    signature = sign_token_payload(_canonical_payload(token), secret)
    return GovernanceToken(**{**token.__dict__, "signature": signature})


def serialize_token(token: GovernanceToken) -> str:
    return json.dumps(token.__dict__, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def deserialize_token(token_str: str) -> GovernanceToken:
    data = json.loads(token_str)
    return GovernanceToken(
        token_id=str(data["token_id"]),
        key_id=str(data["key_id"]),
        agent_id=str(data["agent_id"]),
        intent=str(data["intent"]),
        tool_name=str(data["tool_name"]),
        policy_ids=[str(x) for x in data.get("policy_ids", [])],
        payload_hash=str(data["payload_hash"]),
        issued_at=str(data["issued_at"]),
        expires_at=str(data["expires_at"]),
        nonce=str(data["nonce"]),
        signature=str(data["signature"]),
    )


def _parse_iso8601(ts: str) -> datetime:
    parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp missing timezone")
    return parsed


def validate_token(
    token: GovernanceToken,
    secret: str,
    expected_agent_id: str,
    expected_tool_name: str,
    used_token_store: UsedTokenStore,
    *,
    expected_key_id: str,
    expected_payload_hash: str,
    expected_intent: str | None = None,
    expected_policy_ids: list[str] | None = None,
) -> bool:
    now = datetime.now(timezone.utc)
    issued = _parse_iso8601(token.issued_at)
    expires = _parse_iso8601(token.expires_at)

    if issued > now or expires <= now:
        return False
    if token.key_id != expected_key_id:
        return False
    if token.agent_id != expected_agent_id:
        return False
    if token.tool_name != expected_tool_name:
        return False
    if token.payload_hash != expected_payload_hash:
        return False

    status = used_token_store.get_status(token.token_id)
    if status in {"pending", "consumed", "expired", "revoked"}:
        return False

    if expected_intent is not None and token.intent != expected_intent:
        return False
    if expected_policy_ids is not None and sorted(set(token.policy_ids)) != sorted(set(expected_policy_ids)):
        return False

    expected_sig = sign_token_payload(_canonical_payload(token), secret)
    return hmac.compare_digest(expected_sig, token.signature)

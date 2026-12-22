import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from authority import GovernanceToken, InMemoryUsedTokenStore, SQLiteUsedTokenStore


NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


class FixedClock(datetime):
    current = NOW

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls.current.replace(tzinfo=None)
        return cls.current.astimezone(tz)


def make_token(token_id="synthetic", expires_at=None):
    return GovernanceToken(
        token_id=token_id,
        key_id="test-key-id",
        agent_id="test-agent",
        intent="test-intent",
        tool_name="test-tool",
        policy_ids=[],
        payload_hash="",
        issued_at=NOW.isoformat(),
        expires_at=(NOW + timedelta(minutes=5)).isoformat()
        if expires_at is None else expires_at,
        nonce="synthetic-nonce",
        signature="",
    )


class TokenStoreContractTests(unittest.TestCase):
    def setUp(self):
        FixedClock.current = NOW
        clock = patch("authority.datetime", FixedClock)
        clock.start()
        self.addCleanup(clock.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "tokens.db")
        self.memory = InMemoryUsedTokenStore()
        self.sqlite = SQLiteUsedTokenStore(self.path)
        self.stores = (self.memory, self.sqlite)

    def read_row(self, token_id):
        with closing(sqlite3.connect(self.path)) as conn:
            return conn.execute(
                "SELECT status, expires_at, updated_at FROM token_status WHERE token_id = ?",
                (token_id,),
            ).fetchone()

    def test_missing_token_is_unchanged(self):
        for store in self.stores:
            with self.subTest(store=type(store).__name__):
                self.assertIsNone(store.get_status("missing"))
                self.assertFalse(store.mark_pending("missing"))
                self.assertFalse(store.mark_consumed("missing"))
                self.assertFalse(store.mark_revoked("missing"))
                self.assertIsNone(store.get_status("missing"))

    def test_transition_matrix(self):
        expected = {
            "issued": {"pending", "consumed", "revoked"},
            "pending": {"consumed", "revoked"},
            "consumed": set(),
            "revoked": set(),
            "expired": set(),
        }
        for store in self.stores:
            for initial, allowed in expected.items():
                for target in ("pending", "consumed", "revoked"):
                    with self.subTest(store=type(store).__name__, initial=initial, target=target):
                        token_id = f"{initial}-{target}"
                        token = make_token(token_id)
                        if initial == "expired":
                            token = replace(token, expires_at=NOW.isoformat())
                        store.set_issued(token)
                        if initial in ("pending", "consumed", "revoked"):
                            self.assertTrue(getattr(store, f"mark_{initial}")(token_id))
                        self.assertEqual(store.get_status(token_id), initial)
                        result = getattr(store, f"mark_{target}")(token_id)
                        self.assertIs(result, target in allowed)
                        self.assertEqual(
                            store.get_status(token_id), target if target in allowed else initial
                        )

    def test_duplicate_issuance_preserves_every_state_and_original_expiry(self):
        for store in self.stores:
            for state in ("issued", "pending", "consumed", "revoked", "expired"):
                with self.subTest(store=type(store).__name__, state=state):
                    FixedClock.current = NOW
                    token = make_token(state)
                    store.set_issued(token)
                    if state == "expired":
                        FixedClock.current = NOW + timedelta(minutes=5)
                    elif state != "issued":
                        self.assertTrue(getattr(store, f"mark_{state}")(state))
                    self.assertEqual(store.get_status(state), state)
                    before = self.read_row(state) if store is self.sqlite else None
                    FixedClock.current += timedelta(seconds=1)
                    store.set_issued(token)
                    store.set_issued(replace(token, expires_at=(NOW + timedelta(days=1)).isoformat()))
                    self.assertEqual(store.get_status(state), state)
                    if store is self.sqlite:
                        self.assertEqual(self.read_row(state), before)
                    FixedClock.current = NOW + timedelta(minutes=6)
                    expected = "expired" if state in ("issued", "pending") else state
                    self.assertEqual(store.get_status(state), expected)

    def test_expiry_boundary_and_timezone_offsets(self):
        for store in self.stores:
            for index, expiry in enumerate(("2030-01-01T00:00:00Z", "2030-01-01T01:00:00+01:00")):
                with self.subTest(store=type(store).__name__, expiry=expiry):
                    token_id = f"boundary-{index}"
                    FixedClock.current = NOW - timedelta(microseconds=1)
                    store.set_issued(make_token(token_id, expiry))
                    self.assertEqual(store.get_status(token_id), "issued")
                    self.assertTrue(store.mark_pending(token_id))
                    FixedClock.current = NOW
                    self.assertEqual(store.get_status(token_id), "expired")
                    self.assertFalse(store.mark_consumed(token_id))
                    FixedClock.current = NOW - timedelta(seconds=1)
                    self.assertEqual(store.get_status(token_id), "expired")

    def test_transition_persists_expiry_without_prior_status_read(self):
        for store in self.stores:
            for initial in ("issued", "pending"):
                for target in ("pending", "consumed", "revoked"):
                    with self.subTest(store=type(store).__name__, initial=initial, target=target):
                        FixedClock.current = NOW
                        token_id = f"expiry-{initial}-{target}"
                        store.set_issued(make_token(token_id))
                        if initial == "pending":
                            self.assertTrue(store.mark_pending(token_id))
                        FixedClock.current = NOW + timedelta(minutes=5)
                        self.assertFalse(getattr(store, f"mark_{target}")(token_id))
                        FixedClock.current = NOW
                        self.assertEqual(store.get_status(token_id), "expired")
                        if store is self.sqlite:
                            self.assertEqual(self.read_row(token_id)[0], "expired")

    def test_terminal_states_survive_expiry_and_repeated_reads(self):
        for store in self.stores:
            for terminal in ("consumed", "revoked", "expired"):
                with self.subTest(store=type(store).__name__, terminal=terminal):
                    FixedClock.current = NOW
                    store.set_issued(make_token(terminal))
                    if terminal == "expired":
                        FixedClock.current += timedelta(minutes=5)
                    else:
                        self.assertTrue(getattr(store, f"mark_{terminal}")(terminal))
                    self.assertEqual(store.get_status(terminal), terminal)
                    before = self.read_row(terminal) if store is self.sqlite else None
                    FixedClock.current += timedelta(days=1)
                    self.assertEqual(store.get_status(terminal), terminal)
                    self.assertFalse(store.mark_pending(terminal))
                    self.assertFalse(store.mark_consumed(terminal))
                    self.assertFalse(store.mark_revoked(terminal))
                    self.assertEqual(store.get_status(terminal), terminal)
                    if store is self.sqlite:
                        self.assertEqual(self.read_row(terminal), before)

    def test_terminal_states_survive_malformed_expiry(self):
        for terminal in ("consumed", "revoked", "expired"):
            token_id = f"terminal-invalid-expiry-{terminal}"
            token = make_token(token_id, "invalid")
            self.memory.set_issued(token)
            self.memory._status[token_id] = terminal
            with closing(sqlite3.connect(self.path)) as conn, conn:
                conn.execute(
                    "INSERT INTO token_status(token_id, status, expires_at, updated_at) VALUES(?, ?, ?, ?)",
                    (token_id, terminal, token.expires_at, NOW.isoformat()),
                )
            before = self.read_row(token_id)
            FixedClock.current = NOW + timedelta(days=1)
            for store in self.stores:
                with self.subTest(store=type(store).__name__, terminal=terminal):
                    self.assertEqual(store.get_status(token_id), terminal)
                    self.assertFalse(store.mark_pending(token_id))
                    self.assertFalse(store.mark_consumed(token_id))
                    self.assertFalse(store.mark_revoked(token_id))
                    store.set_issued(make_token(token_id))
                    self.assertEqual(store.get_status(token_id), terminal)
            self.assertEqual(self.memory._status[token_id], terminal)
            self.assertEqual(self.memory._expiry[token_id], token.expires_at)
            self.assertEqual(self.read_row(token_id), before)

    def test_malformed_expiry_is_denied_without_rewriting_record(self):
        for store in self.stores:
            for index, expiry in enumerate(("", "invalid", "2030-01-02T00:00:00")):
                with self.subTest(store=type(store).__name__, expiry=expiry):
                    FixedClock.current = NOW
                    token_id = f"invalid-expiry-{index}"
                    store.set_issued(make_token(token_id, expiry))
                    before = self.read_row(token_id) if store is self.sqlite else None
                    FixedClock.current += timedelta(seconds=1)
                    self.assertEqual(store.get_status(token_id), "revoked")
                    self.assertFalse(store.mark_pending(token_id))
                    self.assertFalse(store.mark_consumed(token_id))
                    self.assertFalse(store.mark_revoked(token_id))
                    store.set_issued(make_token(token_id))
                    self.assertEqual(store.get_status(token_id), "revoked")
                    if store is self.sqlite:
                        self.assertEqual(before[:2], ("issued", expiry))
                        self.assertEqual(self.read_row(token_id), before)
                    else:
                        self.assertEqual(self.memory._status[token_id], "issued")
                        self.assertEqual(self.memory._expiry[token_id], expiry)

    def test_malformed_status_is_denied_and_preserved(self):
        for index, status in enumerate(("unknown", "", "ISSUED", b"invalid")):
            token_id = f"invalid-status-{index}"
            token = make_token(token_id)
            self.memory.set_issued(token)
            self.memory._status[token_id] = status
            with closing(sqlite3.connect(self.path)) as conn, conn:
                conn.execute(
                    "INSERT INTO token_status(token_id, status, expires_at, updated_at) VALUES(?, ?, ?, ?)",
                    (token_id, status, token.expires_at, NOW.isoformat()),
                )
            before = self.read_row(token_id)
            FixedClock.current = NOW + timedelta(seconds=1)
            for store in self.stores:
                with self.subTest(store=type(store).__name__, status=status):
                    self.assertEqual(store.get_status(token_id), "revoked")
                    self.assertFalse(store.mark_pending(token_id))
                    self.assertFalse(store.mark_consumed(token_id))
                    self.assertFalse(store.mark_revoked(token_id))
                    store.set_issued(token)
                    self.assertEqual(store.get_status(token_id), "revoked")
            self.assertEqual(self.memory._status[token_id], status)
            self.assertEqual(self.read_row(token_id), before)

    def test_separate_instances_share_durable_transitions(self):
        other = SQLiteUsedTokenStore(self.path)
        token = make_token()
        self.sqlite.set_issued(token)
        self.assertTrue(other.mark_pending(token.token_id))
        self.sqlite.set_issued(token)
        self.assertEqual(self.sqlite.get_status(token.token_id), "pending")
        self.assertTrue(self.sqlite.mark_consumed(token.token_id))
        self.assertFalse(other.mark_revoked(token.token_id))
        reopened = SQLiteUsedTokenStore(self.path)
        self.assertEqual(reopened.get_status(token.token_id), "consumed")

    def test_concurrent_transitions_have_one_legal_winner(self):
        other = SQLiteUsedTokenStore(self.path)
        for initial in ("issued", "pending"):
            pairs = [("consumed", "consumed"), ("consumed", "revoked"), ("revoked", "revoked")]
            if initial == "issued":
                pairs.append(("pending", "pending"))
            for left, right in pairs:
                with self.subTest(initial=initial, left=left, right=right):
                    token_id = f"race-{initial}-{left}-{right}"
                    self.sqlite.set_issued(make_token(token_id))
                    if initial == "pending":
                        self.assertTrue(self.sqlite.mark_pending(token_id))
                    barrier = threading.Barrier(2, timeout=10)

                    def transition(store, target):
                        barrier.wait()
                        return getattr(store, f"mark_{target}")(token_id)

                    with ThreadPoolExecutor(max_workers=2) as pool:
                        first = pool.submit(transition, self.sqlite, left)
                        second = pool.submit(transition, other, right)
                        results = (first.result(timeout=15), second.result(timeout=15))
                    self.assertEqual(sum(results), 1)
                    winner = left if results[0] else right
                    self.assertEqual(self.sqlite.get_status(token_id), winner)
                    self.assertEqual(other.get_status(token_id), winner)

    def test_sqlite_reserves_writer_before_lifecycle_reads(self):
        token = make_token()
        self.sqlite.set_issued(token)
        connect = sqlite3.connect
        statements = []

        def traced_connect(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn

        with patch("authority.sqlite3.connect", side_effect=traced_connect):
            for operation in (self.sqlite.get_status, self.sqlite.mark_pending,
                              self.sqlite.mark_consumed, self.sqlite.mark_revoked):
                with self.subTest(operation=operation.__name__):
                    statements.clear()
                    operation(token.token_id)
                    sql = [statement.strip().upper() for statement in statements]
                    begin = sql.index("BEGIN IMMEDIATE")
                    read = next(i for i, statement in enumerate(sql) if statement.startswith("SELECT"))
                    self.assertLess(begin, read)
                    self.assertEqual(sql[-1], "COMMIT")

    def test_sqlite_rolls_back_failed_transition_and_closes_connection(self):
        token = make_token()
        self.sqlite.set_issued(token)
        before = self.read_row(token.token_id)
        connect = sqlite3.connect
        connections = []

        def tracking_connect(*args, **kwargs):
            conn = connect(*args, **kwargs)
            connections.append(conn)
            return conn

        original_update = self.sqlite._update_status

        def fail_after_update(conn, token_id, status):
            original_update(conn, token_id, status)
            raise sqlite3.IntegrityError("synthetic transaction failure")

        with patch("authority.sqlite3.connect", side_effect=tracking_connect), patch.object(
            self.sqlite, "_update_status", side_effect=fail_after_update
        ):
            with self.assertRaises(sqlite3.IntegrityError):
                self.sqlite.mark_pending(token.token_id)
        self.assertTrue(connections)
        for conn in connections:
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")
        self.assertEqual(self.read_row(token.token_id), before)
        self.assertTrue(SQLiteUsedTokenStore(self.path).mark_pending(token.token_id))


if __name__ == "__main__":
    unittest.main()

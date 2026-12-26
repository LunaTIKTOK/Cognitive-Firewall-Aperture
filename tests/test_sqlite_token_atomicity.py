"""Regression for atomic lifecycle transitions across independent SQLite stores."""
from __future__ import annotations

import gc
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import authority


class SQLiteTokenAtomicityTests(unittest.TestCase):
    def _compete(self, first: str, second: str, expected: set[str]) -> None:
        """Force the legacy post-read interleaving only without a transaction."""
        start = threading.Barrier(2)
        after_read = threading.Barrier(2)
        current = threading.local()
        connect = authority.sqlite3.connect

        def tracked_connect(*args, **kwargs):
            connection = connect(*args, **kwargs)
            current.connection = connection
            return connection

        class ObservedStore(authority.SQLiteUsedTokenStore):
            def _normalize_status(self, status: str, expires_at: str):
                result = super()._normalize_status(status, expires_at)
                if not current.connection.in_transaction:
                    after_read.wait(timeout=5)
                return result

        with TemporaryDirectory(prefix="cfa_atomicity_") as directory:
            path = str(Path(directory) / "tokens.sqlite")
            stores = (ObservedStore(path), ObservedStore(path))
            token = authority.build_token(
                key_id="synthetic",
                agent_id="fixture",
                intent="fixture",
                tool_name="none",
                policy_ids=[],
                payload_hash=authority.compute_payload_hash({}),
                secret="synthetic-test-only",
            )
            stores[0].set_issued(token)

            def transition(store, method):
                start.wait(timeout=5)
                try:
                    return getattr(store, method)(token.token_id)
                finally:
                    connection = getattr(current, "connection", None)
                    if connection is not None:
                        connection.close()
                        del current.connection

            with patch.object(authority.sqlite3, "connect", tracked_connect):
                with ThreadPoolExecutor(max_workers=2) as executor:
                    futures = (
                        executor.submit(transition, stores[0], first),
                        executor.submit(transition, stores[1], second),
                    )
                    results = [future.result(timeout=12) for future in futures]

            status = authority.SQLiteUsedTokenStore(path).get_status(token.token_id)
            # The historical implementation did not close all connections.
            gc.collect()
        self.assertEqual(sorted(results), [False, True])
        self.assertIn(status, expected)

    def test_single_pending_claim(self):
        for attempt in range(10):
            with self.subTest(attempt=attempt):
                self._compete("mark_pending", "mark_pending", {"pending"})

    def test_single_terminal_transition(self):
        for attempt in range(10):
            with self.subTest(attempt=attempt):
                self._compete("mark_consumed", "mark_revoked", {"consumed", "revoked"})


if __name__ == "__main__":
    unittest.main()

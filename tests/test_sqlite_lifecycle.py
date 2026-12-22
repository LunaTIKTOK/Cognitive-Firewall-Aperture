import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from authority import SQLiteUsedTokenStore
from gate import SQLiteGovernanceStateStore
from mcp_executor import SQLitePaymentGate


class SQLiteLifecycleTests(unittest.TestCase):
    def test_connections_close_after_success_and_failure(self):
        connect = sqlite3.connect
        connections = []

        def tracking_connect(*args, **kwargs):
            conn = connect(*args, **kwargs)
            connections.append(conn)
            return conn

        def assert_closed():
            self.assertTrue(connections)
            for conn in connections:
                with self.assertRaises(sqlite3.ProgrammingError):
                    conn.execute("SELECT 1")
            connections.clear()

        with tempfile.TemporaryDirectory() as tmp:
            with patch("sqlite3.connect", side_effect=tracking_connect):
                tokens = SQLiteUsedTokenStore(str(Path(tmp) / "tokens.db"))
                states = SQLiteGovernanceStateStore(str(Path(tmp) / "states.db"))
                payments = SQLitePaymentGate(str(Path(tmp) / "payments.db"))
                assert_closed()

                self.assertIsNone(tokens.get_status("missing"))
                self.assertFalse(tokens.mark_pending("missing"))
                states.set_agent_state("agent", "READ_ONLY")
                self.assertEqual(states.get_agent_state("agent"), "READ_ONLY")
                payments.seed_balance("agent", 10.0)
                self.assertTrue(payments.lock_bond("agent", 7.0))
                self.assertFalse(payments.lock_bond("agent", 7.0))
                assert_closed()

                with self.assertRaises(sqlite3.IntegrityError):
                    states.set_agent_state("agent", None)  # type: ignore[arg-type]
                assert_closed()
                self.assertEqual(states.get_agent_state("agent"), "READ_ONLY")
                assert_closed()

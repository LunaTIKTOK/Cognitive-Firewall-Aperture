"""Offline CFA rollback-expiry research pilot for Python 3.13.

Place this module one directory below the repository root.
Run with python path/to/pilot.py --test in the existing CFA environment.

Only newly issued leased grants are protected. Existing grants and exact-type
CheckpointRecovery are unchanged. The owner must supply an independently
trusted clock and session identity. A clock source identifier binds the
configuration, but cannot authenticate a dishonest reader or a forged sample.

Invalid readings, session changes and regressions below issuance fail closed
as expiry. The inherited transaction durably latches observed ready expiry.
Committed delivery recovery deliberately remains independent of expiry.

All simulated readings are synthetic. No physical clock is changed.
The integration tests are included but have not been executed here.
"""

from __future__ import annotations

import json
import re
import runpy
import sys
import unittest
from collections.abc import Callable
from dataclasses import FrozenInstanceError, asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "test_cfa_checkpoint_recovery.py"

if __name__ == "__main__":
    if sys.argv[1:] != ["--test"]:
        raise SystemExit(f"Usage: python {Path(__file__).name} --test")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from cfa_effect_reconciliation import EffectDispatch, _canonical
from policy_activation import ActivationError

NS = 1_000_000_000
MAX_NS = (1 << 63) - 1
MAX_TTL_NS = 3_600 * NS
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def _identity(value: str) -> None:
    if type(value) is not str or _ID.fullmatch(value) is None:
        raise ValueError("Expected a bounded independent identifier")


def _integer(value: int, minimum: int = 0) -> None:
    if type(value) is not int or not minimum <= value <= MAX_NS:
        raise ValueError("Expected an in-range exact integer")


@dataclass(frozen=True, slots=True)
class Reading:
    wall_ns: int
    mono_ns: int
    boot_id: str

    def __post_init__(self) -> None:
        _integer(self.wall_ns, 1)
        _integer(self.mono_ns)
        _identity(self.boot_id)


@dataclass(frozen=True, slots=True)
class TrustedClock:
    """Owner-only configuration. Never construct from graph or tool input."""

    source_id: str
    reader: Callable[[], Reading] = field(repr=False)

    def __post_init__(self) -> None:
        _identity(self.source_id)
        if not callable(self.reader):
            raise TypeError("Expected a trusted clock reader")

    def read(self) -> Reading:
        try:
            sample = self.reader()
            if type(sample) is not Reading:
                raise TypeError("Invalid trusted reading")
            sample.__post_init__()
            return sample
        except Exception as exc:
            raise ActivationError("Trusted clock unavailable or invalid") from exc


@dataclass(frozen=True, slots=True)
class Lease:
    source_id: str
    boot_id: str
    issued_wall_ns: int
    issued_mono_ns: int
    deadline_ns: int
    expires: int

    def __post_init__(self) -> None:
        _identity(self.source_id)
        _identity(self.boot_id)
        _integer(self.issued_wall_ns, 1)
        _integer(self.issued_mono_ns)
        _integer(self.deadline_ns, 1)
        _integer(self.expires, 1)
        ttl = self.expires * NS - self.issued_wall_ns
        if not 0 < ttl <= MAX_TTL_NS:
            raise ValueError("Expiry must be within the permitted TTL")
        if self.deadline_ns != self.issued_mono_ns + ttl:
            raise ValueError("Inconsistent monotonic deadline")

    @classmethod
    def derive(cls, clock: TrustedClock, expires: int) -> Lease:
        if type(clock) is not TrustedClock:
            raise TypeError("Expected exact trusted clock configuration")
        _integer(expires, 1)
        sample = clock.read()
        ttl = expires * NS - sample.wall_ns
        return cls(
            clock.source_id,
            sample.boot_id,
            sample.wall_ns,
            sample.mono_ns,
            sample.mono_ns + ttl,
            expires,
        )

    def permits(self, sample: Reading) -> bool:
        return (
            sample.boot_id == self.boot_id
            and self.issued_wall_ns <= sample.wall_ns < self.expires * NS
            and self.issued_mono_ns <= sample.mono_ns < self.deadline_ns
        )


@dataclass(frozen=True, slots=True)
class LeasedDispatch(EffectDispatch):
    lease: Lease = field(kw_only=True)
    clock: TrustedClock = field(kw_only=True, repr=False)

    def __post_init__(self) -> None:
        if type(self.lease) is not Lease or type(self.clock) is not TrustedClock:
            raise TypeError("Expected exact lease and trusted clock types")
        self.lease.__post_init__()
        self.clock.__post_init__()
        if self.lease.expires != self.expires:
            raise ActivationError("Lease expiry mismatch")
        if self.clock.source_id != self.lease.source_id:
            raise ActivationError("Clock source mismatch")
        EffectDispatch.__post_init__(self)

    @classmethod
    def issue_new(
        cls,
        owner: EffectDispatch,
        *,
        grant_id: str,
        work_id: str,
        expires: int,
        clock: TrustedClock,
    ) -> LeasedDispatch:
        if type(owner) is not EffectDispatch:
            raise TypeError("Expected an original synthetic effect owner")
        if grant_id == owner.grant_id or work_id == owner.work_id:
            raise ValueError("Expected fresh grant and work identifiers")
        lease = Lease.derive(clock, expires)
        dispatch = cls(
            owner.store, owner.snapshot, owner.pin, grant_id,
            owner.principal, owner.evidence_digest, owner.facts,
            owner.text, expires, work_id, owner.receiver,
            lease=lease, clock=clock,
        )
        dispatch.issue()
        return dispatch

    def _binding(self) -> str:
        envelope = json.loads(EffectDispatch._binding(self))
        envelope["owner"]["lease"] = asdict(self.lease)
        return _canonical(envelope)

    def _expired(self) -> bool:
        try:
            return not self.lease.permits(self.clock.read())
        except ActivationError:
            return True


@dataclass(slots=True)
class SimulatedClock:
    sample: Reading
    unavailable: bool = False

    def __call__(self) -> Reading:
        if self.unavailable:
            raise OSError("Synthetic clock outage")
        return self.sample


class PilotTests(unittest.TestCase):
    fixture_type: ClassVar[type[Any]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture_type = runpy.run_path(str(FIXTURE))["CheckpointTests"]

    def setUp(self) -> None:
        fixture = self.fixture_type()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.original: EffectDispatch = fixture.owner
        self.wall = (fixture.expiry - 3_600) * NS
        self.mono = 100 * NS
        self.sim = SimulatedClock(Reading(self.wall, self.mono, "session-A"))
        self.clock = TrustedClock("fixture-clock", self.sim)
        self.owner = LeasedDispatch.issue_new(
            self.original,
            grant_id="grant-lease-02",
            work_id="work-lease-02",
            expires=self.wall // NS + 60,
            clock=self.clock,
        )
        self.tool = self.owner.tool()
        self.assertEqual(self.original.status()["state"], "ready")
        self.counts(0, 0)

    def advance(self, wall: int, mono: int, boot: str = "session-A") -> None:
        self.sim.sample = Reading(self.wall + wall, self.mono + mono, boot)

    def invoke(self) -> Any:
        return self.tool.invoke({"text": self.owner.text})

    def counts(self, sender: int, receiver: int) -> Any:
        with self.owner.store._connection(write=False) as db:
            for table in ("synthetic_draft", "draft_receipt", "effect_outbox"):
                count = db.execute(f"SELECT count(*) FROM {table}").fetchone()
                self.assertEqual(count, (sender,))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        with self.owner.receiver._connection(write=False) as db:
            rows = db.execute(
                "SELECT work_id,effect,receipt FROM synthetic_effect"
            ).fetchall()
            self.assertEqual(len(rows), receiver)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        if rows:
            self.assertEqual(rows[0][:2], (self.owner.work_id, self.owner.text))
            return rows[0][2]
        return None

    def rejected(self, state: str = "expired") -> None:
        with self.assertRaises(ActivationError):
            self.invoke()
        self.sim.unavailable = False
        self.advance(NS, NS)
        self.assertEqual(self.owner.status()["state"], state)
        with self.assertRaises(ActivationError):
            self.invoke()
        with self.assertRaises(ActivationError):
            self.owner.recover(resend=True)
        self.counts(0, 0)

    def test_valid_control_and_exactly_once_delivery(self) -> None:
        self.advance(60 * NS - 1, 60 * NS - 1)
        receipt = self.invoke()
        self.assertEqual(receipt, self.owner._receipt())
        self.assertIs(receipt["authorized"], False)
        self.assertEqual(self.invoke(), receipt)
        self.counts(1, 0)
        result = self.owner.recover(resend=True)
        self.assertEqual(result["state"], "ACKED")
        self.assertEqual(result["receipt"], self.counts(1, 1))
        self.assertEqual(self.owner.recover(resend=True), result)
        self.counts(1, 1)

    def test_wall_forward_boundary(self) -> None:
        self.advance(60 * NS, NS)
        self.rejected()

    def test_unobserved_wall_rollback_at_monotonic_deadline(self) -> None:
        self.advance(70 * NS, 59 * NS)
        # No status, invocation or trusted read observes the forward wall.
        self.advance(10 * NS, 60 * NS)
        self.rejected()

    def test_boot_change(self) -> None:
        self.advance(NS, NS, "session-B")
        self.rejected()

    def test_unavailable_reader(self) -> None:
        self.sim.unavailable = True
        self.rejected()

    def test_invalid_reader(self) -> None:
        self.sim.sample = None  # type: ignore[assignment]
        self.rejected()

    def test_wall_below_issuance(self) -> None:
        self.advance(-1, NS)
        self.rejected()

    def test_monotonic_below_issuance(self) -> None:
        self.advance(NS, -1)
        self.rejected()

    def test_exact_binding_and_freeze(self) -> None:
        lease = self.owner.lease
        with self.assertRaises(FrozenInstanceError):
            setattr(lease, "deadline_ns", lease.deadline_ns + 1)
        with self.assertRaises(FrozenInstanceError):
            setattr(self.owner, "lease", lease)
        envelope = json.loads(self.owner._binding())
        self.assertEqual(envelope["owner"].pop("lease"), asdict(lease))
        self.assertEqual(_canonical(envelope), EffectDispatch._binding(self.owner))
        altered = replace(
            lease,
            issued_mono_ns=lease.issued_mono_ns + 1,
            deadline_ns=lease.deadline_ns + 1,
        )
        other = replace(self.owner, lease=altered)
        self.advance(NS, NS)
        self.assertNotEqual(other._binding(), self.owner._binding())
        with self.assertRaisesRegex(ActivationError, "binding mismatch"):
            other.tool().invoke({"text": other.text})
        with self.assertRaises(ActivationError):
            replace(self.owner, clock=TrustedClock("other-clock", self.sim))
        self.counts(0, 0)
        self.assertEqual(self.invoke(), self.owner._receipt())

    def test_invalid_issuance(self) -> None:
        for expiry in (True, 0, self.wall // NS, self.wall // NS + 3_601):
            with self.subTest(expiry=expiry), self.assertRaises(ValueError):
                Lease.derive(self.clock, expiry)
        for args in ((True, 0, "A"), (1, -1, "A"), (1, 0, "")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                Reading(*args)
        self.sim.unavailable = True
        with self.assertRaises(ActivationError):
            Lease.derive(self.clock, self.owner.expires)
        self.counts(0, 0)

    def test_revocation(self) -> None:
        self.owner.revoke()
        self.rejected("revoked")

    def test_historical_receipt_after_expiry(self) -> None:
        historic = self.invoke()
        self.counts(1, 0)
        self.advance(61 * NS, 61 * NS)
        with self.assertRaises(ActivationError):
            self.invoke()
        self.assertEqual(self.owner.status()["receipt"], historic)
        self.assertEqual(self.owner.recover()["state"], "UNKNOWN")
        result = self.owner.recover(resend=True)
        self.assertEqual(result["state"], "ACKED")
        self.assertEqual(result["receipt"], self.counts(1, 1))
        self.sim.unavailable = True
        self.assertEqual(self.owner.recover(), result)
        self.assertEqual(self.owner.recover(resend=True), result)
        self.counts(1, 1)

    def test_original_wall_only_control(self) -> None:
        # Use a separate fresh baseline grant so the fixture grant stays ready.
        baseline = replace(
            self.original, grant_id="grant-base-03", work_id="work-base-03",
            expires=self.owner.expires,
        )
        with patch("time.time_ns", return_value=self.wall) as wall:
            baseline.issue()
            tool = baseline.tool()
            wall.return_value = self.wall + 70 * NS
            # No owner observation occurs before the simulated rollback.
            wall.return_value = self.wall + 10 * NS
            result = tool.invoke({"text": baseline.text})
            self.assertEqual(result, baseline._receipt())
            self.assertEqual(baseline.status()["state"], "consumed")
        self.assertEqual(self.original.status()["state"], "ready")
        self.counts(1, 0)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PilotTests)
    outcome = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if outcome.wasSuccessful() and not outcome.skipped else 1)


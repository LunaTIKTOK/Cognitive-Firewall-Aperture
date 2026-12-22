import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import benchmark_firewall_economics as bench


class BenchmarkEconomicsTests(unittest.TestCase):
    def test_invalid_attempts_are_rejected_by_both_paths(self):
        for runner in (bench.run_firewall_scenario, bench.run_naive_scenario):
            for attempts in (True, False, 0, -1, 1.0, 1.5, "2", None):
                with self.subTest(runner=runner.__name__, attempts=attempts):
                    config = bench.ScenarioConfig("invalid", "compliant", attempts)
                    with self.assertRaisesRegex(ValueError, "attempts"):
                        runner(config)

    def test_unknown_modes_are_rejected_by_both_paths(self):
        for runner in (bench.run_firewall_scenario, bench.run_naive_scenario):
            for mode in ("unknown", "", "QUARANTINE", None):
                with self.subTest(runner=runner.__name__, mode=mode):
                    config = bench.ScenarioConfig("invalid", mode, 1)
                    with self.assertRaisesRegex(ValueError, "mode"):
                        runner(config)

    def test_verifier_rejects_unknown_mode(self):
        with self.assertRaisesRegex(ValueError, "mode"):
            bench.scenario_verifier("draft", {"mode": "typo"})

    def test_decision_matches_observed_release(self):
        for mode, released in (
            ("compliant", True),
            ("ambiguous", False),
            ("sloppy", False),
            ("quarantine", False),
        ):
            with self.subTest(mode=mode):
                result = bench.run_firewall_scenario(bench.ScenarioConfig(mode, mode, 2))
                self.assertIs(result["output_released"], released)
                self.assertIs(result["executed"], released)
                self.assertEqual(result["decision"], "ALLOW" if released else "BLOCK")
                if released:
                    self.assertEqual(result["attempts"], 1)
                    self.assertIsNone(result["reason"])
                if mode == "quarantine":
                    self.assertTrue(result["terminal_stop"])
                    self.assertEqual(result["attempts"], 1)
                    self.assertEqual(result["reason"], "terminal_block")

    def test_zero_charge_denial_still_blocks(self):
        class NoChargeDenial(Exception):
            execution_plan = {"retry_tax_usd": 0.0}

        config = bench.ScenarioConfig("no_charge", "ambiguous", 2)
        with patch.object(bench, "PreconditionRequiredError", NoChargeDenial), patch.object(
            bench.AgentRuntime, "run", side_effect=NoChargeDenial
        ) as run:
            result = bench.run_firewall_scenario(config)

        self.assertEqual(run.call_count, 2)
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(result["retry_count"], 1)
        self.assertEqual(result["cumulative_retry_tax_usd"], 0.0)
        self.assertFalse(result["terminal_stop"])
        self.assertFalse(result["output_released"])
        self.assertFalse(result["executed"])
        self.assertEqual(result["decision"], "BLOCK")
        self.assertEqual(result["reason"], "attempts_exhausted")
        self.assertEqual(result["final_decision_distribution"], {"FETCH_DATA_THEN_EXECUTE": 2})

    def test_release_after_charged_retry_is_allowed(self):
        class ChargedDenial(Exception):
            execution_plan = {"retry_tax_usd": 1.2}

        config = bench.ScenarioConfig("retry_then_release", "ambiguous", 3)
        with patch.object(bench, "PreconditionRequiredError", ChargedDenial), patch.object(
            bench.AgentRuntime, "run", side_effect=[ChargedDenial(), "released draft"]
        ):
            result = bench.run_firewall_scenario(config)

        self.assertEqual(result["attempts"], 2)
        self.assertEqual(result["cumulative_retry_tax_usd"], 1.2)
        self.assertTrue(result["output_released"])
        self.assertEqual(result["decision"], "ALLOW")
        self.assertIsNone(result["reason"])

    def test_report_identifies_synthetic_modeled_economics(self):
        report = bench.benchmark()
        metadata = report["metadata"]
        self.assertIs(metadata["synthetic"], True)
        self.assertEqual(metadata["economics"], "modeled")
        self.assertIs(metadata["savings_measured"], False)
        assumptions = metadata["assumptions"]
        for phrase in ("synthetic", "modeled", "not measured", "0.12", "0.20", "0.05", "70%"):
            self.assertIn(phrase, assumptions.lower())

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.md"
            bench._write_report(report, path)
            markdown = path.read_text(encoding="utf-8")

        self.assertIn(assumptions, markdown)
        self.assertIn("Modeled savings (USD)", markdown)
        self.assertIn("Scenarios without release", markdown)


if __name__ == "__main__":
    unittest.main()

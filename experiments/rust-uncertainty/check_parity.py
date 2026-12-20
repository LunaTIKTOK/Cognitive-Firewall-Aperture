"""Exercise the actual Python advisory evaluator on the Rust fixture matrix."""

from itertools import product
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from uncertainty_governance import Assumption, AssumptionMap, AssumptionStatus, evaluate_uncertainty


def main():
    scores = (0.0, 0.449, 0.45, 0.499, 0.50, 0.599, 0.60, 0.749, 0.75, 1.0)
    caps = (0.0, 0.2, 0.75, 1.0, 1.75, 2.0, 5.0, 100.0)
    with TemporaryDirectory() as d:
        binary = Path(d) / "parity"
        subprocess.run(["rustc", "--edition=2021", HERE / "parity.rs", "-o", binary], check=True)
        actual = subprocess.check_output([binary], text=True).splitlines()
    cases = list(product(scores, caps, (False, True)))
    for (score, cap, critical_ok), result in zip(cases, actual, strict=True):
        status = AssumptionStatus.OBSERVABLE if critical_ok else AssumptionStatus.SPECULATIVE
        assumptions = [Assumption("fixture", status, score, ["sample"], "refresh", True)]
        expected = evaluate_uncertainty(AssumptionMap("fixture", assumptions, "DEMO", score, cap, ["refresh"]))
        verdict, value = result.split()
        assert (verdict, float(value)) == (expected["decision"], expected["max_allocation_pct"]), (
            score, cap, critical_ok, result, expected
        )
    print(f"Matched {len(cases)} allocation cases.")


if __name__ == "__main__":
    main()

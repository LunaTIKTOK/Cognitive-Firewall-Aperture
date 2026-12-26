# Retained lost-response recovery

A local, synthetic LangGraph experiment: commit one receiver effect and its completion record, then lose the response. Restart the caller, retry the operation and recover the original result. Repeat the checks after a real retention interval.

This is an independent implementation informed by the functional questions in the [lost-response test contract](https://github.com/zambodotdev/lost-response-test-contract/blob/70688b4f780378722c0365d9406fe102a2aa9d2a/CONTRACT.md), discussed in [MCP issue #3394](https://github.com/modelcontextprotocol/modelcontextprotocol/issues/3394). No third-party harness code is included; this is not an official or jointly operated conformance run.

## Observed run

The exact experiment source (SHA-256 `2a2c29230ad0f27ee6a24fc7fc09550bcf157d729ba6db54a92459d25b690d5e`) used Python 3.13.14, LangGraph 1.3.6, checkpoint-sqlite 3.2.0 and the installed CFA Python package from base commit `d03f76386c88619eb2e0df32742fd07b7d9a3833`. Eleven deliberately malformed scorer controls and a positive control passed.

| Observation | Result |
| --- | --- |
| Initial commit observed (UTC) | 2026-12-25 05:11:32.260495 |
| Delayed restart began (UTC) | 2026-12-26 08:01:05.158396 |
| Actual elapsed interval | 26 h 49 m 32.897901 s |
| Original worker | Exit 73, no response; sender ACKED |
| Exact retries and key-only lookups | Four successful ACKED replies, immediate and delayed |
| Changed-text retries | Two explicit BINDING_MISMATCH replies |
| Independent receiver snapshots | 16 of 16: one identical synthetic effect |
| Receiver count after delayed retries | 1 |
| Recovery receipt SHA-256 | `3bc989ccc1462a4e91e979ef9e843c20c4aabda65c55000d4d64e4583fdf1f47` |

A separate read-only review recomputed receipt hashes from all 16 recorded receiver snapshots, verified the same work ID and text throughout, and checked the worker exit/output statuses. All matched the original receipt. The scorer reported PASS for A1, A2, A3, A4, A5, A5 recovery and A5 retry protection. There was no clock acceleration or repeat of the delayed run.

## Reproduce

Use a disposable local environment with Python 3.13 and this branch's pinned dependencies installed. See the root `pyproject.toml`. Run the experiment from the checkout with an absolute, **new** synthetic root in an existing parent directory. The root must not contain an existing database or data.

```sh
python -m pip install .
python -B experiments/lost_response_contract_lab.py --self-test
python -B experiments/lost_response_contract_lab.py --plant --root /absolute/new-synthetic-root
python -B experiments/lost_response_contract_lab.py --score --root /absolute/new-synthetic-root
# Wait at least 24 actual hours from the observed commit in plant/commit.json.
# Run the delayed command only once; do not repeat a partial run.
python -B experiments/lost_response_contract_lab.py --delayed --root /absolute/new-synthetic-root
python -B experiments/lost_response_contract_lab.py --score --root /absolute/new-synthetic-root
```

For Windows, use a new absolute drive path. If dependencies are installed into separate owner-selected local import directories instead of the interpreter environment, supply those directories via PYTHONPATH; the experiment passes them explicitly to isolated workers. Use only synthetic fixtures. The script's built-in policy and receiver keys are public test constants, not credentials.

## Boundaries

- Loss is simulated **after** the native graph and sender/receiver completion are acknowledged, not during execution. The worker exits before printing its result. This does not test the persistence gap between effect and completion or arbitrary power loss.
- The harness enforces fixed principal, operation identity and changed-payload rejection before native CFA invocation. Its lookup reconstructs a fixed owner fixture; not a proof of general native lookup or authentication.
- Separate local interpreters and SQLite files, not independently administered hosts, actual MCP wire transport or an outside operator. Host UTC is trusted; the test is before the three-day grant expiry.
- The local scorer's count-only checks in lookup and mismatch, named-status acceptance, and non-strict cross-step timestamp checks are weaker than the stronger same-record invariant observed in this run. Local unsigned evidence is editable; do not treat the scoreboard as a tamper-evident certificate. Strengthen those checks before extending the claim.
- No production, financial, network-listener or actual tool effects. No production deployment or official conformance claim.

Keep the distinction between a committed effect, a returned response and the proof that a retry did not repeat the effect. The next experiment should exercise that boundary over actual MCP stdio with a fresh synthetic fixture.

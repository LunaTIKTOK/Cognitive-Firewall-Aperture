# Cognitive Firewall Aperture

Earlier prototype for checking policy before an agent action. Start with the [threat model](docs/threat_model.md), [architecture](docs/architecture.md), or [demo outputs](docs/demo_outputs.md). This repo is not a production security control.

The graph examples and utility are in `claim_graph.py`; `python -B demo_domain_mismatch.py` runs a local fixture.

For a smaller, runnable example of approval and recovery, see the [CF-KYA Refund Sandbox](https://github.com/LunaTIKTOK/cf-kya-refund-sandbox).

**[Dynamic Key Broker](https://github.com/LunaTIKTOK/Cognitive-Firewall-Aperture/tree/dynamic-key-broker-pilot/experiments/dynamic-key-broker)** — Synthetic AES-GCM encryption, one-use decrypt permits, revocation, rotation, and bounded per-key usage. 39 local tests passed; no production key management or authentication integration.

[Previous README and examples](https://github.com/LunaTIKTOK/Cognitive-Firewall-Aperture/commits/main/README.md)

## Verification policy refactor

The final advisory decision is isolated in [`verification_policy.py`](verification_policy.py). The verifier reports an explicit `final_verdict`, distinct from legacy research estimates; only the final advisory fields should inform middleware decisions. Neither is proof of truth or execution authority. The numeric expected-value contract rejects nonfinite inputs and invalid confidence.

Reproduction: `python -B -m pytest -q tests/test_verify_reliability.py tests/test_claim_graph.py tests/test_verify_contract.py tests/test_verification_policy.py tests/test_firewall_middleware.py`.

Windows Python 3.13: 49 targeted tests and 88 subtests passed. Full suite: 116 passed; three pre-existing SQLite file-handle cleanup failures remain. No new full-suite failures, production security claim or Rust/Rattle verification claim.

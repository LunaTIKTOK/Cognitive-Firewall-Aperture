# Cognitive Firewall Aperture

Earlier prototype for checking policy before an agent action. Start with the [threat model](docs/threat_model.md), [architecture](docs/architecture.md), or [demo outputs](docs/demo_outputs.md). This repo is not a production security control.

The graph examples and utility are in `claim_graph.py`; `python -B demo_domain_mismatch.py` runs a local fixture.

For a smaller, runnable example of approval and recovery, see the [CF-KYA Refund Sandbox](https://github.com/PetitLapinLabs/cf-kya-refund-sandbox).

**[Dynamic Key Broker](https://github.com/PetitLapinLabs/Cognitive-Firewall-Aperture/tree/dynamic-key-broker-pilot/experiments/dynamic-key-broker)** — Synthetic AES-GCM encryption, one-use decrypt permits, revocation, rotation, and bounded per-key usage. 39 local tests passed; no production key management or authentication integration.

[Previous README and examples](https://github.com/PetitLapinLabs/Cognitive-Firewall-Aperture/commits/main/README.md)

## Verification policy refactor

The final advisory decision is isolated in [`verification_policy.py`](verification_policy.py). The verifier reports an explicit `final_verdict`, distinct from legacy research estimates; only the final advisory fields should inform middleware decisions. Neither is proof of truth or execution authority. The numeric expected-value contract rejects nonfinite inputs and invalid confidence.

Reproduction: `python -B -m pytest -q tests/test_verify_reliability.py tests/test_claim_graph.py tests/test_verify_contract.py tests/test_verification_policy.py tests/test_firewall_middleware.py`.

Windows Python 3.13: all 122 pytest tests and 102 subtests passed; unittest also passed all 122 tests. The three pre-existing SQLite connection cleanup failures are fixed across the token, governance and payment stores. The synthetic GitHub workflow tests the real gate's expected denial without granting release authority. No production security or Rust/Rattle verification claim.

## Token lifecycle contract

The in-memory and SQLite stores in [`authority.py`](authority.py) share a transition table and preserve terminal states and original expiry. SQLite uses a writer transaction before lifecycle reads, with rollback and connection cleanup. The model is one authoritative SQLite file, not distributed or external-action atomicity; writer contention can still raise an operational error.

`python -B -m pytest -q tests/test_token_store_contract.py` reproduces the 13 focused tests (95 subtests). The complete Windows Python 3.13 suite passed 135 pytest tests and 197 subtests; unittest passed all 135, and the synthetic CI gate smoke test passed. No changes to signing format or runtime authority.

## Scalable policy snapshots

[Versioned policy engine](docs/scalable_policy.md) — Opt-in immutable, indexed policy snapshots. 165 tests and 1,876 subtests pass; 1,568 identical decisions with zero per-request policy file reads. Local benchmark, not production authorization.

[Authenticated policy activation](docs/policy_activation.md) - Monotonic exact-head pins, crash recovery, competing writer rejection and revision-bound advisory receipts. 29 activation tests, 194 full-suite tests and 1,885 subtests passed. Local four-worker benchmark: 512 exact-parity decisions; not deployment or execution authority.

[LangChain advisory policy tool](docs/langchain_policy_tool.md) - Real SDK ToolCall envelopes, strict owner-bound policy/facts, request-bound advisory receipts, restart and concurrent activation checks. 208 tests and 2,152 subtests passed. 512 local native tool calls with exact receipt parity; no execution authority.

[Atomic synthetic draft dispatch](docs/atomic_dispatch.md) - Real LangGraph ToolNode, exact owner-bound local grants, policy-head serialization, revocation, replay and abrupt process interruption recovery. 228 tests and 2,219 subtests passed; 64 native calls produced exactly 32 local effects. Synthetic same-database effects only, not production authorization.

[Cross-process effect reconciliation](docs/effect_reconciliation.md) - Atomic grant-bound enqueue, stable work identity, separate durable receiver, authenticated receipt membership and explicit UNKNOWN recovery after response loss. 249 tests and 2,219 subtests passed; 64 recovery calls produced 32 synthetic effects across two databases. No external exactly-once or real authority claim.

[Native durable checkpoint recovery](docs/checkpoint_recovery.md) - Real LangGraph SqliteSaver, same-thread process restart, independent receipt reconciliation, explicit uncertain retry and wrong-thread migration guard. Native baseline duplicated a synthetic effect; CFA retained one. 271 tests and 2,219 subtests passed. Local research only, not an upstream release or real authorization.

## Developer installation (research alpha)

[Install and run the namespaced CFA package](docs/developer_install.md). The wheel installs only `petit_lapin_cfa` and preserves the original MIT license. Verified offline: 275 tests, 2,219 subtests, and one synthetic LangGraph effect recovered with the same receipt from a fresh installed wheel. No PyPI release, production authorization, or third-party deployment claimed.

## MCP effect boundary (local research alpha)

[Installable owner-bound transport adapter](experiments/mcp_effect_boundary/CFA_MCP_EFFECT_BOUNDARY.md) · [Verified installed-wheel regression](experiments/mcp_effect_boundary/VERIFICATION.md). A real MCP child committed a local synthetic effect and disconnected **before sender acknowledgement**, then a fresh process recovered the exact original receipt without repeating the effect. Two independent owner bindings, six passing fixture stages, and negative route/operation controls. Trusted same-host storage and host-supplied identity only; not production authorization, remote authentication, or a distributed exactly-once guarantee.

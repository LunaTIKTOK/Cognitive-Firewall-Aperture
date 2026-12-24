# CFA: scalable, versioned policy evaluation

**Research pilot — tested on Windows, 2026-12-24.**

Cognitive Firewall Aperture is intended to become a deterministic control layer for AI-agent work, rather than another model. The first scaling bottleneck is concrete: the existing runtime reads and parses the policy pack files on every evaluation and repeatedly constructs selector sets. That is both expensive and difficult to reproduce when files change between requests.

This pilot is an opt-in extension to the real `evaluate_runtime_governance` function. The original file-loading path stays unchanged for existing callers. The new path compiles an immutable snapshot once, evaluates the same decision rules, and returns a revision-tagged advisory. This is not execution authorization.

## Design

- Control plane: the trusted operator provisions an ordered set of local JSON policy packs. Schema, byte, rule, structural and integer limits are checked before activation. SHA-256 identifies the ordered basenames, lengths and exact bytes, including formatting and multiplicity.
- Evaluation plane: the snapshot holds immutable compiled rules in original order, and three independent integer-bitmask indexes for current state, requested next state and intent class. Intersecting those masks visits only matching rule positions, in ascending source order. A snapshot is deliberately selected by the operator, never loaded implicitly on a request.
- Evidence plane: `evaluate_advisory` requires the expected snapshot revision and returns it with the existing decision. A missing or mismatched revision, malformed snapshot, or conflicting legacy input raises; nothing falls back to a more permissive policy. The exact snapshot type is required at the shared evaluator boundary. A snapshot cannot be reinitialized.
- Authority plane: unchanged. A verdict is advisory; it cannot grant permissions, mint a trusted identity or authorize external execution. The existing gate is not migrated to snapshots by this experiment.

The three-mask method makes the candidate lookup independent of scanning the original rule collection, subject to bitset width. For n rules, construction builds O(n) rule records and mask entries for a fixed vocabulary; Python integer operations depend on the number of machine words, not a fixed constant. Matching work is proportional to the number of selected positions and mask width; the evaluator still allocates results for matching violations. It preserves existing wildcard semantics, duplicate IDs, rule order, and the existing GOAL and last-correction behaviour; it deliberately does not change the underlying policy interpretation.

The explicit provisioning model is inspired by established control/data plane separation, [OPA bundle activation](https://www.openpolicyagent.org/docs/management-bundles), [indexed policy evaluation](https://www.openpolicyagent.org/docs/policy-performance) and [revision-aware decision logs](https://www.openpolicyagent.org/docs/management-decision-logs). It does not implement or claim OPA conformance.

## Measured results

Built and independently reviewed using the authenticated GPT-6.3 Astra coding model on the PC. The independent review identified accidental snapshot substitution, callable reinitialization and parsing resource bounds. Before the changes four regression assertions failed (two were distinct subtest cases); after the fixes all five selected tests and both subtests passed.

Full suite: **165 passed, 1,876 subtests passed**. The audited parent was independently rerun and passed 147 tests and 247 subtests. The default branch at 5246ca33c308deba27641623a21e44528988140c was separately tested (91 passed, three existing Windows SQLite cleanup failures). This pilot is based on the previously verified audit commit `de8fd3b8e7dc6cb4dc69e13b44c9a71ff79a8a24`, not on replacing or resetting main. The current main contains a documentation-only pointer to the prior audit.

Measured on the same Windows PC, Python 3.13.14. Exact decision objects were compared, not just allow/deny:

| Four real packs, 1,568 synthetic decisions | Legacy | Compiled |
| --- | ---: | ---: |
| Evaluation elapsed | 4,836.44 ms | 35.53 ms |
| Policy file reads during evaluation | 6,272 | 0 |
| Snapshot compilation | — | 11.43 ms |
| Exact decision parity | yes | yes |

**136.14x** elapsed-time speedup in the final local run, excluding one-time compilation. The earlier candidate measured 182.28x, illustrating machine and file-system variability. This is a local microbenchmark, not network-service throughput or a guaranteed speedup.

Additional bounded stress test (32 repeated evaluations of a synthetic 4,096-rule pack copied from the public brand rule, 1,399,765 bytes):

| Workload | Rules matching | Legacy | Compiled | Speedup |
| --- | ---: | ---: | ---: | ---: |
| Sparse | 1 | 3,157.35 ms | 0.63 ms | 4,987.92x |
| Dense | 4,096 | 4,370.78 ms | 976.23 ms | 4.48x |

Snapshot compile time was 375.98 ms and 429.14 ms respectively; compilation is excluded from each evaluation time. Each case first compared full legacy and compiled decision objects. The dense case shows the real limit: constructing thousands of violation objects still costs time. Neither result is a latency SLO.

## Run it

From the repository root, using Python 3.10+ and existing test dependencies:

```sh
python -B -m pytest -q tests/test_policy_snapshot.py
python -B -m pytest -q
python -B scripts/benchmark_policy_snapshot.py --requests 1568
```

For the additional stress test, construct a single temporary pack with 4,096 copies of the existing brand rule, unique IDs, all selectors applying only to DRAFTING for dense; for sparse, set all but the first current-state selector to RESEARCH. Evaluate a synthetic COMMUNICATION from DRAFTING to TRANSACTION, with the same actor/context flags for both paths; compare the complete result and run 32 repetitions per path. No new dependencies, external calls, customer data or real funds.

```python
from policy_snapshot import PolicySnapshot, evaluate_advisory
from runtime_governance import RuntimeState

snapshot = PolicySnapshot([
    "packs/financial_pack.json",
    "packs/privacy_pack.json",
    "packs/brand_pack.json",
    "packs/system_pack.json",
])
result = evaluate_advisory(
    snapshot=snapshot,
    expected_revision=snapshot.revision,
    current_state=RuntimeState.DRAFTING,
    requested_next_state=RuntimeState.TRANSACTION,
    tool_name="synthetic-message",
    intent_class="COMMUNICATION",
    actor_identity_ok=True,
    approval_token_present=False,
    solvency_ok=True,
    reputation_tier="TRUSTED",
)
print(result.revision, result.decision.status)
```

The caller here is a trusted in-process operator. A digest is neither a signature nor proof that the supplied policy is authorized or globally current. The snapshot is not a hardened enclave; arbitrary hostile Python code in the process is outside its trust model. Large scalar arrays can still amplify memory within the aggregate byte limit. Explicit owner replacement must maintain a consistent reference per evaluation. No distributed rollback protection, cross-worker consistency, production deployment, or security certification is proven.

## Next milestones for a scalable CF-KYA/CFA platform

1. Authenticated policy publication and monotonic, crash-durable activation, with rejected rollback and a locally pinned current revision.
2. A bounded request-only preflight adapter for actual MCP and established agent runtimes: separate identity and authority checks from evidence interpretation, include request and revision digests, and ensure no stale advisory is treated as permission.
3. External decision evidence with independent acceptance and redacted telemetry, using durable receipt infrastructure instead of relying on agent confidence.
4. Repeatable cross-process load testing, admission control, backpressure, p50/p95/p99 latency, dense-rule profiling, and failure/recovery tests. A Rust core becomes worthwhile if measured CPU load, serialization or memory overhead demonstrates the need.

The objective is a coherent, independently reproducible engine, not more isolated demos. No live deployment is implied.

# Atomic synthetic draft dispatch

This pilot records one local synthetic draft per owner-issued grant. The only application effect is a draft in the existing SQLite policy database. There is no model invocation, network operation, external dispatch, permission acquisition or real approval service.

## Owner setup

Create a fresh authenticated genesis using the supplied `PolicyStore.create` API. Retain its exact `PolicySnapshot` and `Head.pin`. Use synthetic fixtures exclusively.

```python
from cfa_atomic_dispatch import SyntheticDispatch
from cfa_langchain_tool import AdvisoryFacts

owner = SyntheticDispatch(
    store=store, snapshot=snapshot, pin=head.pin,
    grant_id='grant-01', principal='synthetic-owner',
    evidence_digest=synthetic_evidence_sha256,
    facts=AdvisoryFacts(True, True, True, 'NORMAL'),
    text='Synthetic draft 01', expires=owner_expiry_unix_seconds,
)
owner.provision()  # once per fresh database
owner.issue()
node = owner.node()
```

The owner chooses every configuration field independently of graph input. The evidence digest is a lowercase SHA-256 hex string. Expiry is a positive integer Unix timestamp in seconds. Owner facts are trusted synthetic assertions. Their presence establishes neither identity nor evidence truth nor actual approval.

Keep the owner object, store, configuration, policy selection and lifecycle methods in trusted host code. Register only the resulting node in a trusted graph. Python object references are not a sandbox. The host must control SDK configuration, tracing, callbacks, graph construction, message ingestion and access to the database. Disable external tracing for this offline exercise.

This replacement uses a new schema and moves the exact text and expiry into the frozen owner configuration. It does not migrate older candidate databases. Provision once and retain the original owner configuration for recovery. Never reset a database to resolve an uncertain response.

## Proposal and correlation

The sole public argument is `{"text":"Synthetic draft 01"}` with the exact owner-selected text substituted. Text must contain 1–256 printable ASCII characters including at least one non-space character. Case and whitespace are significant. The tool cannot select a principal, grant, policy, approval, context, evidence, target, clock or operation.

Native envelopes must have exactly `type`, `name`, `id` and `args`. The tool validates public entry points before delegating to LangChain. The node validates the entire parsed batch and rejects duplicate call IDs before starting workers. Malformed batches propagate an exception. Execution failures inside a valid batch use the generic ToolNode error response. A valid parallel batch is not one atomic batch transaction.

Call IDs correlate SDK replies within a batch. They confer no authority and are excluded from the grant digest. Distinct calls can legitimately recover the same committed receipt. The host remains responsible for uniqueness across conversation history and for validating raw provider data before any SDK normalization discards fields. An upstream parser that already removed an extra field cannot be audited retrospectively here.

## Policy and local approval

The fixed request is `READ_ONLY → TRANSACTION`, `DATA_ACCESS`, `synthetic_draft_append`, with empty context and owner facts. This describes a synthetic local data write. It does not request financial or privileged execution. The supplied `DEFAULT_TRANSITIONS` explicitly includes this edge.

The supplied base evaluator requires actor identity. Its `FIN-001` and `FIN-002` checks apply only to `PAYMENT` and `TRADE`. Consequently `DATA_ACCESS` alone does not require an approval token. The pilot separately requires `approval_token_present is True` at issuance and dispatch. No caller can supply or override that fact. The owner-selected pack must also permit the transition. The test pack scopes its rule to `READ_ONLY` and `DATA_ACCESS` and permits `TRANSACTION`. A pack allowing only `READ_ONLY` rejects this request.

The code checks `AdvisoryEvaluation.revision` against the authenticated current revision. It requires a clean `GovernanceDecision` with exact `ALLOW`, the original current state, `RuntimeState.TRANSACTION` as the next state, no violations, no correction and no human review. The supplied evaluator returns enum members in `decision.next_state`. Their `.value` strings are used for serialization. A denial may recommend `HUMAN_REVIEW` or another correction state. No correction is executed.

## Binding and transaction

A canonical versioned binding includes the grant ID, synthetic principal, evidence digest, all owner facts, complete pin, exact expiry, fixed effect, exact text, transition, intent, tool, empty context and local approval requirement. The outcome digest is SHA-256 over the domain `CFA-local-synthetic-draft-v2` followed by a zero byte and the canonical ASCII JSON binding. JSON uses sorted keys and compact separators.

The stored binding and digest must match an independent reconstruction from the owner configuration. The receipt includes the grant ID, digest, pin, action, next state, outcome and `authorized: false`. It reports a synthetic database outcome and cannot authorize another operation.

Each lifecycle operation uses the existing store's `_connection(write=True)`. The supplied implementation opens an existing database in `mode=rw`, selects DELETE journaling and EXTRA synchronization, and starts `BEGIN IMMEDIATE`. Dispatch authenticates `_load(db)`, checks the exact pin with `_check_pin`, verifies the snapshot revision, verifies the grant, evaluates policy and checks the host clock while retaining that same writer transaction. It never calls `PolicyStore.evaluate`, which would perform a separate read transaction.

The draft, receipt and grant state share one physical ledger row. A conditional update changes a ready row to consumed and writes both outcome fields together. Read-only SQL views expose committed drafts and receipts. Row-count and readback checks catch ignored or inconsistent writes. Exceptions inside the store context roll back the operation. The caller receives success only after the context exits successfully.

Activation and revocation use the same SQLite writer serialization. A prior activation invalidates the original pin even when the revision is unchanged. If dispatch commits first, a later activation leaves its historical outcome intact. A revoked, expired or consumed ID cannot be issued again through this API. Database triggers guard ordinary terminal-state mutation, deletion and duplicate insertion. They are not protection against an administrator or hostile SQL.

## Expiry, replay and recovery

Equality with expiry rejects dispatch. Expiry is checked at decision time after evaluation. Commit may occur later. Observing expiry on a ready grant through dispatch or status permanently transitions it to expired. Dispatch commits that tombstone before raising the rejection. This prevents a subsequently rewound clock from reviving an observed expired ready grant.

The pilot relies on the host wall clock. It cannot detect an unobserved expiry during a clock rollback. Consumed rows remain consumed. Their replay eligibility is evaluated against the current clock and current policy. Clock rollback can make a previously time-rejected consumed receipt retrievable through dispatch again, without creating a second effect. Historical status remains available regardless of expiry.

A replay returns the same validated receipt only for the original binding, current exact pin, passing policy and unexpired clock check. `owner.revoke()` cancels a ready historical binding even after rotation. `owner.status()` authenticates the current head, checks the original binding and validates any stored outcome. It reports missing, ready, expired, revoked or consumed and supplies stale and expired flags for existing grants. It uses a write transaction because it can latch expiry. A new policy configuration cannot claim an old grant. Retain the original configuration for historical lookup.

After an uncertain result, reopen the same database with the original configuration and inspect status. A consumed outcome can be recovered without another write to the draft. A ready grant may be retried subject to all current checks. Missing or malformed storage raises errors where accessed. There is no automatic reprovisioning.

## Local tests

With the supplied CFA modules, Pydantic v2, LangChain Core and compatible LangGraph prebuilt installed, run from the repository root:

```sh
python -m unittest discover -s tests -p test_cfa_atomic_dispatch.py -v
```

The module skips absent optional SDK packages. A skip is not a passing integration result. Tests use temporary synthetic packs and databases, real advisory evaluation, compiled synchronous and asynchronous StateGraph calls, competing SQLite connections, writer ordering, revocation, immutable terminal states, binding changes, malformed decisions, independent digest reconstruction, ignored updates, corrupted receipt detection and abrupt child exits before commit, after rollback and after commit.

The node subclasses the private `_parse_input` hook shown in the supplied SDK excerpt. The implementation also depends on private CFA store and validation helpers. Pin compatible dependencies and rerun the suite when these interfaces change.

## Limits of the evidence

The replacement was independently generated and reviewed with GPT-6.3 Astra. The first Windows run passed 19 tests and all 67 subtests; one test failed on cleanup because its SQLite probe connection was not closed. Explicitly closing that probe fixed the test without changing production logic. The full suite passed **228 tests and 2,219 subtests** on Python 3.13, LangChain Core 1.9.6, LangGraph 1.3.6, LangGraph Prebuilt 1.2.0 and Pydantic 2.14.4. In a separate local benchmark, four workers ran 32 compiled graph invocations, each with two native tool calls for the same distinct grant: 64 calls, 32 exactly matched receipts and 32 local effects, with no duplicates. Elapsed 0.9275 seconds (69.0 calls/sec); median graph latency 61.7 ms, p95 420.5 ms. Preprovisioning and graph compilation excluded; this is a small synthetic local benchmark, not a service SLA.

Process exits at transaction boundaries do not simulate every instant inside SQLite commit, operating-system failure, storage corruption or physical power loss. Thread races exercise selected schedules without proving all interleavings. The digest is an identifier, not a signature. The authenticated policy head does not authenticate the entire ledger. This pilot provides no protection against arbitrary Python execution, hostile database changes, database restoration, key compromise, dishonest owner facts or a compromised host clock. It establishes no external exactly-once delivery, real authorization or distributed transaction guarantee.

## Primary references

- [LangChain tools and runtime context](https://docs.langchain.com/oss/python/langchain/tools)
- [SQLite atomic commit](https://sqlite.org/atomiccommit.html)

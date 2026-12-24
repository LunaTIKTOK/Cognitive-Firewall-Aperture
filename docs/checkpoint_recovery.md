# Native checkpoint recovery for offline CFA

## Scope

This additive fixture connects the existing synthetic CFA dispatch and effect reconciliation modules to a synchronous native LangGraph `StateGraph` with a persistent `SqliteSaver`. It uses local SQLite files, public synthetic fixture keys and synthetic text. It requires no credentials, model calls, network services or external effects.

The intended dependency versions are LangGraph 1.3.6, langgraph-checkpoint 4.4.2, langgraph-checkpoint-sqlite 3.2.0 and LangChain Core 1.9.6.

## Ownership and persistence

The trusted owner constructs `CheckpointRecovery` from the original `EffectDispatch` and an absolute checkpoint path. The only proposal is the exact original text passed to `start(text)`. Keep the runner, its resume method, graph configuration, Python execution, filesystem access, approval facts, keys, identities, callbacks and transport outside agent control.

The thread ID is a domain-separated SHA-256 digest of the existing canonical owner envelope. That envelope covers the exact proposal, immutable grant binding, evidence, advisory facts, policy pin, expiry, work ID, receiver identity and transport-key confirmation. Reconstruct the same configuration on restart, including the original expiry and policy snapshot. A changed binding selects a different thread and cannot continue the original checkpoint.

The adapter reuses the existing private canonical binding, sender path and storage-family helper because the supplied CFA modules expose no equivalent public accessors. Grant evaluation, tool invocation, delivery inspection and recovery use their existing public methods.

Graph state contains the proposal text and a completion marker. Neither field authorizes work. The owner configuration stays in process-local node closures. The saver uses `JsonPlusSerializer` with an empty explicit MessagePack module allowlist. Treat checkpoint files as trusted local data even with restricted deserialization. Keep sensitive information out of proposals and exception messages.

Use three separate SQLite database families for policy and outbox storage, receiver effects and graph checkpoints. The adapter checks resolved paths and existing file identities, including journal, WAL and shared-memory sidecars. Stable owner-controlled routing is assumed throughout each call. Preserve SQLite sidecars required for recovery after abrupt termination.

`start` reserves a fresh checkpoint file exclusively and rejects existing sidecars. A failure during initialization can leave an incomplete file requiring owner inspection. `resume` opens an existing file with SQLite `mode=rw`, checks for the native checkpoint tables and exact root thread before triggering saver setup. It never provisions a missing database or silently starts a different thread. Ordinary SQLite operation can create transient journal or WAL files.

## Execution and recovery

The graph runs `enqueue`, then `reconcile`, then ends. Compilation receives the real synchronous saver. Invocation uses `durability='sync'`. A nonterminal restart supplies `None` as input with the same thread configuration. A terminal restart reads the verified original ledger directly.

| Observed durable state | Behavior |
| --- | --- |
| Current, unexpired `ready` grant | Invoke the existing tool with the exact owner text. The tool rechecks authorization transactionally. |
| Missing, revoked, expired or stale unconsumed grant | Reject without issuing another grant. |
| `consumed` grant | Inspect the original committed outbox without invoking the tool again. |
| `PENDING` | Permit one initial delivery through the existing recovery protocol. |
| `UNKNOWN` | Poll only by default. If still uncertain, raise `ReconciliationRequired` from the node and preserve continuation. |
| `UNKNOWN` with owner-selected `resume(resend=True)` | Permit one exact delivery attempt after polling for an existing receipt. |
| `ACKED` | Return the verified original `delivery_status()` result. |

The resend option is an explicit boolean scoped to one owner invocation. It is never persisted as graph state. There is no automatic retry loop. The underlying outbox changes to `UNKNOWN` before attempting delivery, so interruption before sending and interruption after receiver commit can produce the same durable sender state.

The original enqueue remains the authorization point. A replay after policy rotation or expiry can recover committed historical work using its original owner binding. It cannot exchange that historical grant for new authority. The inherited tool's local draft receipt alone does not establish receiver acknowledgement.

Each successful return checks the original consumed grant and verified outbox receipt independently of graph output. A forged terminal checkpoint cannot supply a missing receipt. If a terminal checkpoint disagrees with the ledger, inspect the original records and use the existing owner reconciliation protocol as appropriate. Do not manufacture a replacement grant or checkpoint to resolve uncertainty.

## Verification

Run from the repository root with the optional SDK dependencies installed.

```sh
python -m unittest discover -s tests -p 'test_cfa_checkpoint_recovery.py' -v
python -m unittest discover -s tests -p 'test_cfa_effect_reconciliation.py' -v
python -m unittest discover -s tests -p 'test_cfa_atomic_dispatch.py' -v
python -B -m pytest -q -p no:cacheprovider tests/test_cfa_checkpoint_recovery_regression.py
```

The checkpoint tests include a native baseline with an unconstrained SQLite effect ledger. Its child process exits immediately after committing an append and before returning the node result. The test expects continuation to append a second row.

The CFA experiments use independent interpreters and `os._exit` after enqueue commit, before delivery, after receiver commit before acknowledgement, and after acknowledgement before graph completion. They inspect the persisted sender and receiver records, restart the original thread, compare receipts and check terminal replay. Additional cases exercise uncertain delivery, explicit retry limits, stale and historical grants, changed bindings, forged graph values, corrupted acknowledgement storage, missing checkpoint files and storage aliases.

**Verified on Windows Python 3.13:** the original 17 focused native integration tests passed in 155.87 seconds. The unguarded real LangGraph baseline recorded two synthetic rows after restart; the CFA-backed cases recovered the original single effect and receipt. Separate interpreters exercised four actual process interruption points. Independent GPT-6.3 Astra review found a restore bug: querying the saver before checking thread membership enabled WAL and migrated an unrelated legacy database even though restoration was rejected. Three regressions reproduced the unwanted mutation; two controls passed. The corrected adapter performs a parameterized root-thread preflight before invoking saver setup. The complete suite then passed **271 tests and 2,219 subtests** in 156.24 seconds, including all 22 checkpoint tests. This demonstrates local synthetic recovery, not production service durability.

The exact tested SQLite saver was the official 3.2.0 wheel, SHA-256 `0b55d2023e513b7999d52190af083006e382d522404fcf68b9f41891ca13aede`, verified before isolated installation. The sync test path used the existing pinned LangGraph and LangChain dependencies; async saver and vector store were not exercised.

Related upstream design discussion: [LangGraph #9240](https://github.com/langchain-ai/langgraph/issues/9240) distinguishes checkpoint persistence from external effect multiplicity. This is an application-level reference implementation, not an upstream LangGraph change.

## Limits

Serialize owner operations on a given checkpoint thread and its delivery lifecycle. Concurrent graph invocations on the same thread are unsupported. In particular, the initial `PENDING` observation and the subsequent recovery call are separate operations. Concurrent owners can race and attempt duplicate deliveries. The existing outbox constraints and receiver's unique work identity are essential to effect safety.

The intended invariant is one durable synthetic effect per work ID within the lifetime of the intact original receiver database. Native checkpoint durability provides graph continuation. The sender transaction, authenticated envelope, receiver uniqueness constraint and verified acknowledgement provide the independent reconciliation mechanism.

The fixture assumes honest local owners, retained records, stable storage, trusted Python execution and the original receiver instance. Database replacement, rollback, cloning, compromised keys and arbitrary nonidempotent external providers are outside scope. There is no distributed atomic transaction or production exactly-once guarantee.

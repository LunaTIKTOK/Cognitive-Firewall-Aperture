# Local synthetic policy activation

`policy_activation.py` authenticates one current policy head in SQLite. It uses the existing `PolicySnapshot` compiler and `evaluate_advisory` evaluator. The returned `AdvisoryReceipt` identifies the selected policy and contains its advisory outcome. It grants no execution authority, approval, or permission to perform a transaction or tool call.

## Provisioning and use

The owner supplies a dedicated local database path, namespace, independent synthetic shared key of at least 32 bytes, trusted snapshots and an independently retained current pin. Requesters must have no control over these configuration inputs. In particular, never construct the store or compile a snapshot from an untrusted request path.

The following example assumes owner-provisioned `db_path`, `old_snapshot`, `new_snapshot` and advisory `request` values. The key is a public synthetic fixture for this experiment only.

```python
from policy_activation import PolicyStore, make_head

key = b'synthetic-test-key-only-' * 2
namespace = 'synthetic-local'
store = PolicyStore(db_path, namespace=namespace, key=key)
first = make_head(namespace=namespace, key=key, snapshot=old_snapshot,
                  epoch=1, previous_digest='0' * 64)
committed = store.create(snapshot=old_snapshot, head=first)
trusted_pin = committed.pin
# Persist trusted_pin independently before relying on it.

current = store.read(snapshot=old_snapshot, pin=trusted_pin)
second = make_head(namespace=namespace, key=key, snapshot=new_snapshot,
                   epoch=current.epoch + 1,
                   previous_digest=current.digest,
                   previous_revision=current.revision)
committed = store.activate(snapshot=new_snapshot, head=second, prior=trusted_pin)
trusted_pin = committed.pin
# Persist the updated trusted_pin independently.
receipt = store.evaluate(snapshot=new_snapshot, pin=trusted_pin, **request)
selected_pin = receipt.pin
advisory = receipt.evaluation
```

`create` exclusively reserves a new file and commits an authenticated genesis. Existing files fail creation. Interrupted initialization can leave an empty or incomplete file requiring explicit owner recovery. Subsequent connections use `mode=rw` and cannot silently recreate a missing database.

On restart, recover all three trusted pin fields independently, reconstruct the snapshot from owner-provisioned packs and call `read`. The store retains no policy packs, compiled rules, snapshot cache or fallback policy source.

## Authenticated format

The v2 message starts with the ASCII bytes `CFA-policy-activation-v2` followed by one zero byte. Append the ASCII JSON array `[namespace, epoch, revision, previous_digest, previous_revision]` using Python `json.dumps` with `ensure_ascii=True` and separators `(',', ':')`.

Namespaces are nonblank UTF-8 strings of at most 255 encoded bytes, with no NUL and no normalization. Epochs are exact integers from 1 through 2^63 - 1. Booleans are rejected. Revisions and digests use 64 lowercase hexadecimal characters.

Genesis requires epoch 1, a previous digest of 64 zeroes and a null previous revision. Every later head requires a nonzero predecessor digest and a predecessor revision. The predecessor epoch is exactly the candidate epoch minus one.

The MAC is raw 32-byte HMAC-SHA256 over the message. Verification uses `hmac.compare_digest`. The head digest is lowercase SHA-256 hex over the message concatenated with the raw MAC. Zero is reserved as the genesis link sentinel. `Pin(epoch, revision, head_digest)` identifies the complete authenticated head, including its predecessor linkage.

The v2 message and schema are incompatible with v1. Existing experiments require explicit owner-controlled reprovisioning from trusted state. There is no automatic migration or v1 fallback.

## Transactions and retries

Every operation opens an independent SQLite connection configured for DELETE journaling and synchronous EXTRA. Activation verifies the candidate, snapshot revision and complete predecessor pin before considering an idempotent retry.

Within `BEGIN IMMEDIATE`, activation authenticates the single stored head. An identical candidate already committed succeeds only when the supplied predecessor epoch, revision and digest match the authenticated candidate linkage. Otherwise the stored head must match the complete supplied prior pin. The conditional update must change exactly one row. The resulting stored head is reloaded, authenticated and compared with the candidate before commit. Verification failure rolls back the transaction.

A successful return follows commit. SQLite errors propagate. An interrupted process or uncertain commit requires reconciliation using the retained candidate and its original predecessor pin. Repeating the exact activation is supported. A stale replay after a later activation fails.

## Advisory selection and freshness

`read` requires the exact trusted pin and matching snapshot revision. `evaluate` requires the same inputs and accepts only the eight advisory request fields demonstrated by the experiment. Policy sources, arbitrary path fields and revision overrides are rejected. Any additional legitimate evaluator fields require explicit review before extending the allowlist.

The receipt contains the pin verified at selection time and the unchanged underlying advisory evaluation. A writer can commit after selection, including while evaluation is running. The receipt records the selected state without promising that it remains current. Repeated activation of identical policy material produces separately identifiable receipts.

The owner must protect and update the external pin separately. A restored authenticated database, including an alternate history with the same epoch and revision, fails against a different trusted head digest. A stale pin or one derived from an untrusted database cannot establish freshness. Database commit and external pin persistence are separate operations requiring owner reconciliation after interruption.

The experiment assumes trusted local application code, owner-controlled paths and snapshots, a dedicated SQLite database, and working filesystem locking and synchronization. Constructor path validation does not establish filesystem confinement. Every shared-key holder can provision authenticated heads. The design provides no signer attribution, distributed consensus, complete historical audit log, protection against compromised key holders, or protection against arbitrary filesystem replacement during an operation.

## Verification

Use Windows-compatible Python 3.10 or newer from the repository root.

```text
python -m unittest discover -s tests -p test_policy_activation_regression.py
python -m unittest discover -s tests -p test_policy_activation.py
```

The independent regression module adapts to the original and corrected public signatures. Its defect assertions are intended to fail against the original implementation. The corrected suite covers authentication, exact predecessor retries, alternate histories, repeated revision receipts, concurrent updates, rollback, strict inputs, advisory parity and process interruption after SQL update before commit.

All fixtures are synthetic. The interruption test exercises process termination and SQLite recovery. It makes no physical power-loss or hardware durability claim. The original candidate passed eight tests. The separate authenticated Astra review produced twelve additional regression tests: ten failed, one raised an unexpected validation error, and one passed on the original. After the corrections all 29 activation tests passed. The full repository suite passed 194 tests and 1,885 subtests on Windows Python 3.13. The process-exit test does not establish hardware durability.

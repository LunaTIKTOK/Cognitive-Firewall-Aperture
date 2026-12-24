# Offline synthetic effect reconciliation

## Scope

This pilot couples the existing CFA synthetic grant transaction to a durable sender outbox. A separate trusted SQLite receiver records a synthetic effect and its receipt atomically. No network, external provider, production credential or live action is involved.

`EffectDispatch` extends `SyntheticDispatch`. It inherits the existing advisory evaluation, exact approval checks, authenticated policy selection, expiration, revocation, tool schema, ToolNode validation and grant transitions. Existing modules and their local-only behavior remain unchanged. The extension provisions a fresh sender schema and does not migrate an existing draft database.

The inherited `synthetic_draft_recorded` receipt means **local enqueue only**. A consumed grant, its local draft, its local receipt and its unique outbox row commit together. The tool never contacts the receiver. Its `authorized` field remains false.

## Identities and trust

The owner assigns a stable business `work_id` independently of grant IDs, tool-call IDs, policy revisions and epochs. Reuse that same work ID for the same intended work across retries and policy changes. Assigning a different work ID creates a different deduplication identity.

The immutable canonical envelope (version 2) contains the work ID, recipient, receiver instance, domain-separated synthetic transport-key confirmation, and complete original CFA owner binding, including grant, principal, evidence digest, advisory facts, exact policy pin, expiry, text and policy request. The extended permit digest covers this whole envelope. The outbox has unique work and grant keys. A conflicting enqueue aborts the original transaction, leaving the competing grant unconsumed.

The receiver uses the authenticated committed-envelope option. Its owner provisions a separate database with a recipient, a unique persistent instance ID and an independent synthetic transport key. The receiver checks its stored identity and key confirmation on each connection. Standard HMAC-SHA256 uses distinct domains for receiver identity, transport-key confirmation, envelopes and receipts. A ready grant cannot be consumed or revoked using a changed transport key. The receiver and sender verify exact expected schema and immutability guards; a partial schema fails closed. MAC comparisons use constant-time comparison. The transport key must differ from the synthetic policy key.

The trusted sender computes the HMAC within the enqueue transaction. Only committed outbox data passes through the delivery API. The receiver trusts the sender holding the synthetic transport key to follow that rule. HMAC alone cannot prove a database commit or protect against a compromised key holder. Both sides are trusted local code. The receipt binds a fresh random identifier to the exact envelope digest and receiver identity. Acknowledgement additionally requires the same receipt to exist in the selected receiver database.

Keep owner objects, Python execution, keys, filesystem access, SDK configuration, callbacks and recovery methods outside agent control. Expose only the inherited tool or node with exactly `{"text":"Synthetic durable draft"}` as its argument shape. The agent cannot select work, grant, policy, receiver or retry behavior through this schema. Python object introspection is outside this boundary.

## State and interruption semantics

| Durable sender state | Meaning | Owner action |
| --- | --- | --- |
| `PENDING` | Local authorization and enqueue committed | Poll or explicitly attempt delivery |
| `UNKNOWN` | Delivery outcome has not been established | Poll the same receiver or explicitly resend the same envelope |
| `ACKED` | Exact receiver receipt validated and durably saved | Return the existing immutable acknowledgement |

Recovery writes `UNKNOWN` before a poll or delivery attempt. Consequently a process can die with `UNKNOWN` before sending anything. It can also die with the same sender state after the receiver commits. Missing receipts and timeouts preserve uncertainty. They establish neither success nor absence of an effect. Authentication failures and conflicting bindings raise errors. An unavailable sender can prevent any state update and requires inspection after the sender becomes available again.

`recover()` polls once without sending. `recover(resend=True)` permits one exact delivery when that poll finds no receipt. There is no background loop. Acknowledgement performs an additional receiver read to establish receipt membership. An already acknowledged row is terminal and can be read locally. A delayed concurrent worker cannot downgrade it.

The receiver serializes writers with `BEGIN IMMEDIATE`. For a previously unseen work ID it inserts the authenticated envelope, synthetic effect text and receipt in one row in one transaction. An exact duplicate returns the stored receipt. A different authenticated binding under the same work ID fails. Concurrent deliveries may occur, including races after a missing poll. The receiver's independent uniqueness constraint is essential.

The original enqueue is the authorization point. Policy rotation, observed expiry or revocation before consumption prevents stale or failed approvals from creating new work. A consumed grant is already terminal and cannot itself be revoked through the existing grant API. Later policy changes or withdrawal of future permission do not erase a committed enqueue. Historical recovery can reconcile or explicitly deliver that exact committed work. It cannot use the historical grant to authorize a new envelope. A system requiring cancellation or live authorization at delivery needs a separate protocol.

## Runnable example

Run from the repository root with its installed optional LangChain and LangGraph dependencies. The example uses temporary files and public synthetic fixture keys. In a restart experiment preserve both database files, the original policy pack, the owner configuration, the original expiry and the receiver instance identity.

```python
import json
import tempfile
import time
from pathlib import Path

from cfa_effect_reconciliation import EffectDispatch, SyntheticReceiver
from cfa_langchain_tool import AdvisoryFacts
from policy_activation import PolicyStore, make_head
from policy_snapshot import PolicySnapshot

with tempfile.TemporaryDirectory() as directory:
    root = Path(directory).resolve()
    rule = dict(id='pilot', level='HARD', applies_in_states=['READ_ONLY'],
                allowed_next_states=['TRANSACTION'], intent_classes=['DATA_ACCESS'],
                violation_type='SYNTHETIC', required_action='REVIEW',
                human_review_required=True, required_fields=[])
    pack = root / 'pack.json'
    pack.write_text(json.dumps(dict(pack='pilot', version=1, rules=[rule])),
                    encoding='utf-8')
    snapshot = PolicySnapshot([pack])
    key = b'offline-policy-fixture-' * 2
    sender = root / 'sender.db'
    store = PolicyStore(sender, namespace='pilot', key=key)
    head = make_head(namespace='pilot', key=key, snapshot=snapshot,
                     epoch=1, previous_digest='0' * 64)
    store.create(snapshot=snapshot, head=head)
    receiver = SyntheticReceiver(root / 'receiver.db', 'lab', 'instance-01',
                                 b'offline-effect-fixture-' * 2)
    receiver.provision(sender_path=sender)
    owner = EffectDispatch(store, snapshot, head.pin, 'grant-01', 'owner',
        'a' * 64, AdvisoryFacts(True, True, True, 'NORMAL'),
        'Synthetic durable draft', int(time.time()) + 3600, 'work-01', receiver)
    owner.provision()
    owner.issue()
    local = owner.tool().invoke({'text': 'Synthetic durable draft'})
    assert local['authorized'] is False
    assert owner.delivery_status()['state'] == 'PENDING'
    assert owner.recover()['state'] == 'UNKNOWN'
    acknowledged = owner.recover(resend=True)
    assert acknowledged['state'] == 'ACKED'
    assert owner.recover() == acknowledged
    print(acknowledged)
```

Provisioning is explicit and exclusive. Never call creation or provisioning as restart recovery. Reconstruct the original owner configuration and call `delivery_status()` or `recover()` against the existing files. Missing paths are opened with SQLite `mode=rw` and are never automatically recreated. Preserve the receiver instance ID uniquely for that database lifetime. Do not assign it to a replacement or cloned database. Use fresh version 2 fixtures; version 1 envelopes require their original implementation or a separately reviewed migration. The sender and receiver database files and SQLite sidecar paths must be distinct, including hardlink aliases. Stable owner-controlled file routing is assumed.

## Verification

```sh
python -m unittest discover -s tests -p 'test_cfa_atomic_dispatch.py' -v
python -m unittest discover -s tests -p 'test_cfa_effect_reconciliation.py' -v
python -m unittest discover -s tests -p 'test_cfa_effect_reconciliation_regression.py' -v
```

The new tests use native tool and graph entry points, bounded thread pools and separate Python interpreters. Abrupt `os._exit` interruption points cover uncommitted enqueue, uncertainty before send, committed receiver response loss, uncommitted sender acknowledgement and lost response after acknowledgement commit. Fresh processes inspect and recover persisted state. Additional tests exercise conflicting grants and epochs, wrong bindings, foreign and unknown receipts, duplicate deliveries, missing files, expired approvals and corrupted readback. On Windows Python 3.13 with installed LangChain Core 1.9.6, LangGraph 1.3.6, LangGraph Prebuilt 1.2.0 and Pydantic 2.14.4, the full pytest suite passed **249 tests and 2,219 subtests**. The documented example ran successfully. The first candidate passed all 12 integration tests; independent GPT-6.3 Astra review identified eight previously failing cases, including shared sidecar path aliasing, changed transport key before consumption, and incomplete schema. The corrected candidate passed all eight functional assertions; an explicit SQLite probe close fixed a Windows test-cleanup issue. A real four-worker benchmark then exposed a transient journal deletion race; a deterministic ninth regression reproduced the failure, and the final fix passed the complete suite.

A bounded benchmark preprovisioned 32 work IDs in one sender database and one independently provisioned receiver database. Four workers ran two exact recovery calls per ID (64 total); all directly observed receipts matched on retry and both databases contained exactly 32 respective effects/outbox records with integrity checks passing. Recovery elapsed 1.8033 seconds (35.49 calls/s); median two-call pair 186.38 ms and p95 455.27 ms (nearest rank). This excludes setup and enqueue times; it is a local synthetic microbenchmark, not a production throughput guarantee.

## Limits and design references

The pilot uses local SQLite DELETE journals, EXTRA synchronization, five-second SQLite busy timeouts and short separate transactions. It does not hold the sender writer lock across receiver operations. Owner identifiers use the existing 128-character identifier bound, draft text uses the existing 256-character printable ASCII bound, transport messages are bounded to 16,384 ASCII characters and transport keys to 32–128 bytes. A storage-path family check compares resolved names and observed file identities without an exists-then-samefile race on transient SQLite journals. Keep application concurrency bounded as in the tests. SQLite serializes conflicting writes and does not provide an application-wide worker limit.

The design follows the [AWS transactional outbox guidance](https://docs.aws.amazon.com/prescriptive-guidance/latest/cloud-design-patterns/transactional-outbox.html) on atomic recording and duplicate delivery, and [Temporal's guidance on idempotent activities](https://docs.temporal.io/activity-definition#idempotency) on stable retry identity and repeated execution. Neither service is invoked.

The demonstrated invariant is one durable synthetic effect per work ID within one intact trusted receiver database lifetime. It depends on retained uniqueness records, honest local owners, durable storage, stable routing and an independently idempotent receiver. Restoring or replacing stores, cloning receiver identities, deleting records, compromising trusted code or using an arbitrary nonidempotent provider invalidates that guarantee. There is no distributed atomic commit, remote authorization, external exactly-once guarantee, semantic truth claim or assurance that the synthetic evidence represents real-world facts.

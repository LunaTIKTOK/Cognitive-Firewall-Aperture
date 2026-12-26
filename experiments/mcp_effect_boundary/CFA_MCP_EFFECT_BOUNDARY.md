# CFA MCP Effect Boundary (local synthetic pilot)

This opt-in importable adapter connects CFA's existing committed-outbox and
receipt verification to a host-provided transport. It is a local, synthetic
runtime boundary, not a remote authorization or payment product.

## Contract

1. The trusted host provisions an immutable `EffectDispatch`, authorizes and
   enqueues the proposal through the native CFA tool, and constructs
   `ApprovedWork.from_dispatch(owner)`. Never build routing configuration from
   request data or use a caller-supplied principal as authentication.
2. `OwnerBoundary.prepare_send()` moves the committed outbox from PENDING to
   UNKNOWN before it releases the exact authenticated envelope and
   operation-specific proof.
3. `ReceiverBoundary.handle(request, principal=trusted_principal)` checks the
   exact configured route, operation proof, existing envelope authentication
   and native receiver binding. A lookup only reads; a deliver may commit
   a synthetic row and returns its stored receipt.
4. After loss, reconstruct the owner session and use `prepare_lookup()`.
   `complete_lookup()` verifies the successful wire response against the
   separate local receiver database. `acknowledge()` records the verified
   receipt in the sender. A verified missing lookup grants one explicit,
   single-use resend ticket in that owner session; never pass a transport
   error or timeout as a missing receipt. A new session forgets retry tickets.
5. A repeat deliver with the same proof and envelope may reach the receiver,
   but the native local SQLite receiver returns its original record rather than
   adding another effect. Do not cache/replay the request as a retry policy.

```python
from petit_lapin_cfa.cfa_mcp_effect_boundary import (
    ApprovedWork, OwnerBoundary, ReceiverBoundary,
    REQUEST_SCHEMA, RESPONSE_SCHEMA,
)

# owner is an existing trusted, committed CFA EffectDispatch.
# The host establishes caller identity outside tool arguments.
receiver = ReceiverBoundary([ApprovedWork.from_dispatch(owner)])
session = OwnerBoundary(owner)
request = session.prepare_send()
# A trusted MCP adapter can expose receiver.handle with the host-selected
# principal and the exact REQUEST_SCHEMA/RESPONSE_SCHEMA.
response = receiver.handle(request, principal=owner.principal)
session.acknowledge(response)
```

The host must keep the owner object, receiver key, grant store, routing
configuration and caller identity outside model/tool arguments. Only
`ReceiverBoundary.handle` belongs behind the MCP adapter. Use
`ApprovedWork.from_dispatch`, which checks exact committed binding. Direct construction also rejects mismatched principal, work ID, or receiver configuration.
Both owner and receiver are trusted on the same host with independently
provisioned local SQLite storage. The owner deliberately checks actual
receiver storage, not merely the claimed remote response. This is **not**
independent remote receiver deployment, remote identity verification,
distributed exactly-once, secrecy, resistance to compromised processes,
production authorization, or a guarantee for arbitrary external effects.
Operation authentication does not prevent replay of a valid deliver proof.
No simultaneous wire-concurrency trial, external service, real transaction,
or real account was used.

## Reproduce

A clean installation must provide Python 3.11+ and the package's pinned
dependencies. This fixture was tested with Python 3.13.14, LangGraph 1.3.6,
LangGraph SQLite checkpoint 3.2.0, LangChain Core 1.9.6 and Pydantic 2.14.4;
Node 24.24.0 and MCP TypeScript client, server and core **2.6.0**.
Install the package from a local wheel with existing trusted dependencies.
Use the absolute path to an existing local Node executable and to a
consumer `package.json` whose installed modules resolve the three MCP SDK
packages at exactly 2.6.0. No network/key/service is needed for the fixture.

The two experiment scripts must be located in the same directory.
Run each stage in its own process, in this order. The fresh test root does
not exist initially; all synthetic database artifacts are written there.

```powershell
$env:CFA_FIXTURE_NODE = 'C:\absolute\path\node.exe'
$env:CFA_FIXTURE_CONSUMER_PACKAGE = 'C:\absolute\path\package.json'
# PYTHONPATH only if needed: explicit trusted local installation/dependency roots.
$root = 'C:\absolute\path\fresh-synthetic-root'
foreach ($stage in @('boundary','init','lost','resume','pre_send','retry')) {
    python -B experiments/mcp_effect_boundary/fixture.py $stage $root
    if ($LASTEXITCODE -ne 0) { throw "Stage $stage failed" }
}
```

Fixture uses real MCP `Client`, `McpServer`, `StdioClientTransport` and
`StdioServerTransport` over actual child processes. The fault terminates
the child server after the receiver returns from a durable write but before
an MCP response. A separate SQL observer reads the exact full receiver row
and sender outbox before and after a fresh-process recovery. Sender state
must be UNKNOWN/null immediately after the fault and ACKED only once the
receipt has been verified. A second independent synthetic binding tests
pre-send interruption, passive missing lookup, one-shot explicit retry and
duplicate delivery returning the original receipt. Negative controls cover
operation substitution, altered envelope, different configured principal,
oversized/non-ASCII payload, extra request field and deliberately mismatched trusted route configuration.

No guarantee of 24-hour retention for this transport, live user adoption,
or concurrency under separate hosts is asserted.

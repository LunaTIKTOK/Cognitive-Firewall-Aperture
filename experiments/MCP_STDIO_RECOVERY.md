# MCP stdio recovery lab

A transport-level companion to [Lost-response retention](LOST_RESPONSE_RETENTION.md). A real MCP client loses the response after a local synthetic receiver has durably committed work. A fresh client and server recover the original receipt without another effect.

## Verified run

December 26, 2026; Windows, Node 24.24.0, Python 3.13, actual `@modelcontextprotocol/{client,server,core}` 2.6.0, the installed CFA/LangGraph dependencies from the retention pilot. Six distinct server processes:

| Request | Observed result | Receiver effects |
| --- | --- | ---: |
| Initial dispatch; server exits before response | Client CONNECTION_CLOSED | 1 |
| Exact retry | ACKED, original receipt | 1 |
| Changed payload | BINDING_MISMATCH | 1 |
| Key-only lookup | ACKED, original receipt | 1 |
| Unknown key | UNKNOWN_KEY | 1 |
| Wrong synthetic principal | UNAUTHORIZED | 1 |

Every post-request read and subsequent pre-request read checked the same full receiver record, not merely the count. Independently queried SQLite and the sender checkpoint matched the receipt digest `68368ddacdf8ff540c6937f74e2272f201b4d0e9a48b47e08ea13b770975fa56`. The Python worker exited 73 without stdout; the server deliberately terminated before returning a tool result (its exit marker reports 73, while the client independently observed the connection closure). Two earlier harness iterations failed on SDK error classification and were preserved; no passing result was inferred from either.

## Reproduce

Use a trusted checkout of this branch, with the Python dependency roots described in the retention pilot, a local Node executable and an existing `consumer-final/package.json` whose installed `@modelcontextprotocol/client`, `server` and `core` packages are exactly 2.6.0. Provide an absolute fresh, nonexistent directory in a trusted parent directory. The runner refuses an existing root; it does not use the previous retention fixture.

```powershell
node experiments/mcp_stdio_recovery_lab.mjs test `
  $freshRoot $absoluteRetentionLabPath $pythonExe `
  $dependencyRoots $consumerPackageJson
```

`$absoluteRetentionLabPath` ends in `lost_response_contract_lab.py`; `$dependencyRoots` is a semicolon-separated list on Windows (colon-separated on POSIX). All paths are absolute. No network listener, client credentials, real data or live external effects are used by the harness. The tested source SHA-256 is `31d5dd3725669e1e38d9cec001611bc85df864446a81ef5cd83cd6795145ff9d`; the companion Python source SHA-256 is `2a2c29230ad0f27ee6a24fc7fc09550bcf157d729ba6db54a92459d25b690d5e`. The SDK manifests are version-checked, not independently content-attested by the harness.

## Boundary

A deliberately phase-allowlisted local synthetic contract, not a generic MCP server. The Python wrapper rejects mismatched key, principal and text before invoking native CFA; these cases do not establish production authentication or bypass resistance. The loss occurs after native graph completion and sender ACK, not inside the durable commit gap. This transport fixture does not establish 24-hour retention (the separate retention experiment did not use MCP transport). The client, server, source and dependency paths, filesystem and execution environment are trusted. No remote deployment, official MCP conformance, external operator adoption or production-grade security is claimed.

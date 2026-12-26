# Installed-wheel verification — 2026-12-26

The [local synthetic integration](CFA_MCP_EFFECT_BOUNDARY.md) was built on Windows from the existing native CFA package (base f218ea81e9c13d25c48845b7cb9c41efb7f9a1a6). The reusable core was generated with GPT-6.3 Astra, then independently reviewed and corrected at the message-size and route-binding boundaries. The exact hardened source was independently reviewed before publishing this branch.

**Result:** offline wheel build, fresh target installation and all six fixture stages passed. The package imported from the new installed target, version 0.1.0a1. The actual MCP TypeScript client, core, and server were each version 2.6.0; Node 24.24.0, Python 3.13.14.

| Stage | Verified observation |
| --- | --- |
| Boundary | 16,384 ASCII characters accepted; 16,385, non-ASCII and extra principal field rejected. |
| Initialization | Two owner bindings; direct wrong principal, work ID and receiver rejected. |
| Lost response | Real MCP child exited before response; client CONNECTION_CLOSED. Sender UNKNOWN/null, receiver one committed row. |
| Restart/recovery | Changed operation, foreign principal and altered envelope denied. Fresh MCP lookup returned original receipt; sender ACKED only after verification; full receiver row unchanged. |
| Pre-send interruption | Second owner UNKNOWN with zero receiver effects. |
| Explicit retry | Passive lookup returned missing; one explicit ticket allowed send, second use denied. Duplicate wire delivery returned the same receipt, with exactly one receiver row. |

Nine distinct MCP server processes were observed in this final regression. Original and recovered receipt digests:
- First owner: `e37e8c982b117e28740e64b800cf45e97284a42149e6aa46258d3dbe0daeeff2`
- Second owner: `2805a70214041f224f0e9bab9ef5a1e250ec35f0ec19a372e074015f62598727`

A separate local native revocation check against the same installed wheel denied the native tool, route construction and send preparation with zero outbox or receiver effects. That additional check is not one of the six included fixture stages.

Exact SHA-256:
- `petit_lapin_cfa/cfa_mcp_effect_boundary.py`: `4d5d6b67170c434fefb671f71b7802f33c2d146576eb3eb42ab8badd4c2f2269`
- `fixture.py`: `393ef29adf3b8c4e0424bd8367cc9e495ff02891a7d9b0408a47b1ee50b811da`
- `transport.mjs`: `4b584734c00497d6845533206f0f0721c157640a03d257a1f244670690df6209`
- Local wheel artifact: `38eebc7797b33b89eb438f7ef07640c4e1f3fff472c09c068870ad78b0f26af2` (not a reproducible-build or supply-chain attestation).

Build offline with already installed trusted build and runtime dependencies:

```powershell
python -B -m pip wheel --no-index --no-deps --no-build-isolation --wheel-dir <fresh-wheels> <checkout>
python -B -m pip install --no-index --no-deps --no-compile --target <fresh-installed> <wheel>
```

See the [reproduction steps and trust model](CFA_MCP_EFFECT_BOUNDARY.md). This is a same-host synthetic local integration; the owner reads independently provisioned receiver SQLite storage, and the fixture constructs routes using committed sender state. No remote caller identity, separate-host receiver deployment, concurrent wire race, arbitrary external effect safety, production authorization, formal certification, or outside adoption is established.

# Clock-bound dispatch lease (research pilot)

An opt-in synthetic owner-side lease binds a trusted clock source, boot/session identifier, issuance readings and monotonic deadline to the existing CFA authenticated work envelope. It evaluates the deadline at the existing dispatch transaction's expiry check instead of relying on wall time alone.

This does **not** change the original package or grant authority. The receiver is still a synthetic local SQLite fixture. The pilot is not a native checkpoint integration or a production authorization service.

## Reproduce

From this branch's source checkout, in Python 3.13 with the dependencies pinned in [pyproject.toml](../pyproject.toml) installed in an isolated environment:

```text
python -m pip install .
python -B experiments/clock_bound_dispatch.py --test
```

The new module uses the existing checkpoint test fixture to create temporary synthetic sender/receiver stores; all clock readings in the new lease tests are synthetic. No physical clock adjustments or network requests are needed by the tests. The fixture files must be trusted, and the project should be run in an isolated environment.

## Verified on Windows PC

Python 3.13.14: 13/13 tests passed. The wall-time-only control admits the modeled unobserved expiry rollback; the new lease refuses a new dispatch when the independently supplied monotonic value reaches its deadline, even if the wall time has rolled back. Additional tests cover exact binding, invalid issuance/readings, boot/session change, revocation, unchanged historical receipts, and one synthetic receiver effect under retry. The source was generated using the requested local Astra 6.3 CLI, reviewed by a separate verified GPT-6.3 Astra session and independently read by another reviewer. Local source SHA-256: `30045466f4700d69b2a4b0676ca92d964ee616631f4a708e0d4d7ff48e87eb2f`.

## Trust limits

A trusted, correctly sampled, suspend-inclusive monotonic clock and independently meaningful session identifier are prerequisites, not guarantees supplied by this module. A source identifier is not attestation; a lying, stalled, or substituted reader, or a boot identifier reused after a reset, defeats those assumptions. Existing wall-only grants remain unchanged. Same-process historical recovery is tested; fresh-process reconstruction, native exact-type CheckpointRecovery integration, real reboot/suspend behavior, operational clock provenance and remote deployment are unverified.

Only create a new work ID for new logical work, never for recovery of already committed work. Expiration can prevent new enqueue; it does not undo prior committed work or provide new authorization. The pilot is explicitly synthetic; no real payments, credentials or protected resources are involved.

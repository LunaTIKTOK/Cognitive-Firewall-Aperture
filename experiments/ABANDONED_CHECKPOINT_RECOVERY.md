# Owner-quiesced checkpoint recovery research pilot

A native LangGraph checkpoint can be stranded when an interruption occurs between exclusive file creation and its first durable checkpoint. Ordinary start refuses the existing file; resume refuses missing schema. This pilot provides an explicit owner-only recovery path, preserving the abandoned zero-byte file and creating a new sibling with the same original synthetic EffectDispatch binding.

## Run from this repository's source root

```sh
python -m pip install .
python -m experiments.abandoned_checkpoint_recovery
```

The run uses temporary synthetic sender, receiver and checkpoint databases. No external effects, funds, credentials or network services are needed for the tests (installing dependencies may require registry access).

## Observed results

- Python 3.13.14, LangGraph 1.3.6, SQLite checkpointer 3.2.0, LangChain Core 1.9.6, Pydantic 2.14.4 on Windows.
- 15 tests run: 14 passed; 1 symlink test skipped because the host could not create the test symlink.
- Baseline injected exception after exclusive creation reproduces the stranded checkpoint. Explicit recovery leaves that file untouched, obtains one ACKED synthetic effect and preserves the identical receipt across independent reopen and repeated native resume.
- Actual synthetic revocation, authenticated policy rotation, simulated expiry with durable tombstone, and revocation between preflight and native start all reject new effects.
- Existing original grant and policy checks are preserved. Expiry observation may intentionally persist a terminal tombstone; rejection does not imply no database writes.

Source SHA-256: `5e62951dd2c60e85e80ba3c97e956de1e0d9cb47c9f596afff59ec26715daad0`. AI-assisted implementation with GPT-6.3 Astra; independently reviewed and executed on Windows. Base commit: `d03f76386c88619eb2e0df32742fd07b7d9a3833`.

## Scope

The trusted operator must independently establish the original path's provenance and quiesce the original runner before selecting the new path. No automatic repair or deletion, no cross-host locking, no assertion of hostile-filesystem safety, no actual power-loss or process-kill test of this initialization boundary, no real authorization, and no production readiness claim. The test interruption was an injected exception. A recovery interruption can itself leave a fresh partial checkpoint requiring owner inspection. Existing effect reconciliation remains authoritative.

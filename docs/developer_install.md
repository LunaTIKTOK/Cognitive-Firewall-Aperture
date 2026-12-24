# Developer installation

Use Python 3.11 or newer. The distribution is `cognitive-firewall-aperture` and the import namespace is `petit_lapin_cfa`.

## Python compatibility and CI

The installable distribution requires Python 3.11 or newer. Python 3.10 remains supported for legacy checkout core tests and demos only. Its interpreter cannot install the distribution because pip enforces the declared `Requires-Python` constraint.

The `Test` workflow in `.github/workflows/test.yml` retains the Python 3.10 and 3.11 legacy matrix. Both jobs run unittest discovery and all four existing demos without installing SDK dependencies. Only `test_offline_wheel_and_checkpoint_example` has a Python version gate. A regression check in each matrix job verifies that exactly this method is version-skipped on Python 3.10 and that no package contract method is statically skipped on Python 3.11. Existing SDK-dependent checks can still report missing dependencies in these legacy jobs. A successful legacy job alone does not establish package functionality.

The separate `package-validation` job uses Python 3.13 and creates a fresh virtual environment under the runner's temporary directory, outside the checkout. It reads the pinned build requirements and direct runtime dependencies from `pyproject.toml` with `tomllib`, resolves their transitive dependencies through public PyPI and requires `pip check` to succeed. CFA itself stays out of the dependency environment so the wheel contract can reject competing package installations.

The job runs the full unittest suite with the real SDK dependencies, then runs the package contract suite separately. It requires exactly four executed tests with zero skips, failures, errors or expected failures. This includes the isolated wheel installation and synchronous checkpoint demonstration. Tracing is disabled and no service credentials are required.

The workflow configuration describes the intended checks. The repaired matrix and new package-validation job have not yet been verified by a GitHub Actions run.

## Source and wheel layout

The eight implementation modules live under `petit_lapin_cfa/`. Edit the packaged implementations. The root compatibility shims preserve existing checkout imports and patch targets by referring to the same module objects. They are excluded from the wheel. Installed callers should use namespaced imports exclusively.

Explicit setuptools package selection avoids automatic discovery of unrelated top-level modules. The wheel contains the package and distribution metadata. Supply policy pack paths explicitly when constructing `PolicySnapshot`.

Keep the original repository MIT `LICENSE` beside `pyproject.toml`. The contract copies that file unchanged into the temporary build source and checks the wheel's MIT expression, license declaration, license bytes and six exact direct dependency pins. The original license text was absent from the review material, so this change does not reconstruct it or supply a replacement copyright notice. If the checkout lacks `LICENSE`, copy the actual upstream file before building.

## Normal installation

Create a fresh virtual environment from the checkout root.

```sh
python -m venv .venv
```

Activate it with `source .venv/bin/activate` on POSIX systems or `.\.venv\Scripts\Activate.ps1` in Windows PowerShell.

```sh
python -m pip install .
python -m pip check
python -I -m petit_lapin_cfa
```

Use a clean environment without service credentials, external callbacks or enabled tracing for the demonstration. Normal installation allows pip to resolve the declared requirements and build dependencies. Complete dependency resolution has not been verified.

For checkout development, use a separate fresh environment with `python -m pip install -e .` and run `python -m unittest discover -s tests -v` from the repository root. The offline wheel contract expects dependency directories that do not already contain an installed copy of CFA. Use the separate offline setup below for that contract if necessary.

## Offline synchronous wheel contract

Use an interpreter with pip and the pinned build tools, setuptools 82.0.1 and wheel 0.47.0, available in its own environment. The parent test interpreter must also be able to discover all six pinned SDK distributions and their synchronous dependencies. Existing isolated dependency directories can be supplied through the parent interpreter's local launch configuration. Keep machine-specific paths outside the repository.

Run from the checkout root without service credentials or configured external callbacks.

```sh
python -m unittest discover -s tests -p test_cfa_package_contract.py -v
```

The contract builds from a temporary source copy with `--no-index --no-deps --no-build-isolation`. It installs the resulting wheel with `--no-index --no-deps --target` into a new disposable directory. It does not reinstall CFA into the calling interpreter. Build and installation subprocesses disable pip configuration, caching and version checks. No dependency download is required once the environment is prepared.

Python isolated mode ignores `PYTHONPATH`. The parent therefore obtains resolved distribution locations from `importlib.metadata` for the six explicitly named, version-checked dependencies. It preserves their existing import precedence and passes only the deduplicated locations as JSON arguments. The runtime child uses `-I -S` to exclude environment-based import configuration and automatic site initialization. It adds the temporary wheel target and the selected SDK directories to its standard-library search path. It rejects checkout, working-directory and source-package entries and competing CFA packages in dependency roots. Source compatibility tests deliberately select the checkout as their import base in separate processes.

The dependency directories must be trusted and must contain the synchronous transitive imports. Selecting a distribution location also exposes other modules in that directory. This check does not authenticate installed files or provide a security sandbox. A missing direct SDK distribution skips SDK-dependent checks. A wrong version, unsafe location or failing synchronous import is an error. A skipped demonstration is not a passing demonstration.

The previously tested synchronous SDK installation lacked `aiosqlite` and `sqlite-vec`, declared dependencies of the SQLite saver. The offline contract bypasses resolution and does not establish async support, a complete installation or a successful `pip check`. The Python 3.13 CI job separately requires normal dependency resolution and `pip check` before testing.

## Import and compatibility review

Core imports remain eager and SDK exports remain lazy. Explicit core imports work without loading the SDK. Importing every public name, including via wildcard import, requires SDK dependencies. The SDK-free test runs without site initialization and checks core imports and compatibility aliases.

The runtime governance module uses a type-checking import and a function-local relative import for `PolicySnapshot`. Keeping that deferred import avoids introducing an eager dependency cycle. Fresh interpreter tests exercise different import orders, namespaced export identity, legacy patch visibility and the absence of automatically registered global aliases. The wheel test also checks each implementation's origin and the demonstration entry point. Test subprocesses receive a restricted environment with tracing disabled. The tests do not modify the parent process's environment or import path.

## Expected demonstration

```json
{"authorized": false, "receipt_match": true, "receiver_effects": 1, "state": "ACKED"}
```

The existing demonstration supplies the inherited dispatch arguments and the `work_id` and `receiver` fields. It creates temporary policy, sender, receiver and checkpoint data with separate synthetic keys. It starts the synchronous graph, reopens the terminal checkpoint and compares the complete acknowledgement with the stored delivery status. It checks the single matching receiver effect and the nested receipt body's `authorized` value and `synthetic_effect_recorded` outcome.

An acknowledgement records a synthetic local effect and grants no real authorization. Keep owner configuration, keys, storage paths and recovery controls outside agent inputs. Terminal resume alone does not establish interrupted recovery behavior or security guarantees.

## Verified on Windows Python 3.13

Before this packaging change, offline `pip wheel` failed metadata generation because setuptools found multiple top-level modules. The initial package built and installed a wheel, but its isolated consumer lacked the SDK import path (three contract tests passed, one failed). Independent GPT-6.3 Astra review corrected the consumer isolation and added license and dependency metadata checks.

The corrected full suite passed **275 tests and 2,219 subtests in 118.04 seconds**, including all four package contract tests. The fresh wheel was built offline, installed into a disposable target, and loaded by an isolated interpreter outside the checkout with the independently selected existing SDK directories. The synthetic native LangGraph example returned ACKED, one matching receiver effect, matching start/resume receipts and authorized=false. The legacy checkout aliases preserved module identity and every previous regression passed.

The CI repair retains Python 3.10/3.11 source-checkout tests and adds a Python 3.13 package-validation job. After the correction, the actual Windows Python 3.13 SDK-enabled unittest suite passed all 275 tests (zero skips, 200.112 seconds); a separate strict run passed all four package contracts (zero skips, 30.409 seconds). YAML and embedded Python blocks parsed correctly, and a simulated version gate skipped only wheel installation below Python 3.11. Actual GitHub runner results and normal dependency resolution remain to be verified.

This is an installable research alpha, not a release to PyPI, an upstream integration, or evidence of an independent production deployment. Complete network dependency resolution and asynchronous SQLite are not verified. See [native checkpoint recovery](checkpoint_recovery.md) for the prior interruption tests and assumptions.

"""Source compatibility, SDK-free imports and offline wheel contracts."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from email.parser import BytesParser
from email.policy import default
from importlib import metadata
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = 'petit_lapin_cfa'
DIST_INFO = 'cognitive_firewall_aperture-0.1.0a1.dist-info'
MODULES = (
    'intent_classification', 'runtime_governance', 'policy_snapshot',
    'policy_activation', 'cfa_langchain_tool', 'cfa_atomic_dispatch',
    'cfa_effect_reconciliation', 'cfa_checkpoint_recovery',
)
PINS = {
    'langgraph': '1.3.6',
    'langgraph-checkpoint': '4.4.2',
    'langgraph-checkpoint-sqlite': '3.2.0',
    'langgraph-prebuilt': '1.2.0',
    'langchain-core': '1.9.6',
    'pydantic': '2.14.4',
}
EXPECTED = {
    'authorized': False, 'receipt_match': True,
    'receiver_effects': 1, 'state': 'ACKED',
}


def dependency_roots():
    """Select installed distribution roots without forwarding the parent sys.path."""
    roots = []
    missing = []
    forbidden = {ROOT, Path.cwd().resolve(), (ROOT / PACKAGE).resolve()}
    for name, version in PINS.items():
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            missing.append(name)
            continue
        if dist.version != version:
            raise AssertionError(f'Expected {name}=={version}, found {dist.version}')
        path = Path(dist.locate_file('')).resolve(strict=True)
        if (not path.is_dir() or path in forbidden
                or path.is_relative_to((ROOT / PACKAGE).resolve())
                or (path / PACKAGE).exists() or (path / f'{PACKAGE}.py').exists()):
            raise AssertionError(f'Unsafe SDK distribution root for {name}: {path}')
        if path not in roots:
            roots.append(path)
    if missing:
        raise unittest.SkipTest('Missing SDK distributions: ' + ', '.join(missing))
    # Preserve the parent's precedence when SDK distributions share namespaces.
    search = []
    for entry in sys.path:
        if not isinstance(entry, str) or not entry:
            continue
        path = Path(entry).resolve()
        if path in roots and path not in search:
            search.append(path)
    if set(search) != set(roots):
        raise AssertionError('SDK metadata location is not an explicit import root')
    return [str(path) for path in search]


BOOTSTRAP = r'''
import importlib
import json
import runpy
import sys
from importlib.machinery import PathFinder
from pathlib import Path

config = json.loads(sys.argv[1])
base = Path(config['base']).resolve(strict=True)
project = Path(config['project']).resolve(strict=True)
modules = config['modules']
package_name = 'petit_lapin_cfa'
source = (project / package_name).resolve()
cwd = Path.cwd().resolve()
if not sys.flags.isolated or not sys.flags.no_site:
    raise AssertionError('Expected isolated execution without site initialization')
for entry in sys.path:
    if not entry or not Path(entry).is_absolute():
        raise AssertionError(('Unexpected initial path', entry))
    path = Path(entry).resolve()
    if path in {project, cwd, source} or path.is_relative_to(source):
        raise AssertionError(('Unexpected initial path', path))
roots = []
for entry in config['dependencies']:
    path = Path(entry)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise AssertionError(('Noncanonical dependency root', entry))
    if (not path.is_dir() or path in {project, cwd, source, base}
            or path.is_relative_to(source) or path in roots
            or PathFinder.find_spec(package_name, [entry]) is not None):
        raise AssertionError(('Unexpected dependency root', entry))
    roots.append(path)
if config['wheel'] and (base in {project, cwd, source} or base.is_relative_to(source)):
    raise AssertionError(('Unexpected wheel target', base))
sys.path.insert(0, str(base))
sys.path.extend(str(path) for path in roots)
expected_path = tuple(sys.path)


def check_origin(module, filename):
    actual = Path(module.__file__).resolve(strict=True)
    expected = base / package_name / filename
    if actual != expected or actual.parent != base / package_name:
        raise AssertionError((actual, expected))


def check_aliases():
    aliases = set(modules).intersection(sys.modules)
    if aliases:
        raise AssertionError(('Unexpected global aliases', aliases))
    if tuple(sys.path) != expected_path:
        raise AssertionError(('Import path changed', sys.path))


if config['wheel']:
    for name in modules:
        if PathFinder.find_spec(name, [str(base)]) is not None:
            raise AssertionError(('Top-level wheel module', name))
'''

CORE = r'''
for name in ('langgraph', 'langchain_core', 'pydantic'):
    if PathFinder.find_spec(name) is not None:
        raise AssertionError(('Unexpected SDK availability', name))
package = importlib.import_module(package_name)
check_origin(package, '__init__.py')
for name in modules[:4]:
    module = importlib.import_module(package_name + '.' + name)
    check_origin(module, name + '.py')
if package.classify_intent('read', 'record') != 'DATA_ACCESS':
    raise AssertionError('Core classifier unavailable')
if any(package_name + '.' + name in sys.modules for name in modules[4:]):
    raise AssertionError('Eager SDK import')
check_aliases()
for name in modules[:4]:
    legacy = importlib.import_module(name)
    if legacy is not sys.modules[package_name + '.' + name]:
        raise AssertionError(('Core alias identity', name))
'''

EXPORTS = r'''
package = importlib.import_module(package_name)
check_origin(package, '__init__.py')
for name in package.__all__:
    getattr(package, name)
for name in modules:
    module = importlib.import_module(package_name + '.' + name)
    check_origin(module, name + '.py')
for name in package.__all__:
    value = getattr(package, name)
    if not any(getattr(sys.modules[package_name + '.' + module], name, None) is value
               for module in modules):
        raise AssertionError(('Unexpected export', name))
check_aliases()
'''

ALIASES = r'''
from unittest.mock import patch
for name in modules:
    legacy = importlib.import_module(name)
    canonical = importlib.import_module(package_name + '.' + name)
    check_origin(canonical, name + '.py')
    if legacy is not canonical or sys.modules[name] is not canonical:
        raise AssertionError(('Alias identity', name))
atomic = sys.modules[package_name + '.cfa_atomic_dispatch']
with patch('cfa_atomic_dispatch.evaluate_advisory') as mocked:
    if atomic.evaluate_advisory is not mocked:
        raise AssertionError('Legacy patch does not reach canonical module')
'''

DEMO = r'''
spec = importlib.util.find_spec(package_name + '.__main__')
if spec is None or Path(spec.origin).resolve(strict=True) != base / package_name / '__main__.py':
    raise AssertionError('Unexpected demonstration origin')
runpy.run_module(package_name, run_name='__main__')
check_aliases()
'''


class PackageContractTests(unittest.TestCase):
    def run_python(self, *args, cwd):
        # Do not forward service credentials, tracing configuration or PYTHONPATH.
        env = {key: os.environ[key] for key in (
            'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATH', 'PATHEXT',
            'TEMP', 'TMP', 'TMPDIR', 'LANG', 'LC_ALL',
        ) if key in os.environ}
        env.update(
            LANGSMITH_TRACING='false', LANGCHAIN_TRACING_V2='false',
            LANGCHAIN_TRACING='false', PIP_DISABLE_PIP_VERSION_CHECK='1',
            PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX='1',
            PIP_NO_INPUT='1', PIP_NO_CACHE_DIR='1',
        )
        result = subprocess.run(
            [sys.executable, '-I', *args], cwd=cwd, env=env,
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def run_contract(self, script, *, base, cwd, dependencies=(), wheel=False):
        config = dict(base=str(base), project=str(ROOT), modules=MODULES,
                      dependencies=list(dependencies), wheel=wheel)
        return self.run_python('-S', '-B', '-c', BOOTSTRAP + script,
                               json.dumps(config), cwd=cwd)

    def test_core_alias_identity_without_sdk(self):
        with tempfile.TemporaryDirectory() as directory:
            self.run_contract(CORE, base=ROOT, cwd=directory)

    def test_all_aliases_and_public_exports(self):
        roots = dependency_roots()
        with tempfile.TemporaryDirectory() as directory:
            self.run_contract(ALIASES, base=ROOT, cwd=directory, dependencies=roots)
            self.run_contract(EXPORTS, base=ROOT, cwd=directory, dependencies=roots)

    def test_package_import_does_not_register_root_aliases(self):
        roots = dependency_roots()
        with tempfile.TemporaryDirectory() as directory:
            # Exercise the reverse import order in a fresh interpreter.
            script = '''
for name in reversed(modules):
    importlib.import_module(package_name + '.' + name)
check_aliases()
'''
            self.run_contract(script + EXPORTS, base=ROOT, cwd=directory,
                              dependencies=roots)

    @unittest.skipIf(
        sys.version_info < (3, 11),
        'The installable CFA distribution requires Python >=3.11. Python 3.10 covers legacy checkout compatibility only.',
    )
    def test_offline_wheel_and_checkpoint_example(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / 'source'
            source.mkdir()
            for name in ('pyproject.toml', 'LICENSE'):
                shutil.copy2(ROOT / name, source / name)
            shutil.copytree(ROOT / PACKAGE, source / PACKAGE,
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            for name in MODULES:
                shutil.copy2(ROOT / f'{name}.py', source)
            wheels = root / 'wheels'
            self.run_python('-m', 'pip', 'wheel', '--no-index', '--no-deps',
                            '--no-build-isolation', '--wheel-dir', str(wheels),
                            '.', cwd=source)
            wheel, = wheels.glob('*.whl')
            self.assertEqual(wheel.name,
                             'cognitive_firewall_aperture-0.1.0a1-py3-none-any.whl')
            expected = {f'{PACKAGE}/{name}.py' for name in (*MODULES, '__init__', '__main__')}
            expected.add(f'{PACKAGE}/cfa_mcp_effect_boundary.py')
            with ZipFile(wheel) as archive:
                names = archive.namelist()
                self.assertEqual(len(names), len(set(names)))
                payload = {name for name in names if not name.startswith(DIST_INFO + '/')}
                self.assertEqual(payload, expected)
                info = BytesParser(policy=default).parsebytes(
                    archive.read(f'{DIST_INFO}/METADATA'))
                self.assertEqual(info['Name'], 'cognitive-firewall-aperture')
                self.assertEqual(info['Version'], '0.1.0a1')
                self.assertEqual(info['Requires-Python'], '>=3.11')
                self.assertEqual(info['License-Expression'], 'MIT')
                self.assertEqual(info.get_all('License-File', []), ['LICENSE'])
                license_bytes = (ROOT / 'LICENSE').read_bytes()
                self.assertTrue(license_bytes.strip())
                self.assertEqual(archive.read(f'{DIST_INFO}/licenses/LICENSE'),
                                 license_bytes)
                self.assertCountEqual(info.get_all('Requires-Dist', []),
                                      [f'{name}=={version}' for name, version in PINS.items()])
            target = root / 'installed'
            self.run_python('-m', 'pip', 'install', '--no-index', '--no-deps',
                            '--target', str(target), str(wheel), cwd=root)
            roots = dependency_roots()
            boundary = r'''
module = importlib.import_module(package_name + '.cfa_mcp_effect_boundary')
check_origin(module, 'cfa_mcp_effect_boundary.py')
if 'cfa_mcp_effect_boundary' in sys.modules:
    raise AssertionError('Unexpected transport module alias')
check_aliases()
'''
            output = self.run_contract('import importlib.util\n' + EXPORTS + boundary + DEMO,
                                       base=target, cwd=root, dependencies=roots,
                                       wheel=True)
            result = json.loads(output)
            self.assertEqual(result, EXPECTED)
            self.assertIs(result['authorized'], False)
            self.assertIs(result['receipt_match'], True)
            self.assertIs(type(result['receiver_effects']), int)


if __name__ == '__main__':
    unittest.main()

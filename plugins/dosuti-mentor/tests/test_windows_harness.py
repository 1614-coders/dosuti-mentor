"""Portable tests of the Windows test harness, not native installer acceptance."""
import io
import re
import sys
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
import test_windows_install_race as races


class RaceFixtureCleanup(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.fixture = object.__new__(races.RaceFixture)
        self.fixture.base = self.root / 'owned'
        self.fixture.base.mkdir()
        (self.fixture.base / 'evidence').write_text('keep after failure')
        self.foreign = self.root / 'foreign.txt'; self.foreign.write_text('foreign')
        self.fixture.processes = []
        self.fixture.handles = [io.BytesIO(), io.BytesIO()]
        self.fixture.preserve = False
        self.env = patch.dict(os.environ, {'SystemRoot': str(self.root / 'Windows')})
        self.env.start(); self.addCleanup(self.env.stop)

    def worker(self, pid):
        worker = Mock(pid=pid)
        worker.poll.return_value = None
        worker.wait.return_value = 0
        return worker

    def test_one_worker_failure_does_not_abandon_other_workers(self):
        first, second = self.worker(111), self.worker(222)
        self.fixture.processes = [first, second]
        error = subprocess.TimeoutExpired(['fixture taskkill'], 10)
        with patch.object(races.subprocess, 'run', side_effect=[error, subprocess.CompletedProcess([], 0)]) as stop:
            with self.assertRaisesRegex(RuntimeError, 'fixture preserved') as caught:
                self.fixture.close()
        self.assertEqual(stop.call_count, 2)
        self.assertEqual([call.args[0][2] for call in stop.call_args_list], ['111', '222'])
        second.wait.assert_called_once_with(timeout=5)
        self.assertIs(caught.exception.__cause__, error)
        self.assertTrue(all(handle.closed for handle in self.fixture.handles))
        self.assertTrue(self.fixture.preserve)
        self.assertEqual((self.fixture.base / 'evidence').read_text(), 'keep after failure')
        self.assertEqual(self.foreign.read_text(), 'foreign')

    def test_wait_failure_still_attempts_every_live_worker(self):
        first, second = self.worker(111), self.worker(222)
        first.wait.side_effect = subprocess.TimeoutExpired(['fixture worker'], 5)
        self.fixture.processes = [first, second]
        with patch.object(races.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as stop:
            with self.assertRaisesRegex(RuntimeError, 'fixture preserved'):
                self.fixture.close()
        self.assertEqual(stop.call_count, 2)
        second.wait.assert_called_once_with(timeout=5)
        self.assertTrue(self.fixture.base.exists())
        self.assertTrue(all(handle.closed for handle in self.fixture.handles))

    def test_handle_failure_closes_other_handles_and_preserves_evidence(self):
        broken = Mock(); error = OSError('fixture close failed'); broken.close.side_effect = error
        other = io.BytesIO(); self.fixture.handles = [broken, other]
        with self.assertRaisesRegex(RuntimeError, 'fixture preserved') as caught:
            self.fixture.close()
        self.assertIs(caught.exception.__cause__, error)
        self.assertTrue(other.closed)
        self.assertTrue(self.fixture.preserve)
        self.assertTrue((self.fixture.base / 'evidence').exists())

    def test_successful_cleanup_removes_only_owned_directory(self):
        running, exited = self.worker(111), self.worker(222)
        exited.poll.return_value = 0
        self.fixture.processes = [running, exited]
        with patch.object(races.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as stop:
            self.fixture.close()
        stop.assert_called_once()
        running.wait.assert_called_once_with(timeout=5)
        exited.wait.assert_not_called()
        self.assertTrue(all(handle.closed for handle in self.fixture.handles))
        self.assertFalse(self.fixture.base.exists())
        self.assertEqual(self.foreign.read_text(), 'foreign')


class RaceFixtureConstruction(unittest.TestCase):
    def test_failed_archive_creation_removes_only_new_fixture(self):
        import tarfile
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            foreign = root / 'foreign.txt'; foreign.write_text('keep')
            owned = root / 'failed-fixture'
            def allocate(**kwargs):
                owned.mkdir()
                return str(owned)
            with patch.object(races.tempfile, 'mkdtemp', allocate), \
                 patch.object(tarfile, 'open', side_effect=OSError('fixture archive failed')):
                with self.assertRaisesRegex(OSError, 'fixture archive failed'):
                    races.RaceFixture()
            self.assertFalse(owned.exists())
            self.assertEqual(foreign.read_text(), 'keep')

    def test_second_log_open_failure_registers_first_handle_before_launch(self):
        fixture = races.RaceFixture()
        real_open = Path.open
        def opened(path, *args, **kwargs):
            if path.suffix == '.stderr':
                raise OSError('fixture stderr open failed')
            return real_open(path, *args, **kwargs)
        try:
            with patch.object(Path, 'open', opened), \
                 patch.object(races.subprocess, 'Popen') as launch:
                with self.assertRaisesRegex(OSError, 'fixture stderr open failed'):
                    fixture.run('initialize', 'init')
            launch.assert_not_called()
            self.assertEqual(len(fixture.handles), 1)
            self.assertFalse(fixture.handles[0].closed)
        finally:
            fixture.close()
        self.assertTrue(all(handle.closed for handle in fixture.handles))
        self.assertFalse(fixture.base.exists())


class PowerShellTransport(unittest.TestCase):
    def test_literal_preserves_quotes_unicode_and_paths(self):
        from powershell_test_support import literal
        for value in ('', "O'Brien", 'данные с пробелами', Path('a b/c'), 'line\nbreak'):
            with self.subTest(value=value):
                quoted = literal(value)
                self.assertEqual(quoted[0], "'"); self.assertEqual(quoted[-1], "'")
                self.assertEqual(quoted[1:-1].replace("''", "'"), str(value))

    def test_command_encodes_exact_body_without_shell_interpolation(self):
        import base64
        from powershell_test_support import powershell_command
        code = "$a='Привет'; Write-Output \"$a O'Brien & `quoted`\"\nexit 0"
        executable = 'C:/данные с пробелами/pwsh.exe'
        with patch.object(subprocess, 'run', side_effect=AssertionError('Transport must not execute code')):
            argv = powershell_command(executable, code)
        self.assertEqual(argv[:-1], [executable, '-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand'])
        self.assertEqual(base64.b64decode(argv[-1]).decode('utf-16-le'), code)
        self.assertTrue(argv[-1].isascii())

    def test_explicit_engine_never_falls_back_or_skips(self):
        import powershell_test_support as support
        with patch.dict(os.environ, {'DOSUTI_TEST_PWSH': '/missing/explicit/powershell.exe'}), \
             patch.object(support.shutil, 'which', side_effect=AssertionError('Explicit engine must win')):
            self.assertEqual(support.powershell_executable(), '/missing/explicit/powershell.exe')

    def test_engine_discovery_prefers_7_then_legacy_then_unavailable(self):
        import powershell_test_support as support
        for values, expected, calls in [(['seven'], 'seven', ['pwsh']),
                                        ([None, 'legacy'], 'legacy', ['pwsh', 'powershell']),
                                        ([None, None], None, ['pwsh', 'powershell'])]:
            with self.subTest(expected=expected), patch.dict(os.environ, {}, clear=True), \
                 patch.object(support.shutil, 'which', side_effect=values) as which:
                self.assertEqual(support.powershell_executable(), expected)
                self.assertEqual([call.args[0] for call in which.call_args_list], calls)


class WindowsSuiteContract(unittest.TestCase):
    def test_ci_verifies_macos_only_runner_and_physical_temp(self):
        workflow = (Path(__file__).resolve().parents[3] / '.github/workflows/tests.yml').read_text()
        jobs = workflow.split('\njobs:\n', 1)[1]
        self.assertEqual(re.findall(r'^  ([a-zA-Z0-9_-]+):$', jobs, re.M), ['macos'])
        self.assertEqual(re.findall(r'^    runs-on: (.+)$', jobs, re.M), ['macos-15'])
        self.assertIn("assert sys.platform == 'darwin'", workflow)
        self.assertIn("python-version: '3.12'", workflow)
        self.assertIn('mktemp -d /private/var/tmp/dosuti-ci.XXXXXX', workflow)
        self.assertIn('pwd -P', workflow)
        for name in ('TMPDIR', 'TMP', 'TEMP'):
            self.assertIn('echo "'+name+'=$test_root" >> "$GITHUB_ENV"', workflow)
        self.assertIn("assert str(p.resolve()).startswith('/private/var/')", workflow)
        self.assertIn('assert p == p.resolve()', workflow)
        self.assertIn('python -m pip check', workflow)
        self.assertIn('python -m pip install --only-binary=:all: -r plugins/dosuti-mentor/scripts/requirements.txt', workflow)
        self.assertIn('persist-credentials: false', workflow)
        self.assertIn('set -euo pipefail', workflow)
        self.assertNotIn('continue-on-error', workflow)
        self.assertNotIn('|| true', workflow)

    def test_release_regressions_are_included_and_not_disabled(self):
        import windows_test_suite as suite
        required = ('test_p1_profile_isolation', 'test_diagnostic_policy_v2',
                    'test_html_content', 'test_material_sources', 'test_code_stages',
                    'test_progress_initialization', 'test_plugin_manifest')
        for name in required:
            with self.subTest(module=name): self.assertIn(name, suite.WINDOWS_MODULES)
        loader = unittest.TestLoader()
        pending = list(loader.loadTestsFromNames(required))
        self.assertEqual(loader.errors, [])
        count = 0
        while pending:
            item = pending.pop()
            if isinstance(item, unittest.TestSuite): pending.extend(item); continue
            count += 1
            method = getattr(item, item._testMethodName)
            self.assertFalse(getattr(item, '__unittest_skip__', False), item.id())
            self.assertFalse(getattr(method, '__unittest_skip__', False), item.id())
        self.assertGreater(count, 0)
        # Real UF_TRACKED/ctime jobs are Darwin-specific; portable hard-link tests are separate.
        self.assertNotIn('test_mac_source_retry', suite.WINDOWS_MODULES)

    def test_macos_discovery_retains_portable_regressions_and_historical_windows_profile(self):
        import windows_test_suite as suite
        workflow = (Path(__file__).resolve().parents[3] / '.github/workflows/tests.yml').read_text()
        command = 'python -B -m unittest discover -s plugins/dosuti-mentor/tests -v'
        self.assertEqual(workflow.count(command), 1)
        self.assertNotIn('windows_test_suite', workflow)
        self.assertNotIn('test_windows_install_race.py', workflow)
        self.assertNotIn('shell: powershell', workflow)
        self.assertNotIn('shell: pwsh', workflow)
        self.assertIn('shell: bash', workflow)
        # Full discovery, not a curated profile which can drop portable safety cases.
        self.assertNotRegex(workflow, r'--exclude|--ignore|unittest[^\n]* -k ')
        self.assertEqual(len(suite.WINDOWS_MODULES), len(set(suite.WINDOWS_MODULES)))
        for name in ('test_windows_runtime', 'test_process_safety', 'test_unit_event_input',
                     'test_instruction_contracts', 'test_context', 'test_onboarding_hierarchy',
                     'test_lesson_presentation', 'test_windows_harness',
                     'test_html_content', 'test_html_structure', 'test_html_limits',
                     'test_pdf_content', 'test_pdf_import', 'test_media_quality',
                     'test_material_facts', 'test_visual_materials', 'test_quality_optimization',
                     'test_source_library', 'test_library_lesson'):
            self.assertIn(name, suite.WINDOWS_MODULES)

    def test_profile_uses_standard_loader_and_does_not_hide_import_errors(self):
        import windows_test_suite as suite
        loader = Mock(); expected = unittest.TestSuite(); loader.loadTestsFromNames.return_value = expected
        self.assertIs(suite.load_tests(loader, unittest.TestSuite(), None), expected)
        loader.loadTestsFromNames.assert_called_once_with(suite.WINDOWS_MODULES)
        # A real unittest loader records an unavailable module as an error, not a skip.
        with patch.object(suite, 'WINDOWS_MODULES', ('dosuti_deliberately_missing_qa_module',)):
            broken = suite.load_tests(unittest.TestLoader(), unittest.TestSuite(), None)
        result = unittest.TestResult(); broken.run(result)
        self.assertFalse(result.wasSuccessful())
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.skipped, [])


if __name__ == '__main__':
    unittest.main()


class WindowsRuntimePlatformContract(unittest.TestCase):
    @unittest.skipIf(os.name == 'nt', 'This contract checks non-Windows discovery only')
    def test_installed_powershell_does_not_enable_windows_runtime_on_macos(self):
        code = """import unittest
from unittest.mock import patch
import powershell_test_support
with patch.object(powershell_test_support, 'powershell_executable', return_value='installed-pwsh'):
 import test_windows_runtime as runtime
suite=unittest.defaultTestLoader.loadTestsFromTestCase(runtime.WindowsRuntime)
count=suite.countTestCases()
with patch.object(runtime.WindowsRuntime,'setUp',side_effect=AssertionError('Windows fixture ran on macOS')), \
     patch.object(runtime.subprocess,'run',side_effect=AssertionError('PowerShell launched on macOS')):
 result=unittest.TestResult();suite.run(result)
assert count>0
assert result.testsRun==count and len(result.skipped)==count
assert not result.errors and not result.failures
assert all('Windows' in reason for _,reason in result.skipped)
print(count)
"""
        result = subprocess.run([sys.executable, '-B', '-c', code], cwd=Path(__file__).resolve().parent,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertGreater(int(result.stdout.strip()), 0)

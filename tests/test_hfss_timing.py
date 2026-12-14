"""HFSS 分阶段计时单元测试（使用 FakeGuard 与临时根目录，不启动真实 AEDT）。"""
import ast
import json
import math
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

from backend.engines import hfss_native
from backend.engines.base import SolverExecutionError
from backend.engines.hfss_native import _extract_aedt_timings, run_hfss


NETWORK = '# GHz S DB R 50\n1 -10 0\n2 -20 0\n3 -12 0\n'
CONVERGENCE = 'Criterion : Max Mag. Delta S\nTarget : 0.02\nCurrent : 0.013\nConverged : Yes\n'

HOST_ALL_STAGES = (
    'project_prepare',
    'lock_wait',
    'workspace_prepare',
    'process_launch',
    'process_wait',
    'archive_cleanup',
    'result_validate',
    'zip_package',
)

AEDT_ALL_STAGES = (
    'initialize',
    'open_project',
    'validate_design',
    'clear_solutions',
    'analyze',
    'export_results',
    'save_project',
    'reopen_verify',
    'close_project',
)


def _assert_finite_non_negative(testcase, mapping):
    for key, value in mapping.items():
        testcase.assertIsInstance(value, (int, float), f'{key} 必须为数值')
        testcase.assertNotIsInstance(value, bool, f'{key} 不能为布尔值')
        testcase.assertTrue(math.isfinite(value), f'{key} 必须为有限值')
        testcase.assertGreaterEqual(value, 0.0, f'{key} 必须非负')


class HFSSTimingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.artifacts = self.root / 'artifacts'
        self.temp_root = self.root / 'temp'
        self.source = self.root / 'source.aedt'
        self.source.write_text('dummy aedt project', encoding='utf-8')

        class FakeGuard:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def launch(self, command, **kwargs):
                process = hfss_native.subprocess.Popen(command, **kwargs)
                process.pid = 4321
                return process

        for target, value in (
            ('backend.engines.hfss_native.ProcessGuard', FakeGuard),
            ('backend.engines.hfss_native.ARTIFACT_DIR', self.artifacts),
            ('backend.engines.hfss_native.temp_root', lambda: self.temp_root),
            ('backend.engines.hfss_recovery.temp_root', lambda: self.temp_root),
            ('backend.engines.hfss_native.find_hfss', lambda: Path(sys.executable)),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _read_timings_artifact(self, artifacts):
        names = {item['name']: item for item in artifacts}
        self.assertIn('timings.json', names)
        timings_files = list(self.artifacts.glob('*/timings.json'))
        self.assertEqual(len(timings_files), 1)
        return json.loads(timings_files[0].read_text(encoding='utf-8'))

    def test_success_writes_timings_artifact_and_summary_without_zip_skip(self):
        aedt_timings = {
            'clock': 'System.Diagnostics.Stopwatch',
            'stages': {name: float(index + 1) for index, name in enumerate(AEDT_ALL_STAGES)},
            'completed_stages': list(AEDT_ALL_STAGES),
            'total': 50.0,
        }

        def fake_popen(command, **kwargs):
            working = kwargs['cwd']
            (working / 'network.s1p').write_text(NETWORK, encoding='utf-8')
            (working / 'saved-network.s1p').write_text(NETWORK, encoding='utf-8')
            (working / 'convergence.conv').write_text(CONVERGENCE, encoding='utf-8')
            (working / 'saved-convergence.conv').write_text(CONVERGENCE, encoding='utf-8')
            (working / 'solver.log').write_text('ok', encoding='utf-8')
            (working / 'result.json').write_text(json.dumps({
                'success': True,
                'version': '2024.1',
                'solution': 'Setup1:Sweep',
                'project_saved': True,
                'project_verified': True,
                'exports': ['network.s1p', 'convergence.conv', 'solver.log'],
                'timings': aedt_timings,
            }), encoding='utf-8')
            return Mock(wait=Mock(return_value=0), poll=Mock(return_value=0))

        with patch('backend.engines.hfss_native.subprocess.Popen', side_effect=fake_popen):
            result = run_hfss({'project': str(self.source), 'outputs': ['touchstone', 'convergence', 'solver_log']})

        self.assertEqual(result.status, 'completed')
        self.assertIn('timings', result.summary)
        disk_timings = self._read_timings_artifact(result.artifacts)
        self.assertEqual(result.summary['timings'], disk_timings)

        self.assertEqual(disk_timings['unit'], 'ms')
        self.assertFalse(disk_timings['scope']['additive'])
        self.assertTrue(disk_timings['scope']['nested'])
        self.assertTrue(disk_timings['scope']['host_process_wait_includes_aedt'])
        self.assertTrue(disk_timings['scope']['host_process_launch_is_spawn_only'])

        host = disk_timings['host']
        self.assertEqual(host['clock'], 'time.perf_counter')
        self.assertNotIn('failed_stage', host)
        self.assertEqual(set(host['stages'].keys()), set(HOST_ALL_STAGES))
        self.assertEqual(host['completed_stages'], list(HOST_ALL_STAGES))
        _assert_finite_non_negative(self, host['stages'])
        _assert_finite_non_negative(self, {'total': host['total']})

        aedt = disk_timings['aedt']
        self.assertEqual(aedt['clock'], 'System.Diagnostics.Stopwatch')
        self.assertEqual(set(aedt['stages'].keys()), set(AEDT_ALL_STAGES))
        _assert_finite_non_negative(self, aedt['stages'])
        _assert_finite_non_negative(self, {'total': aedt['total']})

    def test_unexecuted_zip_package_is_not_fabricated(self):
        def fake_popen(command, **kwargs):
            working = kwargs['cwd']
            (working / 'solver.log').write_text('ok', encoding='utf-8')
            (working / 'result.json').write_text(json.dumps({
                'success': True,
                'project_saved': False,
                'project_verified': False,
                'exports': ['solver.log'],
            }), encoding='utf-8')
            return Mock(wait=Mock(return_value=0), poll=Mock(return_value=0))

        with patch('backend.engines.hfss_native.subprocess.Popen', side_effect=fake_popen):
            result = run_hfss({'project': str(self.source), 'outputs': ['solver_log']})

        host = result.summary['timings']['host']
        self.assertNotIn('zip_package', host['stages'])
        self.assertNotIn('zip_package', host['completed_stages'])
        self.assertIsNone(result.summary['timings']['aedt'])

    def test_timeout_expired_preserves_partial_timings_and_failure_summary(self):
        process = Mock(wait=Mock(side_effect=subprocess.TimeoutExpired('hfss', 30)), poll=Mock(return_value=None))

        with patch('backend.engines.hfss_native.subprocess.Popen', return_value=process), \
             patch('backend.engines.hfss_native.terminate_process') as terminate:
            with self.assertRaises(SolverExecutionError) as failure:
                run_hfss({'project': str(self.source), 'outputs': ['solver_log']})

        terminate.assert_called_once()
        self.assertIsInstance(failure.exception.__cause__, TimeoutError)

        summary = failure.exception.result['summary']
        self.assertEqual(summary['validation_status'], 'failed')
        self.assertIn('timings', summary)

        disk_timings = self._read_timings_artifact(failure.exception.result['artifacts'])
        self.assertEqual(summary['timings'], disk_timings)
        self.assertEqual(disk_timings['unit'], 'ms')
        self.assertIsNone(disk_timings['aedt'])

        host = disk_timings['host']
        self.assertEqual(host['failed_stage'], 'process_wait')
        self.assertIn('process_wait', host['stages'])
        self.assertNotIn('process_wait', host['completed_stages'])
        for completed in ('project_prepare', 'lock_wait', 'workspace_prepare', 'process_launch', 'archive_cleanup'):
            self.assertIn(completed, host['stages'])
            self.assertIn(completed, host['completed_stages'])
        for skipped in ('result_validate', 'zip_package'):
            self.assertNotIn(skipped, host['stages'])
        _assert_finite_non_negative(self, host['stages'])
        _assert_finite_non_negative(self, {'total': host['total']})

    def test_failed_script_preserves_partial_aedt_timings_and_original_error(self):
        def fake_popen(command, **kwargs):
            working = kwargs['cwd']
            (working / 'result.json').write_text(json.dumps({
                'success': False,
                'error': 'ValidationError: invalid setup',
                'exports': [],
                'timings': {
                    'clock': 'System.Diagnostics.Stopwatch',
                    'stages': {
                        'initialize': 1.2,
                        'open_project': 3.4,
                        'validate_design': 0.8,
                        'close_project': 0.5,
                    },
                    'completed_stages': ['initialize', 'open_project', 'close_project'],
                    'failed_stage': 'validate_design',
                    'total': 6.0,
                },
            }), encoding='utf-8')
            return Mock(wait=Mock(return_value=1), poll=Mock(return_value=1))

        with patch('backend.engines.hfss_native.subprocess.Popen', side_effect=fake_popen):
            with self.assertRaises(SolverExecutionError) as failure:
                run_hfss({'project': str(self.source), 'outputs': ['solver_log']})

        self.assertIsInstance(failure.exception.__cause__, RuntimeError)
        self.assertIn('ValidationError: invalid setup', str(failure.exception.__cause__))

        timings = failure.exception.result['summary']['timings']
        disk_timings = self._read_timings_artifact(failure.exception.result['artifacts'])
        self.assertEqual(timings, disk_timings)
        self.assertEqual(timings['host']['failed_stage'], 'result_validate')
        self.assertNotIn('zip_package', timings['host']['stages'])
        self.assertEqual(timings['aedt']['failed_stage'], 'validate_design')
        self.assertEqual(set(timings['aedt']['stages'].keys()),
                         {'initialize', 'open_project', 'validate_design', 'close_project'})
        for skipped in ('clear_solutions', 'analyze', 'export_results', 'save_project', 'reopen_verify'):
            self.assertNotIn(skipped, timings['aedt']['stages'])
        _assert_finite_non_negative(self, timings['host']['stages'])
        _assert_finite_non_negative(self, timings['aedt']['stages'])

    def test_extract_aedt_timings_drops_non_finite_and_negative_values(self):
        sanitized = _extract_aedt_timings({
            'timings': {
                'clock': 'System.Diagnostics.Stopwatch',
                'stages': {
                    'initialize': 1.5,
                    'bad_nan': float('nan'),
                    'bad_inf': float('inf'),
                    'bad_neg': -1.0,
                    'bad_bool': True,
                },
                'total': 2.0,
            }
        })
        self.assertEqual(sanitized['stages'], {'initialize': 1.5})
        self.assertEqual(sanitized['total'], 2.0)

    def test_hfss_script_stopwatch_stages_with_stubbed_aedt(self):
        script_path = Path(__file__).resolve().parents[1] / 'backend' / 'engines' / 'hfss_script.py'
        source = script_path.read_text(encoding='utf-8')
        ast.parse(source)

        script_dir = self.root / 'script_run'
        script_dir.mkdir()
        target_script = script_dir / 'run.py'
        target_script.write_text(source, encoding='utf-8')
        (script_dir / 'request.json').write_text(json.dumps({
            'design': 'HFSSDesign1',
            'setup': 'Setup1',
            'sweep': 'Sweep1',
            'outputs': ['touchstone', 'convergence'],
            'variables': {'length': '2mm'},
        }), encoding='utf-8')

        class FakeElapsed:
            def __init__(self, ms):
                self.TotalMilliseconds = ms

        class FakeStopwatch:
            @classmethod
            def StartNew(cls):
                return cls()

            def __init__(self):
                import time
                self._start = time.perf_counter()
                self._stopped = None

            def Stop(self):
                import time
                if self._stopped is None:
                    self._stopped = (time.perf_counter() - self._start) * 1000.0

            @property
            def Elapsed(self):
                import time
                ms = self._stopped if self._stopped is not None else (time.perf_counter() - self._start) * 1000.0
                return FakeElapsed(ms)

        class FakeEditor:
            def GetObjectsInGroup(self, group):
                return ['Box1'] if group == 'Solids' else []

            def GetModelBoundingBox(self):
                return [0, 0, 0, 1, 1, 1]

            def GetFaceIDs(self, name):
                return [1, 2]

        class FakeBoundary:
            def GetExcitations(self):
                return ['1:1', '1:2']

            def GetBoundaries(self):
                return ['PerfE']

        class FakeAnalysis:
            def GetSetups(self):
                return ['Setup1']

            def GetSweeps(self, setup):
                return ['Sweep1']

        class FakeSolutions:
            def GetAvailableVariations(self, solution):
                return ["length='2mm'"]

            def ExportNetworkData(self, *args):
                if args[0] != "length='2mm'":
                    raise AssertionError('参数化结果必须指定实际变体')
                Path(args[3]).write_text(NETWORK, encoding='utf-8')

        changes = []

        class FakeDesign:
            def GetVariables(self):
                return ['length']

            def ChangeProperty(self, args):
                changes.append(args)

            def GetVariableValue(self, name):
                return '2mm'

            def GetNominalVariation(self):
                return "length='2mm'"

            def GetDesignType(self):
                return 'HFSS'

            def GetModule(self, name):
                return {'AnalysisSetup': FakeAnalysis(), 'BoundarySetup': FakeBoundary(),
                        'Solutions': FakeSolutions()}[name]

            def ValidateDesign(self, path):
                Path(path).write_text('ok', encoding='utf-8')
                return 1

            def DeleteFullVariation(self, *args):
                pass

            def Analyze(self, *args):
                if not changes:
                    raise AssertionError('必须先应用变量再求解')

            def ExportConvergence(self, *args):
                Path(args[2]).write_text(CONVERGENCE, encoding='utf-8')

            def SetActiveEditor(self, name):
                return FakeEditor()

        class FakeProject:
            def GetName(self):
                return 'input'

            def SetActiveDesign(self, name):
                return FakeDesign()

            def Save(self):
                pass

        class FakeDesktop:
            def GetTempDirectory(self):
                return str(script_dir)

            def GetVersion(self):
                return '2024.1'

            def OpenProject(self, path):
                return FakeProject()

            def CloseProject(self, name):
                pass

            def GetMessages(self, *args):
                return ['completed']

        system_mod = types.ModuleType('System')
        diag_mod = types.ModuleType('System.Diagnostics')
        diag_mod.Stopwatch = FakeStopwatch
        system_mod.Diagnostics = diag_mod
        script_env_mod = types.ModuleType('ScriptEnv')
        script_env_mod.Initialize = lambda app: None

        def py2_open(path, mode='r', *args, **kwargs):
            handle = open(path, mode, *args, **kwargs)
            if 'w' in mode and 'b' not in mode:
                class _CompatWriter:
                    def __init__(self, inner):
                        self._inner = inner

                    def write(self, data):
                        if isinstance(data, bytes):
                            data = data.decode('utf-8')
                        return self._inner.write(data)

                    def __enter__(self):
                        return self

                    def __exit__(self, *exc):
                        return self._inner.__exit__(*exc)

                    def __getattr__(self, attr):
                        return getattr(self._inner, attr)

                return _CompatWriter(handle)
            return handle

        with patch.dict(sys.modules, {
            'System': system_mod,
            'System.Diagnostics': diag_mod,
            'ScriptEnv': script_env_mod,
        }):
            executed = runpy.run_path(str(target_script), init_globals={
                'oDesktop': FakeDesktop(),
                'unicode': str,
                'open': py2_open,
            })
        self.assertTrue(executed['same_quantity']('1mm', '.001m'))
        self.assertFalse(executed['same_quantity']('1mm', '2mm'))
        self.assertFalse(executed['same_quantity']('1mm', '1GHz'))

        report = json.loads((script_dir / 'result.json').read_text(encoding='utf-8'))
        self.assertTrue(report['success'], report.get('error'))
        self.assertEqual(report['applied_variables'], {'length': '2mm'})
        self.assertEqual(changes[0][1][2], ['NAME:ChangedProps', ['NAME:length', 'Value:=', '2mm']])
        timings = report['timings']
        self.assertEqual(timings['clock'], 'System.Diagnostics.Stopwatch')
        self.assertEqual(set(timings['stages'].keys()), set(AEDT_ALL_STAGES))
        self.assertEqual(timings['completed_stages'], list(AEDT_ALL_STAGES))
        self.assertNotIn('failed_stage', timings)
        _assert_finite_non_negative(self, timings['stages'])
        _assert_finite_non_negative(self, {'total': timings['total']})

        # 未传变量覆盖的参数化工程，批处理后仍按标称变体导出，不写入设计属性。
        (script_dir / 'request.json').write_text(json.dumps(dict(design='HFSSDesign1',
            setup='Setup1', sweep='Sweep1', outputs=['touchstone', 'convergence'], cores=4)), encoding='utf-8')
        changes.clear()
        diag_mod.ProcessStartInfo = lambda *args: types.SimpleNamespace()
        diag_mod.Process = types.SimpleNamespace(
            GetCurrentProcess=lambda: types.SimpleNamespace(MainModule=types.SimpleNamespace(FileName='ansysedt.exe')),
            Start=lambda info: types.SimpleNamespace(WaitForExit=lambda: None, ExitCode=0))
        with patch.dict(sys.modules, {'System': system_mod, 'System.Diagnostics': diag_mod, 'ScriptEnv': script_env_mod}):
            batch = runpy.run_path(str(target_script), init_globals={
                'oDesktop': FakeDesktop(), 'unicode': str, 'open': py2_open})['result']
        self.assertTrue(batch['success'], batch.get('error'))
        self.assertEqual(batch['variation'], "length='2mm'")
        self.assertEqual(changes, [])
        nominal = "$loss='0' length='2mm' unused='1in'"
        solved = "$loss='0' length='2mm'"
        variation = executed['export_variation']
        self.assertEqual(variation(nominal, [solved], {'length':'2mm'}), solved)
        self.assertEqual(variation(nominal, [solved], {'unused':'1in'}), nominal)
        for wrong in [["length='3mm'"], [solved, batch['variation']], [''], ["length='2mm' junk"]]:
            self.assertEqual(variation(nominal, wrong, {}), nominal)

        # 再验证脚本阶段失败时不伪造未执行阶段，且仍统计 close_project 与 total。
        fail_dir = self.root / 'script_fail'
        fail_dir.mkdir()
        fail_script = fail_dir / 'run.py'
        fail_script.write_text(source, encoding='utf-8')
        (fail_dir / 'request.json').write_text(json.dumps({
            'design': 'HFSSDesign1',
            'setup': 'Setup1',
            'sweep': 'Sweep1',
            'outputs': ['touchstone'],
        }), encoding='utf-8')

        class FailingDesign(FakeDesign):
            def ValidateDesign(self, path):
                return 0

        class FailingProject(FakeProject):
            def SetActiveDesign(self, name):
                return FailingDesign()

        class FailingDesktop(FakeDesktop):
            def OpenProject(self, path):
                return FailingProject()

        with patch.dict(sys.modules, {
            'System': system_mod,
            'System.Diagnostics': diag_mod,
            'ScriptEnv': script_env_mod,
        }):
            runpy.run_path(str(fail_script), init_globals={
                'oDesktop': FailingDesktop(),
                'unicode': str,
                'open': py2_open,
            })

        fail_report = json.loads((fail_dir / 'result.json').read_text(encoding='utf-8'))
        self.assertFalse(fail_report['success'])
        fail_timings = fail_report['timings']
        self.assertEqual(fail_timings['failed_stage'], 'validate_design')
        self.assertEqual(set(fail_timings['stages'].keys()),
                         {'initialize', 'open_project', 'validate_design', 'close_project'})
        self.assertEqual(fail_timings['completed_stages'], ['initialize', 'open_project', 'close_project'])
        _assert_finite_non_negative(self, fail_timings['stages'])
        _assert_finite_non_negative(self, {'total': fail_timings['total']})


if __name__ == '__main__':
    unittest.main()

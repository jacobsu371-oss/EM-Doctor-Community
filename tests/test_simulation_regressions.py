"""针对审查发现的任务生命周期与仿真结果验证回归测试。"""
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from backend.engines.base import SolverEngine, SolverExecutionError, SolverResult, registry
from backend.engines.adapters import HFSSParams
from backend.engines.hfss_native import read_convergence, run_hfss, validate_exports
from backend.jobs import JobManager
from backend.solvers.touchstone import parse_touchstone


NETWORK = '# GHz S DB R 50\n1 -10 0\n2 -20 0\n3 -12 0\n'
CONVERGENCE = 'Criterion : Max Mag. Delta S\nTarget : 0.02\nCurrent : 0.013\nConverged : Yes\n'


class TouchstoneTests(unittest.TestCase):
    def test_bad_data_is_rejected_before_db_conversion(self):
        for invalid in ('nan', 'inf', '-inf', 'invalid'):
            for fmt in ('DB', 'MA', 'RI'):
                with self.subTest(invalid=invalid, fmt=fmt):
                    text = '# GHz S %s R 50\n1 %s 0\n2 0.1 0\n3 0.1 0' % (fmt, invalid)
                    with self.assertRaises(ValueError):
                        parse_touchstone(text)

    def test_unsupported_and_truncated_formats(self):
        samples = [NETWORK + '4 -20', NETWORK.replace('S DB', 'Y DB'),
                   '[Version] 2.0\n' + NETWORK, NETWORK.replace('R 50', 'R nan'),
                   NETWORK.replace('2 -20', '1 -20')]
        for sample in samples:
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                parse_touchstone(sample)
        with self.assertRaises(ValueError):
            parse_touchstone(NETWORK, 'data.s3p')

    def test_two_port_continuations_and_unused_entries(self):
        text = '# MHz S RI R 50\n'
        for frequency in (1000, 2000, 3000):
            text += '%s 0.1 0 0.9 0\n0.9 0 0.1 0\n' % frequency
        result = parse_touchstone(text, 'sample.S2P')
        self.assertEqual(result['n_points'], 3)
        self.assertEqual(result['f_min_ghz'], 1)
        with self.assertRaises(ValueError):
            parse_touchstone(text.replace('0.9 0 0.1 0', '0.9 0 nan 0'), 'sample.s2p')

    def test_default_header_options(self):
        result = parse_touchstone('# MHz\n1000 0.1 0\n2000 0.1 0\n3000 0.1 0')
        self.assertEqual(result['f_min_ghz'], 1)
        self.assertEqual(result['fmt'], 'MA')

    def test_synthetic_two_port_sweep(self):
        rows = ['# MHz S RI R 50']
        rows.extend(f'{n} 0.1 0 0.8 0 0.8 0 0.1 0' for n in range(100, 1101, 10))
        result = parse_touchstone('\n'.join(rows), 'demo.s2p')
        self.assertEqual(result['n_points'], 101)
        self.assertAlmostEqual(result['f_max_ghz'], 1.1)


class ResultTests(unittest.TestCase):
    def setUp(self):
        from backend.engines import hfss_native
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / 'temp'
        class FakeGuard:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def launch(self, command, **kwargs):
                process = hfss_native.subprocess.Popen(command, **kwargs)
                process.pid = 123
                return process
        for target, value in (('backend.engines.hfss_native.ProcessGuard', FakeGuard),
                              ('backend.engines.hfss_native.temp_root', lambda: self.root),
                              ('backend.engines.hfss_recovery.temp_root', lambda: self.root)):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_convergence_evidence(self):
        self.assertIs(read_convergence(CONVERGENCE)['converged'], True)
        self.assertIs(read_convergence(CONVERGENCE + CONVERGENCE.replace('Yes', 'No'))['converged'], False)
        self.assertIs(read_convergence(CONVERGENCE.replace('0.013', '0.03'))['converged'], False)
        for text in ('Converged : Yes', '未知格式', CONVERGENCE.replace('0.013', '--'), CONVERGENCE.replace('0.02', '1e309')):
            with self.subTest(text=text):
                self.assertIsNone(read_convergence(text)['converged'])
        self.assertIsNone(read_convergence(CONVERGENCE + 'Criterion : Second\nTarget : 0.02')['converged'])

    def test_requested_exports_are_required_and_contained(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / 'solver.log').write_text('log')
            with self.assertRaises(ValueError):
                validate_exports(folder, {'exports': ['solver.log']}, ['touchstone'])
            with self.assertRaises(ValueError):
                validate_exports(folder, {'exports': ['../outside.log']}, [])
            (folder / 'NETWORK.S1P').write_text(NETWORK)
            self.assertEqual(validate_exports(folder, {'exports': ['NETWORK.S1P']}, ['touchstone']), ['NETWORK.S1P'])

    def test_output_options_cannot_be_empty_or_duplicate(self):
        for outputs in ([], ['touchstone', 'touchstone']):
            with self.assertRaises(ValueError):
                HFSSParams(project='x.aedt', design='x', setup='x', outputs=outputs)

    def test_failed_native_run_keeps_artifacts(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            source = folder / 'source.aedt'
            source.write_text('source')
            def native_process(command, **kwargs):
                target = kwargs['cwd']
                (target / 'result.json').write_text(json.dumps({'success': True, 'exports': ['solver.log']}))
                (target / 'solver.log').write_text('diagnostic')
                return Mock(wait=Mock(return_value=0), poll=Mock(return_value=0))
            with patch('backend.engines.hfss_native.ARTIFACT_DIR', folder / 'artifacts'), patch(
                    'backend.engines.hfss_native.find_hfss', return_value=Path(sys.executable)), patch(
                    'backend.engines.hfss_native.subprocess.Popen', side_effect=native_process):
                with self.assertRaises(SolverExecutionError) as failure:
                    run_hfss(dict(project=str(source), outputs=['touchstone']))
            artifacts = {item['name'] for item in failure.exception.result['artifacts']}
            self.assertTrue({'failure.json', 'result.json', 'solver.log'} <= artifacts)
            self.assertNotIn(str(folder), str(failure.exception))

    def test_unexpected_wait_error_terminates_process(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'source.aedt'
            source.write_text('source')
            process = Mock(wait=Mock(side_effect=OSError('wait failed')), poll=Mock(return_value=None))
            with patch('backend.engines.hfss_native.ARTIFACT_DIR', root / 'artifacts'), patch(
                    'backend.engines.hfss_native.find_hfss', return_value=Path(sys.executable)), patch(
                    'backend.engines.hfss_native.subprocess.Popen', return_value=process), patch(
                    'backend.engines.hfss_native.terminate_process') as terminate:
                with self.assertRaises(SolverExecutionError):
                    run_hfss(dict(project=str(source), outputs=['solver_log']))
                terminate.assert_called_once()

    def test_timeout_keeps_failure_artifacts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'source.aedt'
            source.write_text('source')
            process = Mock(wait=Mock(side_effect=subprocess.TimeoutExpired('hfss', 30)), poll=Mock(return_value=None))
            with patch('backend.engines.hfss_native.ARTIFACT_DIR', root / 'artifacts'), patch(
                    'backend.engines.hfss_native.find_hfss', return_value=Path(sys.executable)), patch(
                    'backend.engines.hfss_native.subprocess.Popen', return_value=process), patch(
                    'backend.engines.hfss_native.terminate_process') as terminate:
                with self.assertRaises(SolverExecutionError) as failure:
                    run_hfss(dict(project=str(source), outputs=['solver_log']))
                terminate.assert_called_once()
                self.assertIn('process.log', {artifact['name'] for artifact in failure.exception.result['artifacts']})

    def test_result_diagnostics_match_convergence_state(self):
        for state, expected in (('Yes', 'converged'), ('No', 'not_converged'), ('Unknown', 'unconfirmed')):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = root / 'source.aedt'
                source.write_text('source')
                def native_process(command, **kwargs):
                    target = kwargs['cwd']
                    (target / 'result.json').write_text(json.dumps(dict(success=True,
                        project_saved=True, exports=['convergence.conv'])))
                    (target / 'convergence.conv').write_text(CONVERGENCE.replace('Yes', state))
                    return Mock(wait=Mock(return_value=0), poll=Mock(return_value=0))
                with patch('backend.engines.hfss_native.ARTIFACT_DIR', root / 'artifacts'), patch(
                        'backend.engines.hfss_native.find_hfss', return_value=Path(sys.executable)), patch(
                        'backend.engines.hfss_native.subprocess.Popen', side_effect=native_process):
                    result = run_hfss(dict(project=str(source), outputs=['convergence']))
                self.assertEqual(result.summary['convergence_status'], expected)
                self.assertEqual(result.summary['validation_status'] == 'failed', state == 'No')
                self.assertIs(result.summary['accuracy_verified'], False)

    def test_artifact_endpoint_case_and_path_boundaries(self):
        from uuid import UUID
        from fastapi import HTTPException
        from backend.routers.jobs import simulation_artifact
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            identifier = UUID('00000000-0000-0000-0000-000000000001')
            folder = root / str(identifier)
            folder.mkdir()
            (folder / 'NETWORK.S1P').write_text(NETWORK)
            with patch('backend.routers.jobs.ARTIFACT_DIR', root):
                self.assertEqual(simulation_artifact(identifier, 'NETWORK.S1P').filename, 'NETWORK.S1P')
                with self.assertRaises(HTTPException):
                    simulation_artifact(identifier, '../outside.s1p')


class QueueTests(unittest.TestCase):
    def test_failed_job_retains_engine_diagnostics(self):
        class FailingEngine(SolverEngine):
            name = 'test-failing-review'
            def run(self, params):
                raise SolverExecutionError('failed', summary={'run_id': 'test-run'},
                    artifacts=[{'name': 'failure.json', 'url': '/api/simulation-artifacts/test-run/failure.json'}])
        registry.register(FailingEngine())
        with tempfile.TemporaryDirectory() as temporary:
            manager = JobManager(Path(temporary) / 'jobs.db')
            try:
                job = manager.submit(FailingEngine.name, {})
                deadline = time.monotonic() + 3
                while manager.get(job['id'])['status'] in ('queued', 'running') and time.monotonic() < deadline:
                    time.sleep(.01)
                record = manager.get(job['id'])
                self.assertEqual(record['status'], 'failed')
                self.assertEqual(record['result']['summary']['run_id'], 'test-run')
                self.assertEqual(record['result']['artifacts'][0]['name'], 'failure.json')
                self.assertEqual(record['result']['diagnostics'][0]['code'], 'SOLVER_FAILED')
            finally:
                manager.close()

    def test_second_process_cannot_take_over_database(self):
        with tempfile.TemporaryDirectory() as temporary:
            manager = JobManager(Path(temporary) / 'jobs.db')
            manager.start()
            try:
                manager._save(dict(id='active', status='running'))
                code = 'from backend.jobs import JobManager; import sys; m=JobManager(sys.argv[1]); m.start()'
                result = subprocess.run([sys.executable, '-c', code, str(manager.path)], capture_output=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(manager.get('active')['status'], 'running')
            finally:
                manager.close()
            other = JobManager(manager.path)
            other.start()
            other.close()

    def test_shutdown_rejects_submissions_and_preserves_queued_jobs(self):
        release = threading.Event()
        two_started = threading.Event()
        counts = []
        count_lock = threading.Lock()
        class BlockingEngine(SolverEngine):
            name = 'test-blocking-review'
            def run(self, params):
                with count_lock:
                    counts.append(1)
                    if len(counts) >= 2:
                        two_started.set()
                if not release.wait(5):
                    raise RuntimeError('test timed out')
                return SolverResult('completed')
        registry.register(BlockingEngine())
        with tempfile.TemporaryDirectory() as temporary:
            manager = JobManager(Path(temporary) / 'jobs.db')
            jobs = [manager.submit(BlockingEngine.name, {}) for _ in range(5)]
            try:
                self.assertTrue(two_started.wait(2))
                shutdown = threading.Thread(target=manager.close)
                shutdown.start()
                deadline = time.monotonic() + 2
                while manager.state != 'closing' and time.monotonic() < deadline:
                    time.sleep(.01)
                with self.assertRaises(RuntimeError):
                    manager.submit(BlockingEngine.name, {})
                with self.assertRaises(RuntimeError):
                    manager.start()
            finally:
                release.set()
                manager.close()
            shutdown.join(timeout=3)
            self.assertFalse(shutdown.is_alive())
            self.assertEqual([manager.get(job['id'])['status'] for job in jobs].count('queued'), 3)
            self.assertIsNone(manager.executor)
            resumed = JobManager(manager.path)
            resumed.start()
            deadline = time.monotonic() + 3
            while any(resumed.get(job['id'])['status'] != 'completed' for job in jobs) and time.monotonic() < deadline:
                time.sleep(.01)
            resumed.close()
            self.assertEqual(len(counts), 5)


if __name__ == '__main__':
    unittest.main()

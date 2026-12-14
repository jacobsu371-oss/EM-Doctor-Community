"""任务队列连接复用、双执行器调度与关闭持久化回归测试。"""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.engines.base import SolverEngine, SolverResult, registry
from backend.jobs import JobManager


class JobSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.artifacts_dir = self.root / 'artifacts'
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        patcher = patch('backend.engines.hfss_native.ARTIFACT_DIR', self.artifacts_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self._registered = []

    def _register_engine(self, engine):
        registry.register(engine)
        self._registered.append(engine.name)
        self.addCleanup(lambda name=engine.name: registry._items.pop(name, None))

    def _wait_until(self, predicate, timeout=3.0, message='等待条件超时'):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail(message)

    def test_industrial_blocking_and_queued_allows_local_completion(self):
        first_started = threading.Event()
        release_first = threading.Event()
        industrial_runs = []

        class BlockingIndustrialEngine(SolverEngine):
            name = 'test-sched-industrial-blocking'
            kind = 'industrial'

            def run(self, params):
                idx = params['idx']
                industrial_runs.append(idx)
                if idx == 1:
                    first_started.set()
                    if not release_first.wait(5):
                        raise RuntimeError('industrial test timed out')
                return SolverResult('completed', summary={'idx': idx})

        class FastLocalEngine(SolverEngine):
            name = 'test-sched-local-fast'
            kind = 'local'

            def run(self, params):
                return SolverResult('completed', summary={'tag': params['tag']})

        self._register_engine(BlockingIndustrialEngine())
        self._register_engine(FastLocalEngine())

        manager = JobManager(self.root / 'jobs.db')
        try:
            ind1 = manager.submit(BlockingIndustrialEngine.name, {'idx': 1})
            self.assertTrue(first_started.wait(2))
            ind2 = manager.submit(BlockingIndustrialEngine.name, {'idx': 2})
            local_job = manager.submit(FastLocalEngine.name, {'tag': 'fast'})

            self._wait_until(
                lambda: manager.get(local_job['id'])['status'] == 'completed',
                message='local 任务应在 industrial 阻塞与排队期间完成',
            )
            self.assertEqual(manager.get(ind1['id'])['status'], 'running')
            self.assertEqual(manager.get(ind2['id'])['status'], 'queued')
            self.assertEqual(industrial_runs, [1])
        finally:
            release_first.set()
            manager.close()

    def test_connection_reuse_close_get_and_reopen_persistence(self):
        first_started = threading.Event()
        release_first = threading.Event()

        class PersistedIndustrialEngine(SolverEngine):
            name = 'test-sched-industrial-persist'
            kind = 'industrial'

            def run(self, params):
                if params.get('block') and not release_first.is_set():
                    first_started.set()
                    if not release_first.wait(5):
                        raise RuntimeError('industrial persist test timed out')
                return SolverResult('completed', summary={'seq': params['seq']})

        class PersistedLocalEngine(SolverEngine):
            name = 'test-sched-local-persist'
            kind = 'local'

            def run(self, params):
                return SolverResult('completed', summary={'seq': params['seq']})

        self._register_engine(PersistedIndustrialEngine())
        self._register_engine(PersistedLocalEngine())

        db_path = self.root / 'persist.db'
        manager = JobManager(db_path)
        manager.start()
        try:
            self.assertEqual(manager.executor._max_workers, 2)
            self.assertEqual(manager.industrial_executor._max_workers, 1)
            with manager.connection() as conn1:
                journal_mode = conn1.execute('PRAGMA journal_mode').fetchone()[0]
                synchronous = conn1.execute('PRAGMA synchronous').fetchone()[0]
            with manager.connection() as conn2:
                self.assertIs(conn1, conn2)
                self.assertIs(conn1, manager._conn)
            self.assertEqual(str(journal_mode).lower(), 'wal')
            self.assertEqual(synchronous, 2)

            local_job = manager.submit(PersistedLocalEngine.name, {'seq': 0})
            self._wait_until(lambda: manager.get(local_job['id'])['status'] == 'completed')

            ind1 = manager.submit(PersistedIndustrialEngine.name, {'seq': 1, 'block': True})
            self.assertTrue(first_started.wait(2))
            ind2 = manager.submit(PersistedIndustrialEngine.name, {'seq': 2, 'block': False})

            closing_thread = threading.Thread(target=manager.close)
            closing_thread.start()
            self._wait_until(lambda: manager.state == 'closing')
            # 关闭等待期间数据库连接仍保持打开，允许正在运行的任务保存终态。
            self.assertIsNotNone(manager._conn)
            release_first.set()
            closing_thread.join(timeout=3)
            self.assertFalse(closing_thread.is_alive())
        finally:
            release_first.set()
            manager.close()

        self.assertEqual(manager.state, 'closed')
        self.assertIsNone(manager.executor)
        self.assertIsNone(manager.industrial_executor)
        self.assertIsNone(manager._conn)
        self.assertIsNone(manager.lease)

        # closed 后 get 走临时连接，不能复活队列或重建持久连接/executor/lease。
        self.assertEqual(manager.get(local_job['id'])['status'], 'completed')
        self.assertEqual(manager.get(ind1['id'])['status'], 'completed')
        self.assertEqual(manager.get(ind2['id'])['status'], 'queued')
        self.assertEqual(manager.state, 'closed')
        self.assertIsNone(manager._conn)
        self.assertIsNone(manager.executor)
        self.assertIsNone(manager.industrial_executor)
        self.assertIsNone(manager.lease)

        with self.assertRaises(RuntimeError):
            manager.submit(PersistedLocalEngine.name, {'seq': 3})
        with self.assertRaises(RuntimeError):
            manager.start()

        reopened = JobManager(db_path)
        reopened.start()
        try:
            self._wait_until(
                lambda: reopened.get(ind2['id'])['status'] == 'completed',
                message='重开后 queued industrial 任务应恢复并完成',
            )
            self.assertEqual(reopened.get(local_job['id'])['status'], 'completed')
            self.assertEqual(reopened.get(ind1['id'])['status'], 'completed')
        finally:
            reopened.close()

    def test_startup_failure_releases_db_and_lease(self):
        db_path = self.root / 'startup_fail.db'
        manager = JobManager(db_path)
        with patch('backend.engines.hfss_recovery.recover_runs', side_effect=RuntimeError('recover failed')):
            with self.assertRaises(RuntimeError):
                manager.start()

        self.assertEqual(manager.state, 'new')
        self.assertIsNone(manager._conn)
        self.assertIsNone(manager.lease)
        self.assertIsNone(manager.executor)
        self.assertIsNone(manager.industrial_executor)

        other = JobManager(db_path)
        other.start()
        other.close()

    def test_queue_limit_100_and_queued_cancel(self):
        first_started = threading.Event()
        release_first = threading.Event()

        class HoldIndustrialEngine(SolverEngine):
            name = 'test-sched-industrial-limit'
            kind = 'industrial'

            def run(self, params):
                if params.get('hold'):
                    first_started.set()
                    release_first.wait(5)
                return SolverResult('completed')

        self._register_engine(HoldIndustrialEngine())
        manager = JobManager(self.root / 'limit.db')
        try:
            manager.submit(HoldIndustrialEngine.name, {'hold': True})
            self.assertTrue(first_started.wait(2))
            queued = [manager.submit(HoldIndustrialEngine.name, {'hold': False}) for _ in range(99)]

            with self.assertRaises(RuntimeError):
                manager.submit(HoldIndustrialEngine.name, {'hold': False})

            cancelled = manager.cancel(queued[-1]['id'])
            self.assertEqual(cancelled['status'], 'cancelled')
            self.assertEqual(manager.get(queued[-1]['id'])['status'], 'cancelled')

            replacement = manager.submit(HoldIndustrialEngine.name, {'hold': False})
            self.assertEqual(replacement['status'], 'queued')
        finally:
            release_first.set()
            manager.close()


if __name__ == '__main__':
    unittest.main()

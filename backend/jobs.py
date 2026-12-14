"""单服务进程使用的持久化任务队列。"""
import json
import logging
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from uuid import UUID, uuid4

from .config import DB_PATH
from .engines import get_engine
from .engines.base import SolverExecutionError


def _now():
    return datetime.now(timezone.utc).isoformat()


class JobManager:
    def __init__(self, path=None):
        self.path = Path(path) if path else DB_PATH.with_name('simulation_jobs.db')
        self.executor = None
        self.industrial_executor = None
        self.futures = {}
        self.lock = RLock()
        self.state = 'new'
        self.lease = None
        self._conn = None

    def _acquire_lease(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lease = self.path.with_suffix('.lock').open('a+b')
        try:
            if lease.seek(0, 2) == 0:
                lease.write(b'\0')
                lease.flush()
            lease.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            lease.close()
            raise RuntimeError('任务数据库已由其他服务进程使用，请保持单进程运行') from exc
        self.lease = lease

    @contextmanager
    def connection(self):
        with self.lock:
            if self._conn is not None:
                with self._conn:
                    yield self._conn
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
            try:
                with conn:
                    yield conn
            finally:
                conn.close()

    def _save(self, job):
        with self.connection() as conn:
            conn.execute('INSERT OR REPLACE INTO jobs(id, status, document) VALUES (?, ?, ?)',
                         (job['id'], job['status'], json.dumps(job, ensure_ascii=False, allow_nan=False)))

    def _engine_kind(self, solver):
        try:
            return getattr(get_engine(solver), 'kind', 'local')
        except KeyError:
            return 'local'

    def _executor_for(self, solver):
        if self._engine_kind(solver) == 'industrial':
            return self.industrial_executor
        return self.executor

    def start(self):
        with self.lock:
            if self.state == 'closing':
                raise RuntimeError('任务队列正在关闭')
            if self.state == 'closed':
                raise RuntimeError('任务队列已关闭')
            if self.state == 'running':
                return
            self._acquire_lease()
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._conn = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
                self._conn.execute('PRAGMA journal_mode=WAL')
                self._conn.execute('PRAGMA synchronous=FULL')
                with self.connection() as conn:
                    conn.execute('CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, status TEXT NOT NULL, document TEXT NOT NULL)')
                    rows = conn.execute("SELECT document FROM jobs WHERE status IN ('queued','running')").fetchall()
                recovered = []
                from .engines.hfss_native import ARTIFACT_DIR, collect_artifacts
                from .engines.hfss_recovery import recover_runs
                recovered_runs = recover_runs(ARTIFACT_DIR)
                from .engines.optimization import interrupted_optimizations
                recovered_searches = interrupted_optimizations(ARTIFACT_DIR)
                for row in rows:
                    job = json.loads(row[0])
                    if job['status'] == 'running':
                        job.update(status='interrupted', error='服务中断，需重新提交任务', finished_at=_now())
                        if job['id'] in recovered_runs:
                            folder = recovered_runs[job['id']]
                            job['result'] = dict(summary=dict(run_id=folder.name, validation_status='interrupted'),
                                diagnostics=[dict(level='warning', code='SERVICE_INTERRUPTED', message='服务中断，保留诊断产物，请重新提交')],
                                artifacts=collect_artifacts(folder))
                        if job['id'] in recovered_searches:
                            previous = job.get('result', {}).get('artifacts', [])
                            job['result'] = recovered_searches[job['id']]
                            known = {item['url'] for item in job['result']['artifacts']}
                            job['result']['artifacts'].extend(item for item in previous if item['url'] not in known)
                        self._save(job)
                        self._remember_hfss_run(job)
                    else:
                        recovered.append(job)
                self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='em-solver')
                self.industrial_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='em-industrial')
            except Exception:
                if self.executor is not None:
                    self.executor.shutdown(wait=True, cancel_futures=True)
                    self.executor = None
                if self.industrial_executor is not None:
                    self.industrial_executor.shutdown(wait=True, cancel_futures=True)
                    self.industrial_executor = None
                if self._conn is not None:
                    self._conn.close()
                    self._conn = None
                if self.lease is not None:
                    self.lease.close()
                    self.lease = None
                raise
            self.state = 'running'
            for job in recovered:
                self.futures[job['id']] = self._executor_for(job['solver']).submit(self._run, job['id'])

    def submit(self, solver, params, *, job_id=None, project_id=None):
        params = get_engine(solver).validate_params(params)
        identifier = str(UUID(job_id)) if job_id is not None else str(uuid4())
        with self.lock:
            if self.state in ('closing', 'closed'):
                raise RuntimeError('任务队列已停止接收任务')
            self.start()
            with self.connection() as conn:
                existing = conn.execute('SELECT document FROM jobs WHERE id=?', (identifier,)).fetchone()
                if existing:
                    record = json.loads(existing[0])
                    if record['solver'] != solver or (record['params'] != params and
                            get_engine(solver).validate_params(record['params']) != params):
                        raise ValueError('任务 ID 已用于其他参数')
                    return record
                count = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
            if count >= 100:
                raise RuntimeError('任务队列已满')
            job = dict(id=identifier, solver=solver, params=params, status='queued', progress=0, created_at=_now())
            if project_id and solver in ('hfss', 'hfss-optimize'):
                job['project_id'] = project_id
            self._save(job)
            try:
                self.futures[job['id']] = self._executor_for(solver).submit(self._run, job['id'])
            except RuntimeError:
                job.update(status='failed', error='执行器已关闭', finished_at=_now())
                self._save(job)
                raise
            return job

    @staticmethod
    def _remember_hfss_run(job):
        if job.get('solver') in ('hfss', 'hfss-optimize') and job.get('project_id') and job['status'] in ('completed', 'failed', 'interrupted'):
            try:
                from .agent_store import remember_job
                remember_job(job['project_id'], job, automatic=True)
            except Exception:
                logging.exception('HFSS 运行记忆写入失败，原始任务保留 %s', job['id'])

    def _run(self, job_id):
        job = None
        try:
            with self.lock:
                job = self.get(job_id)
                # shutdown 前已被线程池领取但尚未执行的任务保持排队态。
                if self.state != 'running':
                    return
                job.update(status='running', progress=10, started_at=_now())
                self._save(job)
            from .engines.hfss_recovery import current_job
            token = current_job.set(job['id'])
            try:
                result = get_engine(job['solver']).run(job['params'])
            finally:
                current_job.reset(token)
            job.update(status=result.status, progress=100,
                       result=dict(summary=result.summary, diagnostics=result.diagnostics, artifacts=result.artifacts),
                       finished_at=_now())
            with self.lock:
                self._save(job)
        except Exception as exc:
            if job is None:
                raise
            job.pop('result', None)
            if isinstance(exc, SolverExecutionError):
                job['result'] = exc.result
            job.update(status='failed', error=str(exc), progress=100, finished_at=_now())
            with self.lock:
                self._save(job)
        finally:
            if job:
                self._remember_hfss_run(job)
            with self.lock:
                self.futures.pop(job_id, None)

    def get(self, job_id):
        with self.lock:
            if self.state == 'new':
                self.start()
            with self.connection() as conn:
                row = conn.execute('SELECT document FROM jobs WHERE id=?', (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            return json.loads(row[0])

    def cancel(self, job_id):
        with self.lock:
            job = self.get(job_id)
            if self.state != 'running':
                raise RuntimeError('只支持取消尚未开始的任务')
            future = self.futures.get(job_id)
            if job['status'] != 'queued' or future is None or not future.cancel():
                raise RuntimeError('只支持取消尚未开始的任务')
            job.update(status='cancelled', progress=100, finished_at=_now())
            self._save(job)
            self.futures.pop(job_id, None)
            return job

    def close(self):
        # 等待期间释放锁，让正在运行的线程能够保存终态，完成后再关闭数据库与租约。
        with self.lock:
            if self.state == 'closed':
                return
            self.state = 'closing'
            executor = self.executor
            industrial_executor = self.industrial_executor
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
        if industrial_executor is not None:
            industrial_executor.shutdown(wait=True, cancel_futures=True)
        with self.lock:
            self.executor = None
            self.industrial_executor = None
            self.futures.clear()
            try:
                if self._conn is not None:
                    self._conn.close()
                    self._conn = None
            finally:
                if self.lease is not None:
                    self.lease.close()
                    self.lease = None
                self.state = 'closed'


manager = JobManager()

"""方案与项目运行记忆；只保存真实记录，不把模型推测提升为工程事实。"""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from .config import DB_PATH

STATE_PATH = DB_PATH.with_name('agent_state.db')


@contextmanager
def connection():
    Path(STATE_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(STATE_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.execute('CREATE TABLE IF NOT EXISTS plans(id TEXT PRIMARY KEY, project_id TEXT NOT NULL, document TEXT NOT NULL)')
            conn.execute('CREATE TABLE IF NOT EXISTS memories(job_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, document TEXT NOT NULL, created_at TEXT NOT NULL)')
            conn.execute('CREATE INDEX IF NOT EXISTS memories_project ON memories(project_id, created_at DESC)')
            yield conn
    finally:
        conn.close()


def save_plan(project_id, prompt, proposal):
    document = dict(id=str(uuid4()), project_id=project_id, prompt=prompt, **proposal,
                    created_at=datetime.now(timezone.utc).isoformat(), job_id=None)
    with connection() as conn:
        conn.execute('INSERT INTO plans VALUES(?,?,?)',
                     (document['id'], project_id, json.dumps(document, ensure_ascii=False, allow_nan=False)))
    return document


def get_plan(plan_id):
    with connection() as conn:
        row = conn.execute('SELECT document FROM plans WHERE id=?', (plan_id,)).fetchone()
    if row is None:
        raise KeyError(plan_id)
    return json.loads(row[0])


def link_job(plan_id, job_id):
    with connection() as conn:
        row = conn.execute('SELECT document FROM plans WHERE id=?', (plan_id,)).fetchone()
        if row is None:
            raise KeyError(plan_id)
        document = json.loads(row[0])
        document['job_id'] = job_id
        conn.execute('UPDATE plans SET document=? WHERE id=?',
                     (json.dumps(document, ensure_ascii=False, allow_nan=False), plan_id))


def remember_job(project_id, job, *, automatic=False):
    if job['status'] in ('queued', 'running'):
        return None
    result = job.get('result', {})
    summary = dict(result.get('summary') or {})
    # 大型波形在任务记录中保留；记忆仅收录紧凑证据，防止撑满上下文。
    summary.pop('snapshots', None)
    summary.pop('trials', None)
    document = dict(job_id=job['id'], solver=job['solver'], params=job['params'], status=job['status'],
        summary=summary, diagnostics=result.get('diagnostics', []), artifacts=result.get('artifacts', []),
        error=job.get('error'), accuracy_verified=summary.get('accuracy_verified') is True,
        evidence_level=('basic_checks' if summary.get('validation_status') == 'passed_basic_checks'
                        else 'execution_record'), finished_at=job.get('finished_at'))
    if automatic:
        document['local_only'] = True
    with connection() as conn:
        # 报告可能先于后台写入，保留已生成的报告。
        statement = 'INSERT OR IGNORE' if automatic else 'INSERT OR REPLACE'
        conn.execute(statement + ' INTO memories VALUES(?,?,?,?)', (job['id'], project_id,
            json.dumps(document, ensure_ascii=False, allow_nan=False),
            job.get('finished_at') or datetime.now(timezone.utc).isoformat()))
    return document


def memories(project_id, limit=5, *, for_model=False):
    with connection() as conn:
        clause = " AND json_extract(document,'$.local_only') IS NULL" if for_model else ''
        rows = conn.execute('SELECT document FROM memories WHERE project_id=?' + clause + ' ORDER BY created_at DESC LIMIT ?',
                            (project_id, max(1, min(int(limit), 20)))).fetchall()
    return [json.loads(row[0]) for row in rows]

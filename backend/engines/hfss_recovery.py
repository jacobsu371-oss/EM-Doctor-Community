"""临时文件采用会话配置，不改 AEDT 全局设置；崩溃后按任务日志补偿清理。"""
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time
from uuid import UUID
from contextvars import ContextVar

current_job = ContextVar('simulation_job_id', default=None)


class FileLease:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = path.open('a+b')
        try:
            if self.stream.seek(0, 2) == 0:
                self.stream.write(b'\0')
                self.stream.flush()
            self.stream.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.stream.close()
            raise

    def close(self):
        self.stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def temp_root():
    configured = os.environ.get('EM_HFSS_TEMP_ROOT')
    root = Path(configured) if configured else Path(os.environ.get('PUBLIC', tempfile.gettempdir())) / 'EM-Doctor-Community' / 'temp'
    root = root.resolve()
    if not root.is_absolute() or any(ord(c) > 127 or c in "'\r\n" for c in str(root)):
        raise ValueError('EM_HFSS_TEMP_ROOT 必须为可写 ASCII 路径，不能含单引号或换行')
    return root


def write_runtime(folder, document):
    target = folder / 'runtime.json'
    pending = folder / 'runtime.pending'
    pending.write_text(json.dumps(document, ensure_ascii=True), encoding='ascii')
    pending.replace(target)


def cleanup_temp(folder):
    # 只移除当前配置根目录下、名称等于本任务 UUID 的目录；不根据日志中的任意路径删除。
    identifier = str(UUID(folder.name))
    root = temp_root()
    target = root / ('emdoctor-' + identifier)
    if target.is_symlink() or (hasattr(target, 'is_junction') and target.is_junction()):
        raise ValueError('拒绝清理链接临时目录')
    if target.resolve().parent != root:
        raise ValueError('临时目录越界')

    def remove_readonly(function, path, error):
        candidate = Path(path)
        resolved = candidate.resolve()
        if (not isinstance(error, PermissionError) or not resolved.is_relative_to(target.resolve())
                or candidate.is_symlink() or (hasattr(candidate, 'is_junction') and candidate.is_junction())):
            raise error
        # restored_files 可能继承只读属性；仅调整已经验证属于本任务的临时副本。
        candidate.chmod(stat.S_IREAD | stat.S_IWRITE)
        function(path)

    for attempt in range(20):
        try:
            if target.exists():
                if sys.version_info >= (3, 12):
                    shutil.rmtree(target, onexc=remove_readonly)
                else:
                    shutil.rmtree(target, onerror=lambda f, p, info: remove_readonly(f, p, info[1]))
            return
        except OSError:
            if attempt == 19:
                raise
            time.sleep(.25)


def archive_working(working, folder, retries=10, delay=0.2):
    """先抢救顶层诊断与结果文件，再带重试归档工程目录并跳过 AEDT 草稿与锁文件。"""
    top_error = None
    for path in working.iterdir():
        if path.is_file() and not path.is_symlink() and path.suffix.lower() in ('.json', '.log', '.conv', '.s1p', '.s2p'):
            for attempt in range(retries):
                try:
                    shutil.copy2(path, folder / path.name)
                    break
                except OSError as exc:
                    if attempt == retries - 1:
                        top_error = top_error or exc
                    else:
                        time.sleep(delay)
    ignore = shutil.ignore_patterns('_aedt_temp', '*.lock')
    for attempt in range(retries):
        try:
            shutil.copytree(working, folder / 'native', dirs_exist_ok=True, ignore=ignore)
            break
        except (OSError, shutil.Error):
            if attempt == retries - 1:
                raise
            time.sleep(delay)
    if top_error is not None:
        raise top_error


def recover_runs(artifact_root):
    recovered = {}
    if not artifact_root.exists():
        return recovered
    for marker in artifact_root.glob('*/runtime.json'):
        folder = marker.parent
        try:
            UUID(folder.name)
            if folder.is_symlink() or (hasattr(folder, 'is_junction') and folder.is_junction()):
                continue
            lease = FileLease(folder / 'runtime.lock')
        except (OSError, ValueError):
            continue  # 仍在执行的任务不触碰。
        with lease:
            record = {}
            try:
                record = json.loads(marker.read_text(encoding='ascii'))
                if not isinstance(record, dict):
                    record = {}
                    raise ValueError('恢复日志不是 JSON 对象')
                if record.get('state') == 'cleaned':
                    if record.get('job_id'):
                        recovered[record['job_id']] = folder
                    continue
                if record.get('temp_root') != str(temp_root()):
                    raise ValueError('临时根目录配置已变更，恢复原 EM_HFSS_TEMP_ROOT 后重启以清理')
                working = temp_root() / ('emdoctor-' + str(UUID(folder.name)))
                if working.is_symlink() or (hasattr(working, 'is_junction') and working.is_junction()):
                    raise ValueError('拒绝读取链接工作目录')
                if working.is_dir():
                    archive_working(working, folder)
                cleanup_temp(folder)
                record.update(state='cleaned', recovered=True)
                write_runtime(folder, record)
                if record.get('job_id'):
                    recovered[record['job_id']] = folder
            except (OSError, shutil.Error, ValueError) as exc:
                # 清理失败仍保留标记，下次启动重试，队列中的任务保持 interrupted。
                record.update(state='cleanup_pending', cleanup_error=str(exc))
                write_runtime(folder, record)
                recovered[record.get('job_id') or folder.name] = folder
    return recovered

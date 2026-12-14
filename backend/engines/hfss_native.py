"""HFSS 原生批处理适配器，无额外 Python SDK 依赖。"""
from contextlib import ExitStack, contextmanager
import json
import cmath
import re
import math
import os
from pathlib import Path
import shutil
import stat
import subprocess
from threading import Lock
import time
from uuid import uuid4

from ..config import DATA_DIR
from ..solvers.touchstone import parse_touchstone
from .base import SolverResult, SolverExecutionError
from .process_guard import ProcessGuard
from .hfss_recovery import FileLease, temp_root, write_runtime, cleanup_temp, archive_working, current_job

ARTIFACT_DIR = DATA_DIR / 'simulations'
HFSS_LOCK = Lock()

_TIMING_SCOPE = {
    'additive': False,
    'nested': True,
    'host_process_wait_includes_aedt': True,
    'host_process_launch_is_spawn_only': True,
    'description': (
        'host.process_wait 包含 AEDT 进程启动与脚本执行（不等同纯求解），与 aedt 各阶段为嵌套时间不可相加；'
        'host.process_launch 仅为创建进程调用耗时，不代表 AEDT 就绪时间。'
    ),
}


def _sanitize_ms(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0.0:
        return None
    return round(number, 6)


class _HostTimingRecorder:
    def __init__(self, clock=time.perf_counter):
        self._clock = clock
        self._total_start = clock()
        self._stages = {}
        self._completed = []
        self._failed = None
        self._total = None

    @contextmanager
    def stage(self, name):
        start = self._clock()
        try:
            yield
        except BaseException:
            elapsed = _sanitize_ms((self._clock() - start) * 1000.0)
            if elapsed is not None:
                self._stages[name] = elapsed
            if self._failed is None:
                self._failed = name
            raise
        else:
            elapsed = _sanitize_ms((self._clock() - start) * 1000.0)
            if elapsed is not None:
                self._stages[name] = elapsed
            self._completed.append(name)

    def finish(self):
        if self._total is None:
            elapsed = _sanitize_ms((self._clock() - self._total_start) * 1000.0)
            self._total = 0.0 if elapsed is None else elapsed
        payload = {
            'clock': 'time.perf_counter',
            'stages': dict(self._stages),
            'completed_stages': list(self._completed),
            'total': self._total,
        }
        if self._failed is not None:
            payload['failed_stage'] = self._failed
        return payload


def _extract_aedt_timings(report):
    if not isinstance(report, dict):
        return None
    raw = report.get('timings')
    if not isinstance(raw, dict):
        return None
    stages = {}
    raw_stages = raw.get('stages')
    if isinstance(raw_stages, dict):
        for name, value in raw_stages.items():
            if isinstance(name, str):
                cleaned = _sanitize_ms(value)
                if cleaned is not None:
                    stages[name] = cleaned
    aedt = {'stages': stages}
    if isinstance(raw.get('clock'), str):
        aedt['clock'] = raw['clock']
    raw_completed = raw.get('completed_stages')
    if isinstance(raw_completed, list):
        aedt['completed_stages'] = [name for name in raw_completed if isinstance(name, str)]
    total = _sanitize_ms(raw.get('total'))
    if total is not None:
        aedt['total'] = total
    if isinstance(raw.get('failed_stage'), str):
        aedt['failed_stage'] = raw['failed_stage']
    return aedt


def _read_aedt_timings_from_folder(folder):
    marker = folder / 'result.json'
    if not marker.is_file():
        return None
    try:
        report = json.loads(marker.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return None
    return _extract_aedt_timings(report)


def _build_timings(host_recorder, aedt_timings=None):
    return {
        'unit': 'ms',
        'host': host_recorder.finish(),
        'aedt': aedt_timings,
        'scope': dict(_TIMING_SCOPE),
    }


def profile_evidence(folder):
    """只解析本次副本的 HFSS profile，格式不明或有多个记录时不推断核心数。"""
    try:
        paths = list((folder / 'native' / 'input.aedtresults').rglob('*.profile'))
        if len(paths) != 1 or paths[0].is_symlink():
            return {}
        result = {}
        with paths[0].open(encoding='utf-8', errors='replace') as stream:
            for line in stream:
                line = line.replace("\\", "")
                if "ProfileItem('Machine'," in line:
                    match = re.search(r"'Cores', (\d+)", line)
                    if match:
                        result['machine_cores'] = int(match[1])
                if "Name='Frequency Sweep'" in line:
                    result['sweep_started'] = True
                if 'Interpolating HFSS Frequency Sweep' in line:
                    match = re.search(r'up to (\d+) frequencies in parallel', line)
                    if match:
                        result['parallel_frequency_limit'] = int(match[1])
                    elif "Interpolating HFSS Frequency Sweep')" in line:
                        result['parallel_frequency_limit'] = 1
                if "ProfileItem('Frequency Sweep'," in line and 'Elapsed Time' in line:
                    result['sweep_summary_present'] = True
        return result
    except OSError:
        return {}


def find_hfss():
    candidates = []
    if os.environ.get('EM_HFSS_EXE'):
        candidates.append(Path(os.environ['EM_HFSS_EXE']))
    for name, value in os.environ.items():
        if name.startswith('ANSYSEM_ROOT'):
            candidates.append(Path(value) / 'ansysedt.exe')
    if os.name == 'nt':
        import winreg
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                        r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall', 0, winreg.KEY_READ | view) as root:
                    for index in range(winreg.QueryInfoKey(root)[0]):
                        with winreg.OpenKey(root, winreg.EnumKey(root, index)) as key:
                            try:
                                name = winreg.QueryValueEx(key, 'DisplayName')[0]
                                if 'Electromagnetics Suite' in name:
                                    uninstall = winreg.QueryValueEx(key, 'UninstallString')[0]
                                    directory = uninstall.split('Uninstall.exe')[0].strip('" ')
                                    candidates.append(Path(directory) / 'AnsysEM' / 'ansysedt.exe')
                            except OSError:
                                continue
            except OSError:
                continue
    return next((path for path in candidates if path.is_file()), None)


def run_hfss(params):
    folder = ARTIFACT_DIR / str(uuid4())
    folder.mkdir(parents=True)
    host = _HostTimingRecorder()
    try:
        return _run_hfss(params, folder, host=host)
    except Exception as exc:
        import traceback
        try:
            (folder / 'failure.json').write_text(json.dumps(dict(error=traceback.format_exc()),
                ensure_ascii=False), encoding='utf-8')
        except OSError:
            pass
        timings_payload = None
        try:
            aedt_timings = _read_aedt_timings_from_folder(folder)
            timings_payload = _build_timings(host, aedt_timings)
            (folder / 'timings.json').write_text(
                json.dumps(timings_payload, ensure_ascii=False, indent=2), encoding='utf-8')
        except Exception:
            if timings_payload is None:
                try:
                    timings_payload = _build_timings(host, None)
                except Exception:
                    timings_payload = None
        summary = dict(run_id=folder.name, validation_status='failed')
        if isinstance(exc, TimeoutError):
            profile = profile_evidence(folder)
            summary['hfss_profile'] = profile
        if timings_payload is not None:
            summary['timings'] = timings_payload
        from .faults import diagnose
        fault = summary['fault'] = diagnose(folder, exc, summary)
        error = SolverExecutionError('HFSS 执行失败，请查看任务诊断文件（%s）' % type(exc).__name__,
            summary=summary,
            artifacts=collect_artifacts(folder))
        error.result['diagnostics'].insert(0, fault)
        raise error from exc


def _run_hfss(params, folder, host=None):
    if host is None:
        host = _HostTimingRecorder()
    identifier = folder.name
    with host.stage('project_prepare'):
        executable = find_hfss()
        if executable is None:
            raise RuntimeError('未找到 HFSS，请配置 EM_HFSS_EXE')
        source = Path(params['project']).resolve()
        if not source.is_file() or source.suffix.lower() != '.aedt':
            raise ValueError('project 必须为存在的 .aedt 工程')
        shutil.copy2(source, folder / 'input.aedt')
        copied = folder / 'input.aedt'
        copied.chmod(copied.stat().st_mode | stat.S_IWRITE)
        restored_files = source.parent / 'restored_files'
        if restored_files.is_dir():
            shutil.copytree(restored_files, folder / 'restored_files')
        shutil.copy2(Path(__file__).with_name('hfss_script.py'), folder / 'run.py')
        request = dict(params)
        (folder / 'request.json').write_text(json.dumps(request, ensure_ascii=True), encoding='ascii')
    with ExitStack() as locks:
        with host.stage('lock_wait'):
            locks.enter_context(HFSS_LOCK)
            locks.enter_context(FileLease(ARTIFACT_DIR / '.hfss.lock'))
            locks.enter_context(FileLease(folder / 'runtime.lock'))
        working = None
        record = None
        native_copied = False
        try:
            with ExitStack() as proc_ctx:
                with host.stage('workspace_prepare'):
                    working = temp_root() / ('emdoctor-' + identifier)
                    initial_record = dict(state='active', job_id=current_job.get(), run_id=identifier, temp_root=str(temp_root()))
                    write_runtime(folder, initial_record)  # 创建任何临时文件之前先持久化恢复记录。
                    record = initial_record
                    working.mkdir(parents=True, exist_ok=False)
                    aedt_temp = working / '_aedt_temp'
                    aedt_temp.mkdir(exist_ok=True)
                    for name in ('input.aedt', 'request.json', 'run.py'):
                        shutil.copy2(folder / name, working / name)
                    if (folder / 'restored_files').exists():
                        shutil.copytree(folder / 'restored_files', working / 'restored_files')
                    batchoptions = "'TempDirectory'='%s'" % aedt_temp.as_posix()
                    command = [str(executable), '-ng', '-batchoptions', batchoptions,
                               '-RunScriptAndExit', str(working / 'run.py')]
                    log = proc_ctx.enter_context((folder / 'process.log').open('w', encoding='utf-8'))
                    guard = proc_ctx.enter_context(ProcessGuard())
                with host.stage('process_launch'):
                    process = guard.launch(command, cwd=working, stdout=log, stderr=subprocess.STDOUT)
                try:
                    record['pid'] = process.pid
                    write_runtime(folder, record)
                    with host.stage('process_wait'):
                        try:
                            returncode = process.wait(timeout=params.get('timeout_seconds', 600))
                        except subprocess.TimeoutExpired:
                            raise TimeoutError('HFSS 执行超时')
                        finally:
                            if process.poll() is None:
                                terminate_process(process, log, guard)
                finally:
                    process.close()
        finally:
            if record is not None:
                with host.stage('archive_cleanup'):
                    # Job Object 关闭后，后代进程由内核异步回收；先抢救顶层产物，再带重试归档与清理。
                    try:
                        if working.is_dir():
                            archive_working(working, folder)
                            native_copied = True
                        cleanup_temp(folder)
                        record['state'] = 'cleaned'
                    except (OSError, shutil.Error) as exc:
                        record.update(state='cleanup_pending', cleanup_error=str(exc))
                    write_runtime(folder, record)
    with host.stage('result_validate'):
        marker = folder / 'result.json'
        if not marker.is_file():
            raise RuntimeError('HFSS 未生成结果清单，退出码 %s，诊断目录 %s' % (returncode, folder))
        report = json.loads(marker.read_text(encoding='utf-8'))
        if not isinstance(report, dict):
            raise ValueError('HFSS 结果清单必须为 JSON 对象')
        if report.get('success') is not True or returncode != 0:
            raise RuntimeError('HFSS 求解失败，%s，诊断目录 %s' % (report.get('error', returncode), folder))
        diagnostics = []
        diagnostics.extend(dict(level='warning', code='AEDT_WARNING', message=warning)
                           for warning in report.get('warnings', []))
        summary = dict(version=report.get('version'), solution=report.get('solution'),
                       run_id=identifier, project_saved=report.get('project_saved') is True,
                       project_verified=report.get('project_verified') is True)
        if report.get('applied_variables'):
            summary['applied_variables'] = report['applied_variables']
        for filename in validate_exports(folder, report, params['outputs']):
            path = folder / filename
            if not path.is_file() or (path.stat().st_size == 0 and path.suffix != '.log'):
                raise RuntimeError('HFSS 导出文件缺失或为空 ' + filename)
            if path.suffix.lower() in ('.s1p', '.s2p'):
                parsed = parse_touchstone(path.read_text(encoding='utf-8-sig'), filename)
                if not all(math.isfinite(point['f']) and math.isfinite(point['s11'])
                           and (point['s21'] is None or math.isfinite(point['s21'])) for point in parsed['points']):
                    raise RuntimeError('S 参数含非有限数值')
                summary['network'] = {key: value for key, value in parsed.items() if key != 'points'}
                if summary['project_verified']:
                    summary['saved_network_comparison'] = verify_saved_network(path.read_text(encoding='utf-8-sig'),
                        (folder / ('saved-' + filename)).read_text(encoding='utf-8-sig'), filename)
            elif path.suffix.lower() == '.conv':
                report_text = path.read_text(encoding='utf-8-sig')
                convergence = read_convergence(report_text)
                mesh = solved_mesh(report_text)
                if mesh:
                    summary['mesh'] = mesh
                summary['convergence'] = convergence
                if summary['project_verified'] and (folder / ('saved-' + filename)).is_file():
                    reopened_conv = read_convergence((folder / ('saved-' + filename)).read_text(encoding='utf-8-sig'))
                    if reopened_conv != convergence:
                        raise RuntimeError('保存工程重新导出的收敛报告与求解结果不一致')
                if convergence['converged'] is True:
                    code, level, message = 'ADAPTIVE_CONVERGED', 'info', '自适应收敛已确认，仍需独立网格对照验证精度'
                elif convergence['converged'] is False:
                    code, level, message = 'ADAPTIVE_NOT_CONVERGED', 'error', '自适应未收敛，请调整求解设置后复算'
                else:
                    code, level, message = 'CONVERGENCE_UNCONFIRMED', 'warning', '收敛报告未能确认，请人工核对原文件'
                diagnostics.append(dict(level=level, code=code, message=message))
        converged = summary.get('convergence', {}).get('converged')
        profile = profile_evidence(folder)
        summary['hfss_profile'] = profile
        if params.get('cores') is not None and profile.get('machine_cores') != params['cores']:
            diagnostics.append(dict(level='warning', code='CORE_COUNT_UNCONFIRMED',
                message='实际核心数未确认或与请求不符，请检查 batch.log 和求解记录'))
        summary['convergence_status'] = ('converged' if converged is True else 'not_converged'
            if converged is False else 'unconfirmed' if 'convergence' in summary else 'not_exported')
        if summary['project_verified'] and (not native_copied or not (folder / 'native' / 'input.aedt').is_file()):
            summary['project_verified'] = False
            diagnostics.append(dict(level='warning', code='SAVED_PROJECT_INCOMPLETE', message='保存工程归档未完整完成，未生成 saved-project.zip'))
        summary['validation_status'] = ('failed' if converged is False else 'passed_basic_checks'
            if converged is True and summary['project_saved'] and summary['project_verified'] else 'needs_review')
        summary['accuracy_verified'] = False
        if summary['validation_status'] == 'passed_basic_checks' and any(
                item.get('code') == 'CORE_COUNT_UNCONFIRMED' for item in diagnostics):
            summary['validation_status'] = 'needs_review'
        runtime = json.loads((folder / 'runtime.json').read_text(encoding='ascii'))
        summary['cleanup_status'] = runtime['state']
        if runtime['state'] != 'cleaned':
            diagnostics.append(dict(level='warning', code='CLEANUP_PENDING', message='临时工作目录清理未完成，将在下次启动时重试'))
        if 'convergence' not in summary:
            diagnostics.append(dict(level='warning', code='CONVERGENCE_NOT_EXPORTED', message='本任务未导出收敛报告'))
    if summary['project_verified']:
        with host.stage('zip_package'):
            import zipfile
            with zipfile.ZipFile(folder / 'saved-project.zip', 'w', zipfile.ZIP_DEFLATED) as archive:
                native = folder / 'native'
                for path in native.rglob('*'):
                    if path.is_file() and not path.is_symlink() and (path.name == 'input.aedt'
                            or 'input.aedtresults' in path.relative_to(native).parts
                            or 'restored_files' in path.relative_to(native).parts):
                        archive.write(path, path.relative_to(native).as_posix())
    timings_payload = _build_timings(host, _extract_aedt_timings(report))
    (folder / 'timings.json').write_text(
        json.dumps(timings_payload, ensure_ascii=False, indent=2), encoding='utf-8')
    summary['timings'] = timings_payload
    artifacts = collect_artifacts(folder)
    return SolverResult('completed', summary=summary, artifacts=artifacts, diagnostics=diagnostics)


def collect_artifacts(folder):
    return [dict(name=path.name, url='/api/simulation-artifacts/%s/%s' % (folder.name, path.name))
            for path in sorted(folder.iterdir()) if path.is_file() and not path.is_symlink()
            and path.suffix.lower() in ('.json', '.log', '.conv', '.s1p', '.s2p', '.zip')]


def verify_saved_network(original, reopened, filename):
    """比较所有端口的复数 S，允许明确记录的保存数值漂移，不比较舍入后的界面数据。"""
    parsed = parse_touchstone(original, filename)
    parse_touchstone(reopened, filename)
    def canonical(text):
        options, values = [], []
        for raw in text.splitlines():
            line = raw.split('!', 1)[0].strip()
            if line.startswith('#'):
                options = line.upper().split()
            elif line:
                values.extend(float(value) for value in line.split())
        return options, values
    old_options, old_values = canonical(original)
    new_options, new_values = canonical(reopened)
    if old_options != new_options or len(old_values) != len(new_values):
        raise RuntimeError('保存工程重新导出的完整 S 参数与求解结果不一致')
    stride = 9 if parsed['is_2p'] else 3
    max_delta = 0.0
    absolute, relative = 1e-6, 1e-9

    def as_complex(a, b):
        if parsed['fmt'] == 'RI':
            return complex(a, b)
        try:
            magnitude = a if parsed['fmt'] == 'MA' else 10 ** (a / 20)
            value = magnitude * cmath.exp(1j * math.radians(b))
        except (OverflowError, ValueError) as exc:
            raise RuntimeError('保存数据的复数幅值无法可靠表示') from exc
        if not math.isfinite(value.real) or not math.isfinite(value.imag):
            raise RuntimeError('保存数据的复数幅值非有限')
        return value

    for start in range(0, len(old_values), stride):
        if not math.isclose(old_values[start], new_values[start], rel_tol=1e-12, abs_tol=1e-14):
            raise RuntimeError('保存工程重新导出的频率不一致')
        for index in range(start + 1, start + stride, 2):
            a = as_complex(*old_values[index:index + 2])
            b = as_complex(*new_values[index:index + 2])
            delta = abs(a - b)
            max_delta = max(max_delta, delta)
            if delta > absolute + relative * max(abs(a), abs(b)):
                raise RuntimeError('保存工程重新导出的复数 S 参数超出一致性容差')
    return dict(method='all_complex_s_entries', absolute_tolerance=absolute,
                relative_tolerance=relative, max_abs_delta=max_delta,
                note='保存一致性容差，不代表仿真精度；频率单独严格比对')


def terminate_process(process, log, guard=None):
    try:
        _terminate_process(process, log)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if guard is None:
            raise
        # 按 PID 终止可能被系统拒绝。关闭本任务 Job Object 仍可回收整棵进程树。
        log.write('\nProcess termination fallback to Job Object: %s\n' % exc)
        log.flush()
        guard.close()
        process.wait(timeout=30)


def _terminate_process(process, log):
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                           stdout=log, stderr=subprocess.STDOUT, timeout=30,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            process.kill()
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=30)


def validate_exports(folder, report, requested):
    names = report.get('exports')
    if not isinstance(names, list) or not names or not all(isinstance(name, str) for name in names):
        raise ValueError('HFSS 导出清单缺失或格式错误')
    if len(set(names)) != len(names):
        raise ValueError('HFSS 导出清单含重复文件')
    for name in names:
        path = folder / name
        if Path(name).name != name or path.resolve().parent != folder.resolve() or path.is_symlink():
            raise ValueError('HFSS 导出清单含越界路径')
        if path.suffix.lower() not in ('.s1p', '.s2p', '.log', '.conv') or not path.is_file():
            raise ValueError('HFSS 导出文件缺失或类型错误')
    lower_names = {name.lower() for name in names}
    required = {'solver_log': 'solver.log', 'convergence': 'convergence.conv'}
    for output in requested:
        if output == 'touchstone':
            if len(lower_names & {'network.s1p', 'network.s2p'}) != 1:
                raise ValueError('HFSS 缺少唯一的 Touchstone 结果')
        elif output in required and required[output] not in lower_names:
            raise ValueError('HFSS 缺少所请求的结果文件 ' + required[output])
    return names


def solved_mesh(text):
    """仅接受一张完整的英文自适应表，不将初始网格或峰值当作末轮单元数。"""
    counts = re.findall(r'(?im)^\s*Completed\s*:\s*([0-9]{1,5})\s*$', text)
    tables = re.split(r'(?im)^\s*Pass Number\s*\|\s*Solved Elements\s*\|[^\n]*', text)
    if len(counts) != 1 or len(tables) != 2:
        return None
    rows = re.findall(r'(?m)^\s*([0-9]{1,5})\s*\|\s*([0-9]{1,12})\s*\|', tables[1])
    if not rows or len(rows) != int(counts[0]):
        return None
    if any(int(number) != i or int(size) < 1 for i, (number, size) in enumerate(rows, 1)):
        return None
    return dict(solved_elements=int(rows[-1][1]), adaptive_passes=len(rows))


def read_convergence(text):
    """逐个判据读取英文报告，数值缺失或格式未知时保留未确认状态。"""
    criteria = []
    current = {}
    for line in text.splitlines():
        label, separator, value = line.partition(':')
        if not separator:
            continue
        label, value = label.strip().lower(), value.strip()
        if label == 'criterion':
            if current:
                criteria.append(dict(current, converged=None))
            current = {'criterion': value}
        elif label in ('target', 'current'):
            try:
                number = float(value)
            except ValueError:
                number = None
            current[label] = number if number is not None and math.isfinite(number) and number >= 0 else None
        elif label == 'converged':
            flag = value.lower()
            current['reported_converged'] = {'yes': True, 'no': False}.get(flag)
            target, actual = current.get('target'), current.get('current')
            if flag == 'no':
                current['converged'] = False
            elif flag == 'yes' and target is not None and actual is not None:
                current['converged'] = actual <= target
            else:
                current['converged'] = None
            criteria.append(current)
            current = {}
    if current:
        criteria.append(dict(current, converged=None))
    states = [criterion['converged'] for criterion in criteria]
    converged = False if False in states else True if states and all(state is True for state in states) else None
    values = {key: criteria[-1][key] for key in ('target', 'current') if criteria and key in criteria[-1]}
    return dict(converged=converged, criteria=criteria, **values)

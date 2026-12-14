import json
import re


def diagnose(folder, exc, summary):
    timing = summary.get('timings') or {}
    stage = ((timing.get('aedt') or {}).get('failed_stage')
             or (timing.get('host') or {}).get('failed_stage') or 'unknown')
    try:
        summary['cleanup_status'] = json.loads((folder / 'runtime.json').read_text(encoding='utf8')).get('state')
    except (OSError, ValueError, AttributeError):
        summary['cleanup_status'] = 'unknown'
    evidence = str(exc)
    for name in ('batch.log', 'solver.log', 'run.log'):
        try:
            with (folder / name).open('rb') as log:
                log.seek(max(0, log.seek(0, 2) - 65536))
                evidence += '\n' + log.read().decode('utf8', errors='replace')
        except OSError:
            continue

    def fault(code, reason, action):
        return dict(level='error', code=code, stage=stage, reason=reason, action=action,
                    message=f'{reason}。{action}')

    if re.search(r'license (checkout failed|not available|denied)|failed to check out|no valid license|licensed number of users already reached', evidence, re.I):
        return fault('HFSS_LICENSE', '日志提示许可证不可用', '检查许可服务和可用席位后再提交')
    if re.search(r'out of memory|insufficient memory|cannot allocate memory', evidence, re.I):
        return fault('HFSS_MEMORY', '日志提示内存分配失败', '检查可用内存及网格规模')
    if getattr(exc, 'errno', None) == 28 or 'disk full' in evidence.lower():
        return fault('HFSS_DISK', '磁盘空间不足', '检查临时目录和归档目录所在磁盘')
    if isinstance(exc, PermissionError):
        return fault('HFSS_ACCESS', '文件或进程访问被拒绝', '检查工程锁、目录权限和进程日志')
    for token, code, reason, action in (
        ('未找到 HFSS', 'INSTALL', '未找到 HFSS', '核对 AEDT 安装路径'),
        ('Auto Select Direct/Iterative', 'HPC', '并行配置与求解器选项不兼容', '检查批处理日志和自动资源配置'),
        ('Unknown solution setup', 'SETUP', '找不到 Setup', '核对设计下的求解设置名称'),
        ('Unknown frequency sweep', 'SWEEP', '找不到 Sweep', '核对 Setup 下的扫频名称'),
        ('only one or two excitations', 'EXCITATIONS', '激励数量超出当前适配器范围',
         '请选择只有一个或两个激励的设计，端口数与激励数可能不同'),
        ('Only existing design', 'VARIABLE', '局部变量不存在', '核对变量名称和设计范围'),
        ('variable readback', 'VARIABLE', '变量读回值不一致', '检查变量单位及表达式'),
        ('design validation failed', 'DESIGN', '设计校验失败', '查看 validation.log 中的几何和端口错误'),
        ('保存工程重新导出', 'REOPEN', '重开后结果不一致', '对比保存前后的网络和收敛报告'),
    ):
        if token in evidence:
            return fault('HFSS_' + code, reason, action)
    if isinstance(exc, TimeoutError):
        return fault('HFSS_TIMEOUT', 'HFSS 超过本次时限', '检查求解进度与超时设置')
    if stage in ('export_results', 'result_validate'):
        return fault('HFSS_EXPORT', '导出或结果校验失败', '核对结果清单、扫频变体和导出文件')
    return fault('HFSS_UNKNOWN', f'故障阶段 {stage}，原因未确认', '查看 failure.json 和运行日志')

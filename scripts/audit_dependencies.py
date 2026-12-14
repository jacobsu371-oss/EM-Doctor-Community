"""在独立审计环境中解析两套依赖并查询 PyPI 公告，不安装或升级应用依赖。"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def audit(filename, folder):
    report = folder / 'resolved.json'
    pins = folder / 'pins.txt'
    subprocess.run([sys.executable, '-m', 'pip', 'install', '--dry-run', '--ignore-installed',
                    '--only-binary=:all:', '--disable-pip-version-check', '--no-input', '-q',
                    '--report', str(report), '-r', filename], cwd=ROOT, check=True)
    packages = [item['metadata'] for item in json.loads(report.read_text(encoding='utf8'))['install']]
    if not packages:
        raise RuntimeError('未解析到依赖')
    pins.write_text(''.join(f"{pkg['name']}=={pkg['version']}\n" for pkg in packages), encoding='utf8')
    print(f'{filename} · {len(packages)} 个包（含间接依赖）', flush=True)
    # 已由 pip 在当前平台完成完整解析，审计阶段只使用固定的包名与版本。
    return subprocess.run([sys.executable, '-m', 'pip_audit', '--strict', '--disable-pip',
                           '--no-deps', '--progress-spinner', 'off', '-r', str(pins)]).returncode


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        results = [audit(f, Path(tmp)) for f in ('requirements.txt', 'requirements-integrations.txt')]
    sys.exit(1 if any(results) else 0)

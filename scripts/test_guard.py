"""用临时仓库验证真实 Git 钩子，不修改原仓库索引或远端。"""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def verify(repo):
    def run(*args, blocked=None):
        result = subprocess.run(args, cwd=repo, capture_output=True)
        if blocked is None:
            result.check_returncode()
        elif not result.returncode or blocked not in result.stderr:
            raise AssertionError(f'未按预期拦截 {args[0:2]}')
        return result

    run('git', 'init', '-q')
    run('git', 'config', 'user.name', 'Guard Test')
    run('git', 'config', 'user.email', 'test@example.invalid')
    run('git', 'config', 'commit.gpgsign', 'false')
    paths = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).split(b'\0')
    files = {p.decode() for p in paths if p}
    files.update(['scripts/guard.py', 'scripts/secrets.toml', 'scripts/test_guard.py',
                  'scripts/security.yml.example'])
    for name in files:
        target = repo / name
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(ROOT / name, target)
    run(sys.executable, '-I', 'scripts/guard.py', 'install', *sys.argv[1:])
    run('git', 'add', '.')
    run('git', 'commit', '-qm', 'clean')
    remote = str(repo.parent / 'local.git')
    run('git', 'init', '--bare', remote)
    run('git', 'push', remote, 'HEAD:refs/heads/main')
    for name in ['private/solver.py', 'sample.MAT', 'weights.pt', 'raw.rar', '.env']:
        path = repo / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b'example')
        run('git', 'add', '-f', name)
        run('git', 'commit', '-qm', 'protected', blocked=name.encode())
        run('git', 'restore', '--staged', name)
    path = repo / 'sample.py'
    token = b'sk-' + b'1234567890abcdef' * 3
    path.write_bytes(token)
    run('git', 'add', path.name)
    path.write_bytes(b'clean')
    result = run('git', 'commit', '-qm', 'secret', blocked=b'em-model-token')
    if token in result.stderr + result.stdout:
        raise AssertionError('泄露了模拟凭据')
    run('git', 'commit', '--no-verify', '-qm', 'simulate skipped hook')
    run('git', 'add', path.name)
    run('git', 'commit', '-qm', 'clean again')
    run('git', 'push', remote, 'HEAD:refs/heads/main', blocked=b'em-model-token')
    run(sys.executable, '-I', 'scripts/guard.py', 'history', blocked=b'em-model-token')
    print('Guard tests passed')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / 'test'
        repo.mkdir()
        verify(repo)

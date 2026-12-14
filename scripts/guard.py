"""检查暂存区或可达历史，不输出敏感值。"""
import argparse
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
ZIP_HASH = 'd29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e'
EXE_HASH = '17157e2ee8b76fc8b1d8bee607a250e34b8a8023c8bc81822d4b5ee4d78fcb7c'


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT)


def hooks_dir():
    return ROOT / os.fsdecode(git('rev-parse', '--git-path', 'hooks').strip())


def install(archive):
    if subprocess.run(['git', 'config', '--get', 'core.hooksPath'], cwd=ROOT).returncode != 1:
        sys.exit('已有自定义 hooksPath，请手动合并检查。')
    hooks = hooks_dir()
    hooks.mkdir(exist_ok=True)
    files = {}
    for name, mode in [('pre-commit', 'staged'), ('pre-push', 'push')]:
        path = hooks / name
        data = f'#!/bin/sh\nexec python -I scripts/guard.py {mode}\n'.encode()
        if path.is_symlink() or (path.exists() and path.read_bytes() != data):
            sys.exit(f'拒绝覆盖已有钩子 {name}')
        files[path] = data
    if archive:
        if hashlib.sha256(archive.read_bytes()).hexdigest() != ZIP_HASH:
            sys.exit('Gitleaks 安装包校验失败')
        with zipfile.ZipFile(archive) as bundle:
            data = bundle.read('gitleaks.exe')
        exe = hooks / 'gitleaks.exe'
        if exe.is_symlink() or (exe.exists() and exe.read_bytes() != data):
            sys.exit('拒绝覆盖已有扫描器')
        files[exe] = data
    elif not shutil.which('gitleaks'):
        sys.exit('请先安装 Gitleaks 或提供 Windows x64 官方安装包')
    for path, data in files.items():
        if not path.exists():
            with path.open('xb') as stream:
                stream.write(data)
        path.chmod(0o755)


def protected(name, rules):
    # 只使用仓库中的简单忽略模式，不依赖本机全局 Git 排除设置。
    parts = name.lower().split('/')
    for rule in rules:
        if not rule or rule.startswith(('#', '!')):
            continue
        if rule.endswith('/'):
            if '/' in rule[:-1]:
                if name.lower().startswith(rule):
                    return True
            elif any(fnmatch.fnmatchcase(part, rule[:-1]) for part in parts[:-1]):
                return True
        elif fnmatch.fnmatchcase(parts[-1], rule):
            if name != '.env.example' or rule != '.env.*':
                return True
    return False


def snapshots(mode):
    if mode == 'staged':
        yield git('ls-files', '--stage', '-z')
        return
    refs = ['--all']
    if mode == 'push':
        refs = []
        for line in sys.stdin.buffer:
            _, oid, _, _ = line.split()
            if not re.fullmatch(rb'[0-9a-f]{40}|[0-9a-f]{64}', oid):
                sys.exit('无法确认推送对象')
            if oid.strip(b'0'):
                refs.append(oid.decode())
        if not refs:
            return
    if git('rev-parse', '--is-shallow-repository').strip() == b'true':
        sys.exit('历史不完整，请先获取完整历史')
    for ref in refs:
        if ref != '--all':
            git('rev-parse', '--verify', ref + '^{commit}')
    for commit in git('rev-list', *refs).splitlines():
        yield git('ls-tree', '-rz', commit.decode())


def export_blobs(seen, folder):
    # Windows 上逐个启动 git 进程很慢，分批读取并限制每批的内存占用。
    objects = list(seen)
    for start in range(0, len(objects), 32):
        batch = objects[start:start + 32]
        def query(option):
            return subprocess.check_output(['git', 'cat-file', option], cwd=ROOT,
                                           input=b'\n'.join(batch) + b'\n')
        sizes = query('--batch-check=%(objectsize)').splitlines()
        for oid, size in zip(batch, sizes):
            if int(size) > 5 * 1024 * 1024:
                sys.exit(f'文件超过 5 MiB {seen[oid]!r}')
        raw = query('--batch')
        pos = 0
        for index, oid in enumerate(batch, start):
            end = raw.index(b'\n', pos)
            key, kind, size = raw[pos:end].split()
            if key != oid or kind != b'blob':
                sys.exit('无法核对 Git 对象')
            pos = end + 1
            data = raw[pos:pos + int(size)]
            pos += len(data) + 1
            if b'\0' in data or data.startswith(b'version https://git-lfs.github.com/spec/'):
                sys.exit(f'禁止二进制或 LFS 文件 {seen[oid]!r}')
            data.decode('utf8')
            (folder / f'{index}.txt').write_bytes(data)


def scan(mode):
    local = hooks_dir() / 'gitleaks.exe'
    exe = shutil.which('gitleaks')
    if os.name == 'nt' and local.exists():
        if hashlib.sha256(local.read_bytes()).hexdigest() != EXE_HASH:
            sys.exit('本地扫描器校验失败')
        exe = str(local)
    if not exe:
        sys.exit('缺少 Gitleaks，检查已中止')
    rules = (ROOT / '.gitignore').read_text(encoding='utf8').lower().splitlines()
    seen = {}
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / 'files'
        folder.mkdir()
        for tree in snapshots(mode):
            for record in tree.split(b'\0'):
                if not record:
                    continue
                meta, raw = record.split(b'\t', 1)
                filemode, second, third = meta.split()
                oid = second if mode == 'staged' else third
                name = raw.decode('utf8')
                if filemode not in (b'100644', b'100755') or protected(name, rules):
                    sys.exit(f'禁止提交受保护路径或特殊文件 {name!r}')
                seen.setdefault(oid, name)
        if not seen:
            return
        export_blobs(seen, folder)
        report = folder.parent / 'report.json'
        try:
            result = subprocess.run([exe, 'dir', str(folder), '--redact=100', '--no-banner',
                                     '--config', str(ROOT / 'scripts/secrets.toml'),
                                     '--report-path', str(report), '--exit-code', '42'],
                                    cwd=folder, capture_output=True)
            if result.returncode == 42:
                names = list(seen.values())
                for item in json.loads(report.read_text(encoding='utf8')):
                    name = names[int(Path(item['File']).stem)]
                    print(f"{name!r} L{item['StartLine']} {item['RuleID']}", file=sys.stderr)
                sys.exit('发现疑似凭据，已拦截。请移除凭据并检查历史。')
            if result.returncode:
                sys.exit('Gitleaks 运行失败，已中止')
        finally:
            report.unlink(missing_ok=True)
    print(f'安全检查通过，共 {len(seen)} 个文件版本')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['install', 'staged', 'push', 'history'])
    parser.add_argument('--archive', type=Path)
    args = parser.parse_args()
    if args.mode == 'install':
        install(args.archive)
    else:
        scan(args.mode)

"""仅在当前服务进程内复用已验证的 HFSS 候选。索引丢失时正常重算。"""
from collections import OrderedDict
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from threading import Lock
from uuid import UUID

from .hfss_native import find_hfss


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def fingerprint(inputs):
    try:
        source = Path(inputs['project']).resolve()
        exe = find_hfss()
        if not exe:
            return None
        resources = source.parent / 'restored_files'
        files = [(str(source), digest(source)), (str(exe), digest(Path(exe)))]
        if resources.exists():
            for path in [resources, *sorted(resources.rglob('*'))]:
                if path.is_symlink() or getattr(path, 'is_junction', lambda: False)():
                    return None
                files.append((str(path.relative_to(source.parent)), digest(path) if path.is_file() else None))
        return hashlib.sha256(json.dumps([inputs, files], sort_keys=True).encode()).hexdigest()
    except OSError:
        return None


def evidence(root, result):
    folder = root / str(UUID(result.summary['run_id']))
    if folder.resolve() != folder or not result.artifacts:
        return None
    hashes = {}
    for artifact in result.artifacts:
        path = folder / artifact['name']
        if path.resolve().parent != folder or path.is_symlink():
            return None
        hashes[path.name] = digest(path)
    required = {'saved-project.zip', 'convergence.conv', 'result.json', result.summary['network']['filename']}
    return hashes if required <= hashes.keys() else None


class TrialCache:
    def __init__(self):
        self.entries = OrderedDict()
        self.lock = Lock()

    def lookup(self, root, key):
        with self.lock:
            entry = self.entries.get(key)
        if entry:
            result, hashes = entry
            try:
                if evidence(root, result) == hashes:
                    return deepcopy(result)
            except (OSError, KeyError, ValueError):
                pass
        return None

    def remember(self, root, key, result):
        try:
            hashes = evidence(root, result)
        except (OSError, KeyError, ValueError):
            return
        if hashes:
            with self.lock:
                self.entries[key] = (deepcopy(result), hashes)
                self.entries.move_to_end(key)
                if len(self.entries) > 64:
                    self.entries.popitem(last=False)


cache = TrialCache()

"""仿真引擎注册表与结果诊断。"""
from dataclasses import dataclass, field
from typing import Any, Dict, List


@dataclass
class SolverResult:
    status: str
    summary: Dict[str, Any] = field(default_factory=dict)
    artifacts: List[Dict[str, Any]] = field(default_factory=list)
    diagnostics: List[Dict[str, Any]] = field(default_factory=list)


class SolverExecutionError(RuntimeError):
    """失败任务携带可查询的诊断与产物。"""
    def __init__(self, message, summary=None, artifacts=None):
        super().__init__(message)
        self.result = dict(summary=summary or {}, artifacts=artifacts or [],
                           diagnostics=[dict(level='error', code='SOLVER_FAILED', message=message)])


class SolverEngine:
    name = "base"
    kind = "local"

    def describe(self):
        return {"name": self.name, "kind": self.kind, "available": self.available()}

    def available(self):
        return True

    def run(self, params):
        raise NotImplementedError

    def validate_params(self, params):
        return dict(params)


class EngineRegistry:
    def __init__(self):
        self._items = {}

    def register(self, engine):
        self._items[engine.name] = engine

    def get(self, name):
        if name not in self._items:
            raise KeyError(f"未知求解器: {name}")
        return self._items[name]

    def describe(self):
        return [item.describe() for item in self._items.values()]


registry = EngineRegistry()


def get_engine(name):
    return registry.get(name)


def list_engines():
    return registry.describe()


def validate_fdtd_result(data):
    if data.get("diverged"):
        return [{"level": "error", "code": "FDTD_DIVERGED", "message": data.get("stability_note", "FDTD 数值发散")}]
    if data.get("cfl", 0) > 1.0:
        return [{"level": "warning", "code": "CFL_HIGH", "message": "CFL 大于 1，结果不具备稳定性保证"}]
    return [{"level": "info", "code": "NO_DIVERGENCE_OBSERVED", "message": "当前时间窗口未检测到发散，仍需网格与时间收敛验证"}]

from .base import SolverEngine, SolverResult
from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing import Literal
from pathlib import Path
import math
import re
from .hfss_native import find_hfss, run_hfss


class IndustrialParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: str = Field(min_length=1, max_length=1024)
    design: str = Field(min_length=1, max_length=128)
    setup: str = Field(min_length=1, max_length=128)
    operation: Literal["solve"] = "solve"
    outputs: list[Literal["touchstone", "solver_log", "convergence"]] = Field(
        default_factory=lambda: ["touchstone", "solver_log", "convergence"], min_length=1, max_length=3)

    @field_validator('outputs')
    @classmethod
    def unique_outputs(cls, value):
        if len(set(value)) != len(value):
            raise ValueError('outputs 中的结果类型不能重复')
        return value


class IndustrialAdapter(SolverEngine):
    kind = "industrial"

    def available(self):
        return False

    def validate_params(self, params):
        return IndustrialParams.model_validate(params).model_dump()

    def describe(self):
        return {**super().describe(), "capabilities": ["execution_plan"],
                "parameter_schema": IndustrialParams.model_json_schema()}

    def run(self, params):
        return SolverResult(
            "needs_worker",
            summary={"message": f"{self.name} 等待对应软件 Worker",
                     "execution_plan": {"solver": self.name, **params,
                                        "steps": ["open_project_copy", "select_design_setup", "solve", "export_results", "validate_results"]}},
            diagnostics=[{"level": "info", "code": "ADAPTER_SKELETON", "message": "请在安装对应软件的 Worker 上执行"}],
        )


class HFSSAdapter(IndustrialAdapter):
    name = "hfss"

    def available(self):
        return find_hfss() is not None

    def validate_params(self, params):
        validated = HFSSParams.model_validate(params).model_dump()
        source = Path(validated['project'])
        if not source.is_file() or source.suffix.lower() != '.aedt':
            raise ValueError('请指定存在的 .aedt 工程文件')
        validated['project'] = str(source.resolve())
        return validated

    def describe(self):
        path = find_hfss()
        return {"name": self.name, "kind": self.kind, "available": path is not None,
                "executable": str(path) if path else None,
                "capabilities": ["solve_existing_project", "touchstone", "solver_log", "convergence",
                                 "fault_diagnosis", "serial_retry_once"],
                "parameter_schema": HFSSParams.model_json_schema()}

    def run(self, params):
        return run_hfss(self.validate_params(params))


class HFSSParams(IndustrialParams):
    cores: int | None = Field(default=None, ge=1, le=32, strict=True)
    sweep: str | None = Field(default=None, min_length=1, max_length=128)
    timeout_seconds: int = Field(default=600, ge=30, le=3600)
    variables: dict[str, str] = Field(default_factory=dict, max_length=16)

    @field_validator('variables')
    @classmethod
    def bounded_variables(cls, values):
        for name, value in values.items():
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', name):
                raise ValueError('仅支持已有的设计局部变量名称')
            match = re.fullmatch(r'([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(?:mm|cm|um|nm|m|GHz|MHz|kHz|Hz|deg)?', value)
            if not match or len(value) > 80 or not math.isfinite(float(match[1])):
                raise ValueError('变量值必须是有限数值和受支持的单位，例如 12.5mm 或 50deg')
        return values


class CSTAdapter(IndustrialAdapter):
    name = "cst"

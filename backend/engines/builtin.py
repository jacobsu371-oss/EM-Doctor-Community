from .base import SolverEngine, SolverResult, validate_fdtd_result
from ..solvers.fdtd_1d import run_fdtd_1d
from pydantic import BaseModel, ConfigDict, Field, model_validator


class FDTDParams(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    nx: int = Field(default=240, ge=80, le=600)
    steps: int = Field(default=320, ge=40, le=1200)
    cfl: float = Field(default=0.95, ge=0.1, le=1.3)
    slab_er: float = Field(default=4.4, ge=1, le=50)
    slab_start_frac: float = Field(default=0.55, gt=0, lt=1)
    slab_end_frac: float = Field(default=0.72, gt=0, lt=1)
    pulse_width: float = Field(default=12, gt=0, le=300)

    @model_validator(mode="after")
    def check_slab(self):
        if self.slab_start_frac >= self.slab_end_frac:
            raise ValueError("介质板起点必须小于终点")
        return self


class FDTD1DEngine(SolverEngine):
    name = "fdtd-1d"

    def describe(self):
        return {**super().describe(), 'parameter_schema': FDTDParams.model_json_schema(),
                'capabilities': ['solve', 'stability_diagnostics']}

    def validate_params(self, params):
        return FDTDParams.model_validate(params).model_dump()

    def run(self, params):
        data = run_fdtd_1d(**params)
        return SolverResult("completed", summary=data, diagnostics=validate_fdtd_result(data))

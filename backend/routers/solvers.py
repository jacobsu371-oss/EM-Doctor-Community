"""确定性电磁工程计算与开源数值求解器 API"""
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..solvers.em_calc import (
    calc_mesh_and_cfl,
    calc_microstrip,
    calc_skin_depth,
    calc_waveguide_cutoff,
)
from ..solvers.fdtd_1d import run_fdtd_1d
from ..solvers.touchstone import parse_touchstone

router = APIRouter(prefix="/api/solvers", tags=["solvers"])


class MeshReq(BaseModel):
    f0_ghz: float
    bw_pct: float = 0.0
    er: float = 1.0
    dmin_mm: Optional[float] = None
    cells_per_lambda: float = 20.0
    cfl_safety: float = 0.95


class MicrostripReq(BaseModel):
    er: float
    w_mm: float
    h_mm: float
    target_z0: float = 50.0


class WaveguideReq(BaseModel):
    kind: Literal["rectangular", "circular"] = "rectangular"
    a_mm: float = Field(gt=0)
    b_mm: float = Field(default=0.0, ge=0)
    er: float = Field(default=1.0, gt=0)


class SkinDepthReq(BaseModel):
    f_ghz: float
    sigma_s_m: float = 5.8e7
    mur: float = 1.0


class TouchstoneReq(BaseModel):
    text: str = Field(min_length=1, max_length=5_000_000)
    filename: str = Field(default="data.s1p", max_length=255)


class Fdtd1dReq(BaseModel):
    nx: int = 240
    steps: int = 320
    cfl: float = 0.95
    slab_er: float = 4.4
    slab_start_frac: float = 0.55
    slab_end_frac: float = 0.72
    pulse_width: float = 12.0


@router.post("/mesh")
def api_mesh(req: MeshReq):
    try:
        return calc_mesh_and_cfl(**req.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/microstrip")
def api_microstrip(req: MicrostripReq):
    try:
        return calc_microstrip(**req.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/waveguide")
def api_waveguide(req: WaveguideReq):
    try:
        return calc_waveguide_cutoff(**req.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/skin-depth")
def api_skin_depth(req: SkinDepthReq):
    try:
        return calc_skin_depth(**req.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/touchstone")
def api_touchstone(req: TouchstoneReq):
    try:
        return parse_touchstone(req.text, req.filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post('/rf-analysis')
def api_rf_analysis(req: TouchstoneReq):
    from ..solvers.rf_analysis import analyze_rf
    try:
        return analyze_rf(req.text, req.filename)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@router.post("/fdtd-1d")
def api_fdtd_1d(req: Fdtd1dReq):
    try:
        return run_fdtd_1d(**req.model_dump())
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

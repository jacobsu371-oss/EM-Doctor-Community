"""统一仿真任务 API。"""
from typing import Any, Dict

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..engines import get_engine, list_engines
from ..jobs import manager
from fastapi.responses import FileResponse
from uuid import UUID
from ..engines.hfss_native import ARTIFACT_DIR

router = APIRouter(prefix="/api", tags=["simulation-jobs"])


class JobRequest(BaseModel):
    project_id: str = Field(default='default', min_length=1, max_length=120)
    solver: str = Field(min_length=1, max_length=64)
    params: Dict[str, Any] = Field(default_factory=dict)


@router.get("/engines")
def engines():
    return {"items": list_engines()}


@router.post("/jobs", status_code=202)
def submit_job(req: JobRequest):
    try:
        get_engine(req.solver)
        return manager.submit(req.solver, req.params, project_id=req.project_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@router.get("/jobs/{job_id}")
def get_job(job_id: str):
    try:
        return manager.get(job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="任务不存在")


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    try:
        return manager.cancel(job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="任务不存在")
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.get('/simulation-artifacts/{run_id}/{filename}')
def simulation_artifact(run_id: UUID, filename: str):
    folder = (ARTIFACT_DIR / str(run_id)).resolve()
    path = (folder / filename).resolve()
    root = ARTIFACT_DIR.resolve()
    if folder.parent != root or path.parent != folder or path.suffix.lower() not in ('.json', '.log', '.conv', '.s1p', '.s2p', '.zip') or not path.is_file():
        raise HTTPException(status_code=404, detail='结果文件不存在')
    return FileResponse(path, filename=path.name)

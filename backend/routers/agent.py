"""智能方案接口：规划不执行，显式执行后使用已有持久化队列。"""
from fastapi import APIRouter, HTTPException, Query
from uuid import UUID

from .. import agent as service, agent_store
from ..credentials import CredentialError

router = APIRouter(prefix='/api/agent', tags=['simulation-agent'])


@router.get('/capabilities')
def capabilities():
    return service.capabilities()


@router.post('/plans')
async def propose(request: service.PlanRequest):
    try:
        return await service.propose(request)
    except CredentialError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except ValueError:
        raise HTTPException(status_code=422, detail='方案参数或模型配置无效，请核对输入') from None
    except RuntimeError:
        raise HTTPException(status_code=503, detail='智能规划不可用，请检查 requirements-integrations.txt 中的扩展依赖和模型配置') from None
    except TimeoutError:
        raise HTTPException(status_code=504, detail='模型规划等待超时，尚未提交任何仿真任务')
    except Exception:
        # 上游 SDK 异常可能带请求信息，不将其直接返回浏览器。
        raise HTTPException(status_code=502, detail='模型规划失败，请检查模型配置及结构化工具调用支持')


@router.get('/plans/{plan_id}')
def get_plan(plan_id: UUID):
    try:
        return agent_store.get_plan(str(plan_id))
    except KeyError:
        raise HTTPException(status_code=404, detail='方案不存在')


@router.post('/plans/{plan_id}/execute', status_code=202)
def execute(plan_id: UUID):
    try:
        return service.execute(str(plan_id))
    except KeyError:
        raise HTTPException(status_code=404, detail='方案不存在')
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@router.get('/plans/{plan_id}/report')
def report(plan_id: UUID):
    try:
        return service.report(str(plan_id))
    except KeyError:
        raise HTTPException(status_code=404, detail='方案或已提交任务不存在')


@router.get('/memory')
def memories(project_id: str = Query(min_length=1, max_length=120), limit: int = Query(default=5, ge=1, le=20)):
    return dict(project_id=project_id, items=agent_store.memories(project_id, limit))

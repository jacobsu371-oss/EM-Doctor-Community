"""EM-Doctor FastAPI 主应用入口"""
from contextlib import asynccontextmanager
import asyncio

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from .config import DB_PATH, FRONTEND_DIR
from .db import init_db
from .llm import close_http_client
from .engines.adapters import CSTAdapter, HFSSAdapter
from .engines.base import registry
from .engines.builtin import FDTD1DEngine
from .engines.optimization import OptimizationEngine
from .routers import chat, github_hub, jobs, knowledge, materials, records, solvers
from .routers import agent

registry.register(FDTD1DEngine())
registry.register(HFSSAdapter())
registry.register(CSTAdapter())
registry.register(OptimizationEngine())


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    jobs.manager.start()
    try:
        yield
    finally:
        await asyncio.to_thread(jobs.manager.close)
        await close_http_client()


app = FastAPI(
    title="EM-Doctor API",
    version="2.0.0",
    description="面向计算电磁学与高频仿真的排错诊断、数值验算、开源算法与可溯源材料工作台",
    lifespan=lifespan,
)

@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    # 默认响应可能回显完整请求体，模型设置和认证头不应出现在错误响应里。
    if request.url.path.rstrip('/') in ('/api/chat', '/api/profiles', '/api/agent/plans'):
        return JSONResponse(status_code=422, content={'detail': '请求格式无效，请检查模型配置和参数'})
    return await request_validation_exception_handler(request, exc)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:8797", "http://localhost:8797"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(chat.router)
app.include_router(materials.router)
app.include_router(knowledge.router)
app.include_router(solvers.router)
app.include_router(records.router)
app.include_router(github_hub.router)
app.include_router(jobs.router)
app.include_router(agent.router)


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "version": "2.0.0",
        "db_path": str(DB_PATH),
    }


@app.get("/")
def serve_index():
    idx = FRONTEND_DIR / "index.html"
    if not idx.exists():
        return JSONResponse({"ok": False, "detail": "frontend/index.html 未找到"}, status_code=404)
    return FileResponse(str(idx))

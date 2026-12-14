# -*- coding: utf-8 -*-
"""EM-Doctor 一键启动脚本：python run.py"""
import argparse
import os
from pathlib import Path


def load_dotenv():
    env_file = Path(__file__).resolve().parent / ".env"
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description="启动 EM-Doctor 全栈工作台（FastAPI + SQLite + 前端）")
    parser.add_argument("--host", default=os.environ.get("EM_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("EM_PORT", "8797")))
    parser.add_argument("--reload", action="store_true", help="开发模式自动重载")
    args = parser.parse_args()

    try:
        import uvicorn
    except ImportError:
        print("缺少运行依赖，请先执行：pip install -r requirements.txt")
        raise SystemExit(1)

    print(f"EM-Doctor v2.0 已启动： http://{args.host}:{args.port}")
    print(f"API 文档地址：          http://{args.host}:{args.port}/docs")
    uvicorn.run("backend.main:app", host=args.host, port=args.port, reload=args.reload)


if __name__ == "__main__":
    main()

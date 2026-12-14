"""EM-Doctor 后端配置模块"""
import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
FRONTEND_DIR = ROOT_DIR / "frontend"
DB_PATH = Path(os.environ.get("EM_DB_PATH", str(DATA_DIR / "em_doctor.db")))

DEFAULT_HOST = os.environ.get("EM_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("EM_PORT", "8797"))

DEFAULT_LLM_BASE_URL = os.environ.get("EM_LLM_BASE_URL", "https://api.deepseek.com/v1")
DEFAULT_LLM_API_KEY = os.environ.get("EM_LLM_API_KEY", "")
DEFAULT_LLM_MODEL = os.environ.get("EM_LLM_MODEL", "deepseek-chat")
DEFAULT_GITHUB_TOKEN = os.environ.get("EM_GITHUB_TOKEN", "")

DATA_DIR.mkdir(parents=True, exist_ok=True)

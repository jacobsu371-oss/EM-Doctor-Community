"""GitHub 开源电磁求解器检索代理（支持服务端 Token 与错误统一处理）"""
from typing import Optional

import httpx
from fastapi import APIRouter, Header, HTTPException

from ..config import DEFAULT_GITHUB_TOKEN

router = APIRouter(prefix="/api/github", tags=["github"])


def _gh_headers(token: Optional[str] = None):
    tk = (token or DEFAULT_GITHUB_TOKEN).strip()
    h = {"Accept": "application/vnd.github+json", "User-Agent": "EM-Doctor/2.0"}
    if tk:
        h["Authorization"] = f"Bearer {tk}"
    return h


@router.get("/search")
async def search_repos(q: str, x_github_token: Optional[str] = Header(default=None)):
    query = f"{q.strip()} electromagnetic OR FDTD OR FEM OR antenna OR waveguide"
    url = "https://api.github.com/search/repositories"
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(url, params={"q": query, "sort": "stars", "per_page": 10}, headers=_gh_headers(x_github_token))
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=f"GitHub API 错误: {resp.status_code}")
    data = resp.json()
    items = [
        {
            "repo": d.get("full_name"),
            "method": " / ".join((d.get("topics") or [])[:4]) or "GitHub 开源电磁相关仓库",
            "lang": d.get("language") or "Unknown",
            "desc": d.get("description") or "暂无简介",
            "stars": d.get("stargazers_count"),
            "updated": d.get("pushed_at") or d.get("updated_at"),
            "license": (d.get("license") or {}).get("spdx_id") or "",
        }
        for d in data.get("items", [])
    ]
    return {"items": items}


@router.get("/repo/{owner}/{repo}")
async def get_repo(owner: str, repo: str, x_github_token: Optional[str] = Header(default=None)):
    url = f"https://api.github.com/repos/{owner}/{repo}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_gh_headers(x_github_token))
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=f"GitHub API 错误: {resp.status_code}")
    d = resp.json()
    return {
        "repo": d.get("full_name"),
        "stars": d.get("stargazers_count"),
        "updated": d.get("pushed_at") or d.get("updated_at"),
        "license": (d.get("license") or {}).get("spdx_id") or "",
        "lang": d.get("language") or "",
    }

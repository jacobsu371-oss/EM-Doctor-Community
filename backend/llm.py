"""OpenAI 兼容大模型异步代理层（支持普通与 SSE 流式转发）"""
import json
from typing import Any, AsyncGenerator, Dict, List, Optional

import httpx


_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=180, follow_redirects=False)
    return _client


async def close_http_client() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None


def normalize_completions_url(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if base.lower().endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


async def call_llm_once(
    base_url: str,
    api_key: str,
    model: str,
    messages: List[Dict[str, str]],
    temperature: float = 0.3,
    timeout: float = 180.0,
) -> Dict[str, Any]:
    url = normalize_completions_url(base_url)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "EM-Doctor-Backend/2.0",
    }
    payload = {
        "model": model,
        "temperature": temperature,
        "messages": messages,
        "stream": False,
    }
    client = get_http_client()
    resp = await client.post(url, headers=headers, json=payload, timeout=timeout)
    if not resp.is_success:
        raise RuntimeError(f"上游接口返回 HTTP {resp.status_code}")
    data = resp.json()
    txt = data.get("choices", [{}])[0].get("message", {}).get("content")
    if not txt:
        raise RuntimeError("上游响应缺少 choices[0].message.content 字段")
    return {"text": txt, "usage": data.get("usage")}


async def stream_llm_sse(
    base_url: str,
    api_key: str,
    model: str,
    messages: List[Dict[str, str]],
    temperature: float = 0.3,
    timeout: float = 180.0,
) -> AsyncGenerator[bytes, None]:
    url = normalize_completions_url(base_url)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "EM-Doctor-Backend/2.0",
    }
    payload = {
        "model": model,
        "temperature": temperature,
        "messages": messages,
        "stream": True,
    }
    client = get_http_client()
    async with client.stream("POST", url, headers=headers, json=payload, timeout=timeout) as resp:
        if not resp.is_success:
            err_evt = json.dumps({"error": f"上游接口返回 HTTP {resp.status_code}"}, ensure_ascii=False)
            yield f"data: {err_evt}\n\n".encode("utf-8")
            return
        async for chunk in resp.aiter_bytes():
            if chunk:
                yield chunk

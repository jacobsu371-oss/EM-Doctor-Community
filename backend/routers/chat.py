"""大模型对话代理（支持流式 SSE + 本地知识库 RAG 接地）与多模型配置管理"""
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, SecretStr

from ..credentials import CredentialError, resolve, protect, service_base
from ..db import get_conn, search_knowledge_for_rag, utc_now
from ..llm import call_llm_once, stream_llm_sse

router = APIRouter(prefix="/api", tags=["chat-and-profiles"])


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=100_000)


class ChatRequest(BaseModel):
    messages: List[ChatMessage] = Field(min_length=1, max_length=100)
    base_url: Optional[str] = None
    api_key: SecretStr | None = None
    model: Optional[str] = None
    temperature: float = Field(default=0.3, ge=0.0, le=2.0)
    stream: bool = True
    use_rag: bool = True


class ProfileIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    base_url: str = Field(min_length=1, max_length=500)
    api_key: SecretStr = Field(default=SecretStr(""), max_length=500)
    model: str = Field(min_length=1, max_length=150)
    temp: float = Field(default=0.3, ge=0.0, le=2.0)
    is_active: bool = False


@router.post("/chat")
async def chat_endpoint(req: ChatRequest):
    try:
        base_url, api_key, model = resolve(req.base_url, req.api_key, req.model)
    except CredentialError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    msgs: List[Dict[str, str]] = [m.model_dump() for m in req.messages]

    # 可选：自动检索本地 SQLite 排错知识库做 RAG 接地
    rag_hits = []
    if req.use_rag and msgs:
        last_user = next((m["content"] for m in reversed(msgs) if m["role"] == "user"), "")
        rag_hits = search_knowledge_for_rag(last_user, limit=2)
        if rag_hits and any(m["role"] == "system" for m in msgs):
            rag_block = "\n".join(
                f"- [{h['layer']} / {h['software']}] {h['title']}：{h['content']}（来源：{h['source']}）"
                for h in rag_hits
            )
            msgs[0]["content"] += f"\n\n# 本地已核验知识库参考（优先参考，不可编造）\n{rag_block}"

    if req.stream:
        return StreamingResponse(
            stream_llm_sse(base_url, api_key, model, msgs, req.temperature),
            media_type="text/event-stream; charset=utf-8",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    try:
        res = await call_llm_once(base_url, api_key, model, msgs, req.temperature)
        res["rag_hits"] = [{"id": h["id"], "title": h["title"], "layer": h["layer"]} for h in rag_hits]
        return res
    except Exception:
        raise HTTPException(status_code=502, detail="模型服务调用失败，请检查地址、凭据与模型") from None


@router.get("/profiles")
def list_profiles():
    with get_conn() as conn:
        rows = conn.execute("SELECT id, name, base_url, api_key, model, temp, is_active FROM profiles ORDER BY id").fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["has_api_key"] = bool(item.pop("api_key", ""))
            items.append(item)
        return {"items": items}


@router.post("/profiles")
def upsert_profile(item: ProfileIn):
    try:
        base = service_base(item.base_url)
        encrypted = protect(item.api_key.get_secret_value().strip(), base)
    except CredentialError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    now = utc_now()
    with get_conn() as conn:
        if item.is_active:
            conn.execute("UPDATE profiles SET is_active = 0")
        existing = conn.execute("SELECT id FROM profiles WHERE name = ?", (item.name,)).fetchone()
        if existing:
            conn.execute(
                "UPDATE profiles SET base_url=?, api_key=?, model=?, temp=?, is_active=? WHERE id=?",
                (base, encrypted, item.model, item.temp, 1 if item.is_active else 0, existing["id"]),
            )
            pid = existing["id"]
        else:
            cur = conn.execute(
                "INSERT INTO profiles (name, base_url, api_key, model, temp, is_active, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (item.name, base, encrypted, item.model, item.temp, 1 if item.is_active else 0, now),
            )
            pid = cur.lastrowid
    return {"ok": True, "id": pid}


@router.post("/profiles/{profile_id}/activate")
def activate_profile(profile_id: int):
    with get_conn() as conn:
        row = conn.execute("SELECT id FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="模型配置不存在")
        conn.execute("UPDATE profiles SET is_active = 0")
        conn.execute("UPDATE profiles SET is_active = 1 WHERE id = ?", (profile_id,))
    return {"ok": True}


@router.delete("/profiles/{profile_id}")
def delete_profile(profile_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
    return {"ok": True}

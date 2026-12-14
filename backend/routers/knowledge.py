"""本地排错知识库（RAG 检索源）路由"""
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..db import get_conn, search_knowledge_for_rag, utc_now

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])


class KnowledgeIn(BaseModel):
    title: str
    layer: str = "通用"
    software: str = "通用"
    content: str
    source: str = "个人排错笔记"


@router.get("")
def list_knowledge(q: Optional[str] = None):
    if q and q.strip():
        return {"items": search_knowledge_for_rag(q, limit=20)}
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM knowledge ORDER BY id DESC").fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("")
def create_knowledge(item: KnowledgeIn):
    if not item.title.strip() or not item.content.strip():
        raise HTTPException(status_code=400, detail="标题与内容不能为空")
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO knowledge (title, layer, software, content, source, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (item.title.strip(), item.layer.strip(), item.software.strip(), item.content.strip(), item.source.strip(), utc_now()),
        )
        kid = cur.lastrowid
    return {"ok": True, "id": kid}


@router.delete("/{kid}")
def delete_knowledge(kid: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM knowledge WHERE id = ?", (kid,))
    return {"ok": True}

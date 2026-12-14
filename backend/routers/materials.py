"""可溯源材料与物理常数基准库路由"""
from typing import List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..db import get_conn, utc_now

router = APIRouter(prefix="/api/materials", tags=["materials"])


class MaterialIn(BaseModel):
    name: str
    cat: str = "常规介质"
    er: str
    tand: str = "0"
    freq: str = "未注明"
    source: str


@router.get("")
def list_materials(q: Optional[str] = None):
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM materials ORDER BY builtin ASC, id DESC").fetchall()
    items = [dict(r) for r in rows]
    if q:
        ql = q.strip().lower()
        items = [
            m for m in items
            if ql in f"{m['name']} {m['cat']} {m['er']} {m['tand']} {m['freq']} {m['source']}".lower()
        ]
    return {"items": items}


@router.post("")
def create_material(item: MaterialIn):
    if not item.name.strip() or not item.er.strip() or not item.source.strip():
        raise HTTPException(status_code=400, detail="材料名称、εr 和数据来源不能为空")
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO materials (name, cat, er, tand, freq, source, builtin, created_at) VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
            (item.name.strip(), item.cat.strip(), item.er.strip(), item.tand.strip(), item.freq.strip(), item.source.strip(), utc_now()),
        )
        mid = cur.lastrowid
    return {"ok": True, "id": mid}


@router.post("/import")
def import_materials(items: List[MaterialIn]):
    now = utc_now()
    added = 0
    with get_conn() as conn:
        for it in items:
            if not it.name.strip() or not it.er.strip() or not it.source.strip():
                continue
            conn.execute(
                "INSERT INTO materials (name, cat, er, tand, freq, source, builtin, created_at) VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
                (it.name.strip(), it.cat.strip(), it.er.strip(), it.tand.strip(), it.freq.strip(), it.source.strip(), now),
            )
            added += 1
    return {"ok": True, "added": added}


@router.delete("/{material_id}")
def delete_material(material_id: int):
    with get_conn() as conn:
        row = conn.execute("SELECT builtin FROM materials WHERE id = ?", (material_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="材料不存在")
        if row["builtin"]:
            raise HTTPException(status_code=400, detail="内置基准材料不可删除")
        conn.execute("DELETE FROM materials WHERE id = ?", (material_id,))
    return {"ok": True}

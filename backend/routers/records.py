"""评测记录与多轮诊断历史 SQLite 持久化路由"""
import json
from typing import Any, List, Optional

from fastapi import APIRouter
from pydantic import BaseModel

from ..db import get_conn, utc_now

router = APIRouter(prefix="/api", tags=["records-and-history"])


class RecordIn(BaseModel):
    no: str
    mod: str
    topic: str
    group: str
    tool: str = ""
    struct: int
    hallu: int
    logic: int
    tag: int
    homo: int
    sim: str = ""
    note: str = ""
    offline: bool = False


class HistoryIn(BaseModel):
    mod: str
    ver: str = "fine"
    offline: bool = False
    model: str = ""
    preview: str = ""
    text: str
    thread: Optional[List[Any]] = None


@router.get("/records")
def list_records():
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM records ORDER BY id ASC").fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["group"] = d.pop("grp")
        d["offline"] = bool(d["offline"])
        d["ts"] = d.pop("created_at")
        items.append(d)
    return {"items": items}


@router.post("/records")
def create_record(item: RecordIn):
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO records
               (no, mod, topic, grp, tool, struct, hallu, logic, tag, homo, sim, note, offline, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                item.no, item.mod, item.topic, item.group, item.tool,
                item.struct, item.hallu, item.logic, item.tag, item.homo,
                item.sim, item.note, 1 if item.offline else 0, utc_now(),
            ),
        )
        rid = cur.lastrowid
    return {"ok": True, "id": rid}


@router.delete("/records/{record_id}")
def delete_record(record_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM records WHERE id = ?", (record_id,))
    return {"ok": True}


@router.delete("/records")
def clear_records():
    with get_conn() as conn:
        conn.execute("DELETE FROM records")
    return {"ok": True}


@router.get("/history")
def list_history(mod: Optional[str] = None, limit: int = 30):
    with get_conn() as conn:
        if mod:
            rows = conn.execute(
                "SELECT * FROM history WHERE mod = ? ORDER BY id DESC LIMIT ?", (mod, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM history ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["offline"] = bool(d["offline"])
        d["ts"] = d.pop("created_at")
        tj = d.pop("thread_json", None)
        d["thread"] = json.loads(tj) if tj else None
        items.append(d)
    return {"items": items}


@router.post("/history")
def create_history(item: HistoryIn):
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO history (mod, ver, offline, model, preview, text, thread_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                item.mod, item.ver, 1 if item.offline else 0, item.model,
                item.preview, item.text,
                json.dumps(item.thread, ensure_ascii=False) if item.thread else None,
                utc_now(),
            ),
        )
        hid = cur.lastrowid
    return {"ok": True, "id": hid}


@router.delete("/history")
def clear_history(mod: Optional[str] = None):
    with get_conn() as conn:
        if mod:
            conn.execute("DELETE FROM history WHERE mod = ?", (mod,))
        else:
            conn.execute("DELETE FROM history")
    return {"ok": True}

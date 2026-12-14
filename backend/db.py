"""SQLite 持久化与本地知识库检索层（材料库 / 排错知识库 / 诊断历史 / 评测记录 / 模型配置）"""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .config import DB_PATH


BUILTIN_MATERIALS = [
    ("Rogers RO4350B (设计值)", "高频介质基板", "3.66", "0.0037", "10 GHz @ 23°C",
     "Rogers Corp Datasheet（工艺值 εr=3.48，微带设计推荐 3.66）", 1),
    ("Rogers RT/duroid 5880", "高频介质基板", "2.20", "0.0009", "10 GHz @ 23°C",
     "Rogers Corp Datasheet（超低损耗 PTFE 玻璃纤维）", 1),
    ("Rogers RO4003C (设计值)", "高频介质基板", "3.55", "0.0027", "10 GHz @ 23°C",
     "Rogers Corp Datasheet（工艺值 εr=3.38）", 1),
    ("Taconic TLY-5", "高频介质基板", "2.20", "0.0009", "10 GHz",
     "Taconic Datasheet", 1),
    ("FR-4 (常规环氧玻纤)", "常规介质", "4.4", "0.02", "1–2.5 GHz 典型值",
     "工程常用基准（不同板厂 4.2–4.7，高频色散强，精确仿真需查板厂料号）", 1),
    ("Alumina 99.6% (氧化铝陶瓷)", "高频介质基板", "9.8", "0.0001", "10 GHz",
     "公开陶瓷基板典型参数", 1),
    ("PTFE (聚四氟乙烯)", "常规介质", "2.10", "0.0002", "10 GHz",
     "公开高分子介质手册典型值", 1),
    ("空气 / 干燥标准大气", "常规介质", "1.0006", "0", "微波频段",
     "标准大气常压参考值（近似取 1.0）", 1),
    ("退火铜 (Copper, IACS 100%)", "导体", "1", "σ = 5.8×10⁷ S/m", "20°C DC/趋肤模型",
     "IEC 60028 IACS 标准退火铜电导率", 1),
    ("银 (Silver)", "导体", "1", "σ = 6.3×10⁷ S/m", "20°C",
     "CRC 物理化学手册典型值", 1),
    ("金 (Gold)", "导体", "1", "σ = 4.1×10⁷ S/m", "20°C",
     "CRC 物理化学手册典型值", 1),
    ("铝 (Aluminum)", "导体", "1", "σ = 3.5×10⁷ S/m", "20°C",
     "CRC 物理化学手册典型值", 1),
]

BUILTIN_KNOWLEDGE = [
    ("CST 波导端口不在计算域边界", "L4", "CST",
     "波端口（Waveguide Port）必须紧贴计算域背景边界且垂直于传播方向。若端口被介质实体包裹或存在布尔残留零厚度面，会在剖分/求解前报错。处理：线框模式检查重合面，重新拾取 Face，保证端口外侧为背景材料且距离结构 ≥ λg/4。",
     "内置工程经验库"),
    ("S11 曲线离散尖刺与扫频欠采样/数值色散", "L3/L7", "通用",
     "若 S11 在离散频点出现深尖刺，先提高扫频点数（如 101→401）排除后处理欠采样；若加密网格后谐振/尖刺频率单调下移，说明主要由网格数值色散主导，应做 λg/15、λg/20、λg/25 收敛性对比。",
     "内置工程经验库"),
    ("FDTD CFL 稳定性条件与安全系数", "L5", "FDTD",
     "三维均匀网格 CFL 上限为 Δt ≤ Δ/(c·√3)。取 CFL=1.0 在色散介质、非均匀网格或 PML 边界内部极易发散，工程上常取安全系数 0.85–0.95，并通过末端能量衰减到 -30 dB 以下验证稳定性。",
     "内置工程经验库"),
    ("微带贴片天线带内失配（S11 偏高）排查顺序", "L6/L3", "通用",
     "优先低成本检查：1) 端口归一化阻抗（50 Ω）与参考面位置；2) 基板 εr 与厚度 h 单位是否混淆（mm vs mil）；3) 馈电点偏移与微带线宽 W50 是否匹配；最后再做网格收敛与 PML 外移。",
     "内置工程经验库"),
    ("小众/未公开材料电磁参数获取规范", "L2", "通用",
     "若磁性吸波材料或特种复合材料不属于公开标准材料库，禁止凭空编造精确的复介电常数 εr 或复磁导率 μr。仅可给出所属材料大类（铁氧体/羰基铁/复材）的典型区间并标注 [需核实]，并建议通过矢量网络分析仪配合波导法或同轴传输反射法（NRW 算法）实测获取。",
     "内置工程经验库"),
    ("报错码真实性核验与防幻觉规范", "通用", "通用",
     "遇到具体数字报错码（如 Error xxxx）或四面体网格奇异性等简短报错时，禁止凭记忆编造该编号在特定软件版本中的官方定义。若无法确认编号存在性，必须明确声明以对应版本官方手册为准，并要求补充完整日志堆栈与触发前最后一步操作。",
     "内置工程经验库"),
]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def get_conn():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with get_conn() as conn:
        conn.execute('PRAGMA secure_delete=ON')
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS materials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                cat TEXT NOT NULL,
                er TEXT NOT NULL,
                tand TEXT NOT NULL,
                freq TEXT NOT NULL DEFAULT '未注明',
                source TEXT NOT NULL,
                builtin INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS knowledge (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                layer TEXT NOT NULL DEFAULT '通用',
                software TEXT NOT NULL DEFAULT '通用',
                content TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT '个人笔记',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mod TEXT NOT NULL,
                ver TEXT NOT NULL,
                offline INTEGER NOT NULL DEFAULT 0,
                model TEXT NOT NULL,
                preview TEXT NOT NULL,
                text TEXT NOT NULL,
                thread_json TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                no TEXT NOT NULL,
                mod TEXT NOT NULL,
                topic TEXT NOT NULL,
                grp TEXT NOT NULL,
                tool TEXT NOT NULL,
                struct INTEGER NOT NULL,
                hallu INTEGER NOT NULL,
                logic INTEGER NOT NULL,
                tag INTEGER NOT NULL,
                homo INTEGER NOT NULL,
                sim TEXT DEFAULT '',
                note TEXT DEFAULT '',
                offline INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                base_url TEXT NOT NULL,
                api_key TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL,
                temp REAL NOT NULL DEFAULT 0.3,
                is_active INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_knowledge_layer_software ON knowledge(layer, software);
            CREATE INDEX IF NOT EXISTS idx_history_mod_created ON history(mod, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_records_mod_created ON records(mod, created_at DESC);
            """
        )

        # 初始化内置材料库
        cnt = conn.execute("SELECT COUNT(*) FROM materials").fetchone()[0]
        if cnt == 0:
            now = utc_now()
            conn.executemany(
                "INSERT INTO materials (name, cat, er, tand, freq, source, builtin, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [(*row, now) for row in BUILTIN_MATERIALS],
            )

        # 初始化/增量补全内置排错知识库（按标题去重，不覆盖用户条目）
        now = utc_now()
        existing_titles = {r[0] for r in conn.execute("SELECT title FROM knowledge").fetchall()}
        missing_kb = [(*row, now) for row in BUILTIN_KNOWLEDGE if row[0] not in existing_titles]
        if missing_kb:
            conn.executemany(
                "INSERT INTO knowledge (title, layer, software, content, source, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                missing_kb,
            )

        # 初始化默认模型预设
        pcnt = conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0]
        if pcnt == 0:
            now = utc_now()
            defaults = [
                ("DeepSeek", "https://api.deepseek.com/v1", "", "deepseek-chat", 0.3, 1, now),
                ("通义千问 (DashScope)", "https://dashscope.aliyuncs.com/compatible-mode/v1", "", "qwen-plus", 0.3, 0, now),
                ("Kimi (Moonshot)", "https://api.moonshot.cn/v1", "", "moonshot-v1-8k", 0.3, 0, now),
                ("本地 Ollama", "http://127.0.0.1:11434/v1", "", "qwen2.5:14b", 0.3, 0, now),
            ]
            conn.executemany(
                "INSERT INTO profiles (name, base_url, api_key, model, temp, is_active, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                defaults,
            )
        from .credentials import migrate_profiles
        migrate_profiles(conn)


DOMAIN_TERMS = [
    "波端口", "波导端口", "端口", "边界", "计算域", "零厚度",
    "s11", "尖刺", "扫频", "数值色散", "物理色散", "色散", "收敛",
    "cfl", "稳定性", "时间步", "发散", "pml", "fdtd", "网格",
    "微带", "失配", "阻抗", "归一化", "参考面", "馈电",
    "吸波", "磁性", "介电常数", "磁导率", "材料", "实测", "同轴法", "波导法",
    "报错码", "报错", "error", "singularity", "奇异", "四面体", "堆栈", "文献", "出处",
]
GENERIC_SOFTWARE = ("cst", "hfss", "comsol", "matlab")


def search_knowledge_for_rag(query: str, limit: int = 3) -> List[Dict[str, Any]]:
    """基于电磁领域词元加权的精准检索（避免仅因软件名 CST/HFSS 产生误召回）。"""
    q = (query or "").strip()
    if not q:
        return []
    q_low = q.lower()

    # 提取查询中出现的领域关键词（排除泛软件名）
    matched_terms = [t for t in DOMAIN_TERMS if t in q_low]
    # 补充查询中的英文技术词（长度 >= 4 且非泛软件名）
    for tok in q_low.replace("，", " ").replace("。", " ").replace(":", " ").replace(",", " ").split():
        if tok.isascii() and len(tok) >= 4 and tok not in GENERIC_SOFTWARE and tok not in matched_terms:
            matched_terms.append(tok)

    if not matched_terms:
        return []

    with get_conn() as conn:
        rows = conn.execute("SELECT id, title, layer, software, content, source FROM knowledge").fetchall()

    scored = []
    for r in rows:
        title_low = r["title"].lower()
        content_low = r["content"].lower()
        tech_score = 0
        for term in matched_terms:
            if term in title_low:
                tech_score += 3
            elif term in content_low:
                tech_score += 2
        if tech_score < 3:
            continue
        # 仅在已有领域相关性时，软件名匹配才作为轻微加分
        sw_low = r["software"].lower()
        sw_bonus = 1 if (sw_low != "通用" and sw_low in q_low) else 0
        scored.append((tech_score + sw_bonus, dict(r)))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in scored[:limit]]

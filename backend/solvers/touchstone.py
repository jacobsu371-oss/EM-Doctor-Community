"""Touchstone 1.x 的一、二端口 S 参数解析和特征提取。"""
import math
from typing import Any, Dict, List

UNIT_MUL_TO_GHZ = {"HZ": 1e-9, "KHZ": 1e-6, "MHZ": 1e-3, "GHZ": 1.0}


def parse_touchstone(text: str, filename: str = "data.s1p", *, full_precision=False) -> Dict[str, Any]:
    freq_scale = 1.0
    fmt = "MA"
    z_ref = 50.0
    raw_nums: List[float] = []
    data_started = False
    options_seen = False

    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.split("!")[0].strip()
        if not line:
            continue
        if line.startswith("#"):
            if data_started or options_seen:
                raise ValueError("选项行必须仅出现一次并位于数据之前")
            options_seen = True
            toks = line[1:].strip().upper().split()
            # 省略的选项采用 Touchstone 1.x 默认值 GHz/S/MA/50 Ω。
            if toks and toks[0] in UNIT_MUL_TO_GHZ:
                freq_scale = UNIT_MUL_TO_GHZ[toks.pop(0)]
            if toks and toks[0] == 'S':
                toks.pop(0)
            if toks and toks[0] in ('DB', 'MA', 'RI'):
                fmt = toks.pop(0)
            if toks:
                if len(toks) != 2 or toks[0] != 'R':
                    raise ValueError("仅支持 S 参数，或选项行格式不受支持")
                try:
                    z_ref = float(toks[1])
                except ValueError:
                    raise ValueError("参考阻抗必须为正的有限数值")
            if not math.isfinite(z_ref) or z_ref <= 0:
                raise ValueError("不支持的 Touchstone 选项行")
            continue
        if line.startswith('['):
            raise ValueError("当前解析器仅支持 Touchstone 1.x")
        parts: List[float] = []
        for tk in line.split():
            try:
                parts.append(float(tk))
            except ValueError:
                raise ValueError(f"第 {line_number} 行含非数值数据")
        if not all(math.isfinite(value) for value in parts):
            raise ValueError(f"第 {line_number} 行含 NaN 或 Infinity")
        data_started = True
        raw_nums.extend(parts)

    lower = filename.lower()
    if not lower.endswith(('.s1p', '.s2p')):
        raise ValueError("仅支持 .s1p 或 .s2p 文件")
    if not math.isfinite(z_ref) or z_ref <= 0:
        raise ValueError("参考阻抗必须为正的有限数值")
    is_2p = lower.endswith(".s2p")
    stride = 9 if is_2p else 3
    if len(raw_nums) % stride:
        raise ValueError("Touchstone 数据不完整，存在截断的频点记录")

    def to_db(a: float, b: float) -> float:
        if fmt == "DB":
            return a
        if fmt == "MA":
            if a < 0:
                raise ValueError("MA 幅值必须非负")
            return 20.0 * math.log10(max(1e-12, abs(a)))
        magnitude = math.hypot(a, b)
        if not math.isfinite(magnitude):
            raise ValueError("复数幅值溢出")
        return 20.0 * math.log10(max(1e-12, magnitude))

    pts = []
    for i in range(0, len(raw_nums) - stride + 1, stride):
        f_ghz = raw_nums[i] * freq_scale
        if f_ghz < 0 or not math.isfinite(f_ghz):
            raise ValueError("频率必须为非负的有限数值")
        if pts and f_ghz <= pts[-1]['f']:
            raise ValueError("频率必须严格递增且不能重复")
        if fmt == 'MA' and any(value < 0 for value in raw_nums[i + 1:i + stride:2]):
            raise ValueError("MA 幅值必须非负")
        s11 = to_db(raw_nums[i + 1], raw_nums[i + 2])
        s21 = to_db(raw_nums[i + 3], raw_nums[i + 4]) if is_2p else None
        pts.append({"f": f_ghz, "s11": s11 if full_precision else round(s11, 4),
                    "s21": s21 if full_precision or s21 is None else round(s21, 4)})

    if len(pts) < 3:
        raise ValueError("有效数据点少于 3 个，请确认是标准 Touchstone (.s1p/.s2p) 文本文件")

    return _analyze(pts, filename, is_2p, fmt, z_ref)


def _analyze(pts: List[Dict[str, Any]], filename: str, is_2p: bool, fmt: str, z_ref: float) -> Dict[str, Any]:
    min_idx = min(range(len(pts)), key=lambda i: pts[i]["s11"])
    min_pt = pts[min_idx]
    max_s21_pt = max(pts, key=lambda p: p["s21"]) if is_2p else None

    spikes = []
    for i in range(1, len(pts) - 1):
        d_l = pts[i]["s11"] - pts[i - 1]["s11"]
        d_r = pts[i]["s11"] - pts[i + 1]["s11"]
        avg_n = (pts[i - 1]["s11"] + pts[i + 1]["s11"]) / 2.0
        if d_l * d_r > 0 and abs(pts[i]["s11"] - avg_n) >= 3.5:
            spikes.append({
                "f": pts[i]["f"],
                "s11": pts[i]["s11"],
                "jump": round(pts[i]["s11"] - avg_n, 2),
            })

    best_band = None
    cur_start = None
    for i in range(len(pts) + 1):
        ok = i < len(pts) and pts[i]["s11"] <= -10.0
        if ok and cur_start is None:
            cur_start = i
        if not ok and cur_start is not None:
            end = i - 1
            if end > cur_start:
                bw = pts[end]["f"] - pts[cur_start]["f"]
                has_res = cur_start <= min_idx <= end
                if (
                    best_band is None
                    or (has_res and not best_band["has_res"])
                    or (has_res == best_band["has_res"] and bw > best_band["bw"])
                ):
                    best_band = {"start": pts[cur_start]["f"], "end": pts[end]["f"], "bw": bw, "has_res": has_res}
            cur_start = None

    return {
        # 当前实现使用内置解析器；避免把未实际调用的可选库写入结果。
        "engine": "builtin-touchstone",
        "filename": filename,
        "is_2p": is_2p,
        "fmt": fmt,
        "z_ref": z_ref,
        "n_points": len(pts),
        "f_min_ghz": pts[0]["f"],
        "f_max_ghz": pts[-1]["f"],
        "f_res_ghz": min_pt["f"],
        "min_s11_db": min_pt["s11"],
        "bw10_ghz": round(best_band["bw"], 5) if best_band else 0.0,
        "bw10_start_ghz": best_band["start"] if best_band else None,
        "bw10_end_ghz": best_band["end"] if best_band else None,
        "spikes": spikes,
        "max_s21_db": max_s21_pt["s21"] if max_s21_pt else None,
        "max_s21_f_ghz": max_s21_pt["f"] if max_s21_pt else None,
        "points": pts,
    }

"""确定性电磁工程计算引擎（CODATA 常数 / 网格与 CFL / 微带线 / 波导 / 趋肤深度）"""
import math
from typing import Any, Dict, Optional

# CODATA 精确物理常数
C0 = 299_792_458.0  # m/s
MU0 = 4.0 * math.pi * 1e-7  # H/m
EPS0 = 1.0 / (MU0 * C0 * C0)  # F/m
ETA0 = math.sqrt(MU0 / EPS0)  # Ω (~376.7303)


def calc_mesh_and_cfl(
    f0_ghz: float,
    bw_pct: float = 0.0,
    er: float = 1.0,
    dmin_mm: Optional[float] = None,
    cells_per_lambda: float = 20.0,
    cfl_safety: float = 0.95,
) -> Dict[str, Any]:
    if f0_ghz <= 0 or er <= 0 or cells_per_lambda <= 0:
        raise ValueError("f0_ghz、er、cells_per_lambda 必须为正数")
    c0_mm_ghz = C0 * 1e-6  # 299.792458 mm·GHz
    lam0_mm = c0_mm_ghz / f0_ghz
    sqrt_er = math.sqrt(er)
    lamg_mm = lam0_mm / sqrt_er
    fmax_ghz = f0_ghz * (1.0 + max(0.0, bw_pct) / 200.0)
    lamg_min_mm = c0_mm_ghz / (fmax_ghz * sqrt_er)
    dx_mm = lamg_min_mm / cells_per_lambda
    dt_cfl_ps = (dx_mm * 1e-3) / (C0 * math.sqrt(3.0)) * 1e12
    dt_rec_ps = dt_cfl_ps * cfl_safety

    dmin_ratio = None
    dmin_advice = None
    if dmin_mm is not None and dmin_mm > 0:
        dmin_ratio = dmin_mm / dx_mm
        if dmin_ratio < 2.0:
            dmin_advice = f"全局网格无法分辨最小特征（d_min/Δ={dmin_ratio:.2f}），建议局部加密至 ≤ {dmin_mm / 2.5:.3f} mm"
        else:
            dmin_advice = f"全局网格可分辨最小特征（d_min/Δ={dmin_ratio:.2f}）"

    return {
        "lam0_mm": round(lam0_mm, 3),
        "lamg_mm": round(lamg_mm, 3),
        "fmax_ghz": round(fmax_ghz, 4),
        "lamg_min_mm": round(lamg_min_mm, 3),
        "dx_mm": round(dx_mm, 4),
        "dt_cfl_ps": round(dt_cfl_ps, 3),
        "dt_rec_ps": round(dt_rec_ps, 3),
        "dmin_ratio": round(dmin_ratio, 3) if dmin_ratio is not None else None,
        "dmin_advice": dmin_advice,
        "formula": "λ0=c0/f0, λg=λ0/√εr, Δt_CFL=Δ/(c0·√3)",
    }


def calc_microstrip(er: float, w_mm: float, h_mm: float, target_z0: float = 50.0) -> Dict[str, Any]:
    """Hammerstad-Jensen 准静态微带线特征阻抗与反算目标阻抗线宽"""
    if er <= 0 or w_mm <= 0 or h_mm <= 0:
        raise ValueError("er、w_mm、h_mm 必须为正数")

    def _eval(w: float):
        u = w / h_mm
        eeff = (er + 1.0) / 2.0 + ((er - 1.0) / 2.0) * (
            1.0 / math.sqrt(1.0 + 12.0 / u) + (0.04 * (1.0 - u) ** 2 if u < 1.0 else 0.0)
        )
        if u <= 1.0:
            z0 = (60.0 / math.sqrt(eeff)) * math.log(8.0 / u + 0.25 * u)
        else:
            z0 = (120.0 * math.pi) / (math.sqrt(eeff) * (u + 1.393 + 0.667 * math.log(u + 1.444)))
        return eeff, z0

    eeff, z0 = _eval(w_mm)

    lo, hi = 0.01 * h_mm, 20.0 * h_mm
    for _ in range(45):
        mid = (lo + hi) / 2.0
        if _eval(mid)[1] > target_z0:
            lo = mid
        else:
            hi = mid
    w_target = (lo + hi) / 2.0
    return {
        "er": er,
        "w_mm": w_mm,
        "h_mm": h_mm,
        "eeff": round(eeff, 4),
        "z0_ohm": round(z0, 2),
        "target_z0_ohm": target_z0,
        "w_target_mm": round(w_target, 3),
        "formula": "Hammerstad-Jensen 准静态微带线模型",
    }


def calc_waveguide_cutoff(
    kind: str,
    a_mm: float,
    b_mm: float = 0.0,
    er: float = 1.0,
) -> Dict[str, Any]:
    """矩形波导 (TE10/TE20/TE01) 或圆波导 (TE11/TM01) 截止频率计算"""
    if a_mm <= 0 or er <= 0:
        raise ValueError("尺寸与 εr 必须为正数")
    v = C0 / math.sqrt(er)
    if kind == "circular":
        r_m = (a_mm * 1e-3) / 2.0  # a_mm 为直径
        fc_te11 = (1.84118 * v) / (2.0 * math.pi * r_m) / 1e9
        fc_tm01 = (2.40483 * v) / (2.0 * math.pi * r_m) / 1e9
        return {
            "kind": "圆波导",
            "diameter_mm": a_mm,
            "er": er,
            "dominant_mode": "TE11",
            "fc_dominant_ghz": round(fc_te11, 4),
            "fc_next_mode": "TM01",
            "fc_next_ghz": round(fc_tm01, 4),
            "single_mode_band_ghz": f"{fc_te11:.3f} – {fc_tm01:.3f} GHz",
        }
    else:
        a_m = a_mm * 1e-3
        b_m = (b_mm if b_mm > 0 else a_mm / 2.0) * 1e-3
        fc_te10 = (v / (2.0 * a_m)) / 1e9
        fc_te20 = (v / a_m) / 1e9
        fc_te01 = (v / (2.0 * b_m)) / 1e9
        fc_next = min(fc_te20, fc_te01)
        next_name = "TE20" if fc_te20 <= fc_te01 else "TE01"
        return {
            "kind": "矩形波导",
            "a_mm": a_mm,
            "b_mm": round(b_m * 1e3, 3),
            "er": er,
            "dominant_mode": "TE10",
            "fc_dominant_ghz": round(fc_te10, 4),
            "fc_next_mode": next_name,
            "fc_next_ghz": round(fc_next, 4),
            "single_mode_band_ghz": f"{fc_te10:.3f} – {fc_next:.3f} GHz",
        }


def calc_skin_depth(f_ghz: float, sigma_s_m: float = 5.8e7, mur: float = 1.0) -> Dict[str, Any]:
    """良导体趋肤深度 δ = 1 / √(π f μ σ)"""
    if f_ghz <= 0 or sigma_s_m <= 0 or mur <= 0:
        raise ValueError("频率、电导率与磁导率必须为正数")
    f_hz = f_ghz * 1e9
    delta_m = 1.0 / math.sqrt(math.pi * f_hz * MU0 * mur * sigma_s_m)
    rs_ohm = math.sqrt(math.pi * f_hz * MU0 * mur / sigma_s_m)
    return {
        "f_ghz": f_ghz,
        "sigma_s_m": sigma_s_m,
        "mur": mur,
        "skin_depth_um": round(delta_m * 1e6, 4),
        "surface_resistance_ohm": round(rs_ohm, 5),
        "formula": "δ = 1/√(π f μ σ), Rs = √(π f μ / σ)",
    }

"""真实 1D Maxwell Yee 网格 FDTD 数值求解器（基于 NumPy）
用于验证 CFL 稳定性条件、介质板反射/透射、数值色散与吸收边界效果。
"""
import math
from typing import Any, Dict, List

import numpy as np

from .em_calc import C0, ETA0


def run_fdtd_1d(
    nx: int = 240,
    steps: int = 320,
    cfl: float = 0.95,
    slab_er: float = 4.4,
    slab_start_frac: float = 0.55,
    slab_end_frac: float = 0.72,
    pulse_width: float = 12.0,
) -> Dict[str, Any]:
    """运行真实 1D TEz (Ez, Hy) Yee 网格时域有限差分仿真并返回波形快照与稳定性诊断"""
    nx = max(80, min(600, int(nx)))
    steps = max(40, min(1200, int(steps)))
    cfl = max(0.1, min(1.3, float(cfl)))
    slab_er = max(1.0, min(50.0, float(slab_er)))

    ez = np.zeros(nx, dtype=np.float64)
    hy = np.zeros(nx - 1, dtype=np.float64)
    eps_r = np.ones(nx, dtype=np.float64)

    s_start = max(10, min(nx - 20, int(nx * slab_start_frac)))
    s_end = max(s_start + 2, min(nx - 10, int(nx * slab_end_frac)))
    eps_r[s_start:s_end] = slab_er

    src_pos = max(15, int(nx * 0.25))
    t0 = 4.0 * pulse_width

    # 1D Mur 一阶吸收边界系数
    mur_c = (cfl - 1.0) / (cfl + 1.0)

    snapshots: List[Dict[str, Any]] = []
    snap_interval = max(1, steps // 16)
    diverged = False
    diverge_step = None
    max_abs_e = 0.0

    for n in range(steps):
        ez_left_old = ez[1]
        ez_right_old = ez[-2]

        # 更新磁场 Hy
        hy += (cfl / ETA0) * (ez[1:] - ez[:-1])

        # 更新电场 Ez
        ez[1:-1] += (cfl * ETA0 / eps_r[1:-1]) * (hy[1:] - hy[:-1])

        # 高斯软源激励
        ez[src_pos] += math.exp(-0.5 * ((n - t0) / pulse_width) ** 2)

        # 一阶 Mur 吸收边界
        ez[0] = ez_left_old + mur_c * (ez[1] - ez[0])
        ez[-1] = ez_right_old + mur_c * (ez[-2] - ez[-1])

        cur_max = float(np.max(np.abs(ez)))
        if cur_max > max_abs_e:
            max_abs_e = cur_max

        if not math.isfinite(cur_max) or cur_max > 1e4:
            diverged = True
            diverge_step = n
            snapshots.append({
                "step": n,
                "ez": [round(float(np.clip(v, -1e3, 1e3)) if math.isfinite(v) else 0.0, 4) for v in ez],
            })
            break

        if n % snap_interval == 0 or n == steps - 1:
            snapshots.append({
                "step": n,
                "ez": [round(float(v), 4) for v in ez],
            })

    # 理论正入射单界面反射率参考 |Γ| = |(1 - √εr)/(1 + √εr)|
    gamma_theory = abs((1.0 - math.sqrt(slab_er)) / (1.0 + math.sqrt(slab_er)))

    return {
        "nx": nx,
        "steps_requested": steps,
        "steps_completed": diverge_step if diverged else steps,
        "cfl": cfl,
        "slab_er": slab_er,
        "slab_range": [s_start, s_end],
        "src_pos": src_pos,
        "diverged": diverged,
        "diverge_step": diverge_step,
        "max_abs_e": round(max_abs_e, 4) if math.isfinite(max_abs_e) else None,
        "single_interface_reflection_theory": round(gamma_theory, 4),
        "stability_note": (
            f"在第 {diverge_step} 步发生数值发散。" + (
                f"CFL={cfl} 超过 1，请减小时间步长并重新检查。" if cfl > 1
                else "请检查网格、激励幅度和边界条件。")
            if diverged
            else f"当前时间窗内未检测到发散，最大场幅 {max_abs_e:.3f}。" + (
                f"CFL={cfl} 超过 1，建议减小时间步长。" if cfl > 1 else f"CFL={cfl}。")
        ),
        "snapshots": snapshots,
    }

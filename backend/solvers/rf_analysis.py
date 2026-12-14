"""可选 scikit-rf 分析，不改变现有严格解析器和 HFSS 验证路径。"""
import io
import math
import re

from .touchstone import parse_touchstone


def analyze_rf(text, filename):
    try:
        import numpy as np
        import skrf
    except ImportError as exc:
        raise RuntimeError('高级射频分析需要安装 requirements-integrations.txt 中的 scikit-rf') from exc
    match = re.fullmatch(r'[^/\\]+\.s(\d+)p', filename, re.I)
    if not match or not 1 <= int(match[1]) <= 16:
        raise ValueError('高级分析支持一至十六端口 .sNp 文件，文件名不能包含路径')
    ports = int(match[1])
    if ports <= 2:
        parse_touchstone(text, filename)  # 保留既有格式、频率和非有限值防护。
    else:
        _validate_multiport(text, ports)
    stream = io.StringIO(text)
    stream.name = filename
    try:
        network = skrf.Network(stream)
    except Exception as exc:
        raise ValueError('scikit-rf 无法读取该 Touchstone 文件') from exc
    if network.nports != ports or len(network.f) < 3 or not np.all(np.isfinite(network.s)):
        raise ValueError('网络端口数、频点或复数 S 参数无效')
    if (not np.all(np.isfinite(network.f)) or np.any(np.diff(network.f) <= 0)
            or np.any(network.f < 0) or not np.all(np.isfinite(network.z0))):
        raise ValueError('网络频率或参考阻抗无效')
    try:
        singular = np.linalg.svd(network.s, compute_uv=False)
    except np.linalg.LinAlgError as exc:
        raise ValueError('网络矩阵无法可靠分解，请检查数据数值范围') from exc
    if not np.all(np.isfinite(singular)):
        raise ValueError('网络数值范围过大，无法可靠分析')
    peak = float(np.max(singular))
    reciprocity = float(np.max(np.abs(network.s - np.swapaxes(network.s, 1, 2))))
    summaries = []
    for port in range(ports):
        db = 20 * np.log10(np.maximum(np.abs(network.s[:, port, port]), 1e-12))
        index = int(np.argmin(db))
        summaries.append(dict(port=port + 1, min_sii_db=float(db[index]), frequency_ghz=float(network.f[index] / 1e9)))
    result = dict(engine='scikit-rf', library_version=skrf.__version__, n_ports=ports, n_points=len(network.f),
        f_min_ghz=float(network.f[0] / 1e9), f_max_ghz=float(network.f[-1] / 1e9),
        max_singular_value=peak, passivity_within_tolerance=peak <= 1 + 1e-6,
        reciprocity_max_abs_error=reciprocity, port_summary=summaries,
        accuracy_verified=False, note='仅对导出网络数据做基础无源性与互易性检查，不替代网格收敛或实测精度验收')
    return result


def _validate_multiport(text, ports):
    """约束 Touchstone 1.x，库的宽容解析不能吞掉截断和非法数据。"""
    numbers, header, started = [], False, False
    fmt, factor = 'MA', 1e9
    for raw in text.splitlines():
        line = raw.split('!', 1)[0].strip()
        if not line:
            continue
        if line.startswith('['):
            raise ValueError('当前高级分析仅接受 Touchstone 1.x')
        if line.startswith('#'):
            if header or started:
                raise ValueError('选项行必须唯一并位于数据之前')
            tokens = line[1:].upper().split()
            if tokens and tokens[0] in ('HZ', 'KHZ', 'MHZ', 'GHZ'):
                factor = dict(HZ=1, KHZ=1e3, MHZ=1e6, GHZ=1e9)[tokens.pop(0)]
            if tokens and tokens[0] == 'S':
                tokens.pop(0)
            if tokens and tokens[0] in ('MA', 'DB', 'RI'):
                fmt = tokens.pop(0)
            if tokens:
                if len(tokens) != 2 or tokens[0] != 'R' or not math.isfinite(float(tokens[1])) or float(tokens[1]) <= 0:
                    raise ValueError('参考阻抗或 S 参数选项行无效')
            header = True
        else:
            started = True
            try:
                values = [float(v) for v in line.split()]
            except ValueError as exc:
                raise ValueError('网络数据必须为数值') from exc
            if not all(math.isfinite(v) for v in values):
                raise ValueError('网络数据含 NaN 或 Infinity')
            numbers.extend(values)
    stride = 1 + 2 * ports * ports
    if len(numbers) < 3 * stride or len(numbers) % stride:
        raise ValueError('网络数据截断或频点不足')
    previous = -1.0
    for start in range(0, len(numbers), stride):
        frequency = numbers[start] * factor
        if not math.isfinite(frequency) or frequency < 0 or frequency <= previous:
            raise ValueError('频率必须为非负、有限且严格递增')
        previous = frequency
        if fmt == 'MA' and any(v < 0 for v in numbers[start + 1:start + stride:2]):
            raise ValueError('MA 幅值必须非负')

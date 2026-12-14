"""用 Optuna 决定候选参数，仍由现有 HFSS 适配器执行和验证每次真实求解。"""
import json
import math
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .adapters import HFSSParams
from .base import SolverEngine, SolverResult, SolverExecutionError, get_engine
from .hfss_native import ARTIFACT_DIR, collect_artifacts
from .hfss_recovery import current_job
from .trial_cache import cache, fingerprint
from ..solvers.touchstone import parse_touchstone


def band_metrics(points, low, high):
    """对已严格解析的数据按频点等权，使用最大值平移避免功率转换溢出。"""
    def close(a, b):
        return math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-14)

    if not 0 <= low < high or not math.isfinite(high) or len(points) < 3:
        raise ValueError('需要有效频带及至少三个频点')
    first, last = points[0]['f'], points[-1]['f']
    if (low < first and not close(low, first)) or (high > last and not close(high, last)):
        raise ValueError('目标频带超出实际扫频范围')
    values = [p['s11'] for p in points if low <= p['f'] <= high
              or close(p['f'], low) or close(p['f'], high)]
    if len(values) < 3 or not all(map(math.isfinite, values)):
        raise ValueError('带内需要至少三个有限采样点')
    worst = max(values)
    power = math.fsum(10 ** ((v - worst) / 10) for v in values) / len(values)
    return dict(n_points=len(values), worst_s11_db=worst,
                mean_reflected_power_db=worst + 10 * math.log10(power))


def score_trial(config, summary, record):
    if config.band_ghz:
        name = summary['network']['filename']
        if name not in ('network.s1p', 'network.s2p'):
            raise ValueError('缺少有效网络文件')
        folder = ARTIFACT_DIR / str(UUID(summary['run_id']))
        path = folder / name
        if path.is_symlink() or folder.resolve().parent != ARTIFACT_DIR.resolve():
            raise ValueError('网络文件路径无效')
        data = parse_touchstone(path.read_text(encoding='utf-8-sig'), name, full_precision=True)
        metrics = band_metrics(data['points'], *config.band_ghz)
        record['band_metrics'] = metrics
        if config.s11_limit_db is not None and metrics['worst_s11_db'] > config.s11_limit_db:
            raise ValueError('带内最差 S11 超出约束，候选不合格')
        return metrics[config.objective]
    key = 'min_s11_db' if config.objective == 'min_s11_db' else 'bw10_ghz'
    return summary.get('network', {}).get(key)


def interrupted_optimizations(root):
    """启动时找回有界搜索的逐轮记录；不重新运行已经中断的工业计算。"""
    recovered = {}
    for path in root.glob('*/trials.json'):
        folder = path.parent
        try:
            UUID(folder.name)
            if path.is_symlink() or folder.resolve().parent != root.resolve():
                continue
            document = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(document, dict) or not document.get('job_id'):
                continue
            artifacts = collect_artifacts(folder)
            for trial in document.get('trials', []):
                summary = trial.get('summary') or trial.get('failure', {}).get('summary', {})
                run_id = str(UUID(summary['run_id'])) if summary.get('run_id') else None
                if run_id and (root / run_id).is_dir() and (root / run_id).resolve().parent == root.resolve():
                    artifacts.extend(collect_artifacts(root / run_id))
            recovered[document['job_id']] = dict(summary=dict(run_id=folder.name, trials=document.get('trials', []),
                validation_status='interrupted', accuracy_verified=False), artifacts=artifacts,
                diagnostics=[dict(level='warning', code='OPTIMIZATION_INTERRUPTED', message='参数搜索已中断，保留已完成轮次，不自动续跑')])
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    return recovered


class SearchVariable(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    name: str = Field(pattern=r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
    low: float = Field(ge=-1e9, le=1e9)
    high: float = Field(ge=-1e9, le=1e9)
    unit: Literal['', 'mm', 'cm', 'um', 'nm', 'm', 'GHz', 'MHz', 'kHz', 'Hz', 'deg'] = ''

    @model_validator(mode='after')
    def check_range(self):
        if self.high <= self.low:
            raise ValueError('参数上界必须大于下界')
        return self


class OptimizationParams(BaseModel):
    model_config = ConfigDict(extra='forbid')
    base_params: HFSSParams
    search_space: list[SearchVariable] = Field(min_length=1, max_length=4)
    n_trials: int = Field(default=3, ge=1, le=12)
    objective: Literal['min_s11_db', 'max_bw10_ghz', 'worst_s11_db', 'mean_reflected_power_db'] = 'min_s11_db'
    band_ghz: list[float] | None = Field(default=None, min_length=2, max_length=2)
    s11_limit_db: float | None = Field(default=None, allow_inf_nan=False)
    reuse_verified: bool = False
    startup_trials: int | None = Field(default=None, ge=1, le=12)
    sampling_strategy: Literal['tpe'] = 'tpe'
    seed: int = Field(default=0, ge=0, le=2**31 - 1)

    @model_validator(mode='after')
    def check_outputs(self):
        if (self.objective in ('worst_s11_db', 'mean_reflected_power_db')) != (self.band_ghz is not None):
            raise ValueError('仅两种频带目标必须且允许提供 band_ghz')
        if self.band_ghz and not (0 <= self.band_ghz[0] < self.band_ghz[1] < math.inf):
            raise ValueError('频带需要非负、有限、递增的 GHz 边界')
        if self.s11_limit_db is not None and not self.band_ghz:
            raise ValueError('带内 S11 约束必须指定频带目标')
        if self.startup_trials and self.startup_trials > self.n_trials:
            raise ValueError('初始采样次数不能超过总预算')
        if len(set(self.base_params.variables).union(v.name for v in self.search_space)) > 16:
            raise ValueError('设计变量总数超出限制')
        names = [v.name for v in self.search_space]
        if len(set(names)) != len(names):
            raise ValueError('搜索变量不能重复')
        if not {'touchstone', 'convergence'} <= set(self.base_params.outputs):
            raise ValueError('参数优化必须导出 S 参数和收敛报告')
        return self


class OptimizationEngine(SolverEngine):
    name = 'hfss-optimize'
    kind = 'industrial'

    def available(self):
        import importlib.util
        return importlib.util.find_spec('optuna') is not None and get_engine('hfss').available()

    def describe(self):
        return {**super().describe(), 'parameter_schema': OptimizationParams.model_json_schema(),
                'capabilities': ['bounded_parameter_search', 'validated_trials']}

    def validate_params(self, params):
        parsed = OptimizationParams.model_validate(params).model_dump()
        parsed['base_params'] = get_engine('hfss').validate_params(parsed['base_params'])
        return parsed

    def run(self, params):
        try:
            import optuna
        except ImportError as exc:
            raise SolverExecutionError('参数优化需要安装 requirements-integrations.txt') from exc
        config = OptimizationParams.model_validate(params)
        folder = ARTIFACT_DIR / str(uuid4())
        folder.mkdir(parents=True)
        trials, artifacts = [], []
        faults = []

        def checkpoint():
            pending = folder / 'trials.pending'
            pending.write_text(json.dumps(dict(job_id=current_job.get(), objective=config.objective, trials=trials),
                ensure_ascii=False, allow_nan=False, indent=2), encoding='utf-8')
            pending.replace(folder / 'trials.json')

        checkpoint()
        direction = 'maximize' if config.objective == 'max_bw10_ghz' else 'minimize'
        startup = config.startup_trials or min(config.n_trials, max(2, config.n_trials // 3))
        study = optuna.create_study(direction=direction, sampler=optuna.samplers.TPESampler(
            seed=config.seed, n_startup_trials=startup))
        for _ in range(config.n_trials):
            source = 'tpe'
            trial = study.ask()
            candidate = {v.name: trial.suggest_float(v.name, v.low, v.high) for v in config.search_space}
            inputs = config.base_params.model_dump()
            inputs['variables'].update({v.name: '%.12g%s' % (candidate[v.name], v.unit) for v in config.search_space})
            record = dict(number=trial.number, variables=inputs['variables'], candidate=candidate,
                          proposal_source=source, score=None, valid=False)
            try:
                key = fingerprint(inputs) if config.reuse_verified else None
                result = cache.lookup(ARTIFACT_DIR, key) if key else None
                record['cache_hit'] = result is not None
                if result is None:
                    result = get_engine('hfss').run(inputs)
                else:
                    record['original_timings'] = result.summary.pop('timings', None)
                artifacts.extend(result.artifacts)
                record['summary'] = result.summary
                if (result.status != 'completed' or result.summary.get('convergence_status') != 'converged'
                        or result.summary.get('project_verified') is not True
                        or result.summary.get('project_saved') is not True
                        or result.summary.get('validation_status') != 'passed_basic_checks'):
                    raise ValueError('本轮未通过收敛或保存重开检查，不能作为优化目标')
                score = score_trial(config, result.summary, record)
                if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
                    raise ValueError('本轮缺少有限的目标指标')
                if key and not record['cache_hit'] and fingerprint(inputs) == key:
                    cache.remember(ARTIFACT_DIR, key, result)
                study.tell(trial, score)
                record.update(score=score, valid=True)
            except Exception as exc:
                if isinstance(exc, SolverExecutionError):
                    record['failure'] = exc.result
                    fault = exc.result['summary'].get('fault')
                    if fault:
                        faults.append(dict(fault, trial_number=trial.number))
                    artifacts.extend(exc.result.get('artifacts', []))
                record['error'] = str(exc)
                study.tell(trial, state=optuna.trial.TrialState.FAIL)
            trials.append(record)
            checkpoint()
        valid = [item for item in trials if item['valid']]
        best = (min(valid, key=lambda item: item['score']) if direction == 'minimize'
                else max(valid, key=lambda item: item['score'])) if valid else None
        summary = dict(run_id=folder.name, objective=config.objective, n_trials=len(trials),
                       faults=faults,
                       band_ghz=config.band_ghz, s11_limit_db=config.s11_limit_db, startup_trials=startup,
                       sampling_strategy=config.sampling_strategy,
                       cache_hits=sum(bool(t.get('cache_hit')) for t in trials),
                       valid_trials=len(valid), best=best, trials=trials, accuracy_verified=False,
                       validation_status='passed_basic_checks' if best else 'failed')
        artifacts.extend(collect_artifacts(folder))
        diagnostics = [dict(level='info' if best else 'error', code='BOUNDED_PARAMETER_SEARCH',
            message='已完成有限次搜索；最优仅指本次候选中的最佳值，不代表全局最优或精度验收')]
        if not best:
            failure = SolverExecutionError('所有候选均未通过验证，请查看每轮诊断', summary=summary, artifacts=artifacts)
            failure.result['diagnostics'].extend(faults)
            raise failure
        diagnostics.extend(faults)
        return SolverResult('completed', summary=summary, artifacts=artifacts, diagnostics=diagnostics)

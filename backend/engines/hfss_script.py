# -*- coding: utf-8 -*-
"""由 AEDT 自带 IronPython 执行，输入来自同目录 request.json。"""
import json
import math
import os
import re
import traceback
try:
    import clr
    clr.AddReference('System')
except Exception:
    pass
from System.Diagnostics import Stopwatch
import ScriptEnv

folder = os.path.dirname(__file__)
project = None
result = {'success': False, 'exports': [], 'warnings': []}


def _sanitize_ms(value):
    number = float(value)
    if math.isnan(number) or math.isinf(number) or number < 0.0:
        return 0.0
    return round(number, 6)


class _StageContext(object):
    def __init__(self, recorder, name):
        self._recorder = recorder
        self._name = name
        self._watch = None

    def __enter__(self):
        self._watch = Stopwatch.StartNew()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._recorder._finish_stage(self._name, self._watch, exc_type is None)
        return False


class _TimingRecorder(object):
    def __init__(self):
        self._total_watch = Stopwatch.StartNew()
        self._stages = {}
        self._completed = []
        self._failed_stage = None
        self._total = None

    def stage(self, name):
        return _StageContext(self, name)

    def _finish_stage(self, name, watch, succeeded):
        watch.Stop()
        self._stages[name] = _sanitize_ms(watch.Elapsed.TotalMilliseconds)
        if succeeded:
            self._completed.append(name)
        elif self._failed_stage is None:
            self._failed_stage = name

    def finish(self):
        if self._total is None:
            self._total_watch.Stop()
            self._total = _sanitize_ms(self._total_watch.Elapsed.TotalMilliseconds)
        payload = {
            'clock': 'System.Diagnostics.Stopwatch',
            'stages': dict(self._stages),
            'completed_stages': list(self._completed),
            'total': self._total,
        }
        if self._failed_stage is not None:
            payload['failed_stage'] = self._failed_stage
        return payload


def fingerprint(design):
    editor = design.SetActiveEditor('3D Modeler')
    objects = {group: sorted(list(editor.GetObjectsInGroup(group))) for group in ('Solids', 'Sheets')}
    return dict(objects=objects, bounds=list(editor.GetModelBoundingBox()),
        faces={name: sorted([int(face) for face in editor.GetFaceIDs(name)])
               for group in objects.values() for name in group},
        ports=list(design.GetModule('BoundarySetup').GetExcitations()),
        boundaries=list(design.GetModule('BoundarySetup').GetBoundaries()),
        setups=list(design.GetModule('AnalysisSetup').GetSetups()))


def same_quantity(requested, actual):
    units = {'': ('number', 1), 'm': ('length', 1), 'cm': ('length', .01),
        'mm': ('length', .001), 'um': ('length', 1e-6), 'nm': ('length', 1e-9),
        'Hz': ('frequency', 1), 'kHz': ('frequency', 1e3), 'MHz': ('frequency', 1e6),
        'GHz': ('frequency', 1e9), 'deg': ('angle', 1)}
    def quantity(value):
        match = re.match(r'^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)([A-Za-z]*)$', value.strip())
        if not match or match.group(2) not in units:
            raise ValueError('Cannot verify applied variable value')
        category, factor = units[match.group(2)]
        number = float(match.group(1)) * factor
        if math.isnan(number) or math.isinf(number):
            raise ValueError('Applied variable value is not finite')
        return category, number
    a, x = quantity(requested)
    b, y = quantity(actual)
    return a == b and abs(x - y) <= 1e-12 + 1e-9 * max(abs(x), abs(y))


def export_variation(nominal, available, overrides):
    # 有些设计会在标称值中列出不参与求解的变量。只接受唯一且逐项相符的子集。
    if nominal in available or len(available) != 1:
        return nominal
    def parse(text):
        pattern = r"([A-Za-z_$][A-Za-z0-9_]*)='([^']*)'"
        items = re.findall(pattern, text)
        if not items or re.sub(pattern, '', text).strip() or len(items) != len(dict(items)):
            return {}
        return dict(items)
    expected = parse(nominal)
    actual = parse(available[0])
    if (actual and all(expected.get(k) == v for k, v in actual.items())
            and all(k in actual for k in overrides)):
        return available[0]
    return nominal


timings = _TimingRecorder()
try:
    with timings.stage('initialize'):
        ScriptEnv.Initialize('Ansoft.ElectronicsDesktop')
        with open(os.path.join(folder, 'request.json')) as stream:
            request = json.load(stream)
        result['temp_directory'] = oDesktop.GetTempDirectory()
        result['version'] = oDesktop.GetVersion()
    with timings.stage('open_project'):
        project = oDesktop.OpenProject(os.path.join(folder, 'input.aedt'))
    with timings.stage('validate_design'):
        design = project.SetActiveDesign(request['design'])
        if design.GetDesignType() != 'HFSS':
            raise ValueError('Selected design is not HFSS')
        variables = request.get('variables') or {}
        if variables:
            available = list(design.GetVariables())
            if any(name not in available for name in variables):
                raise ValueError('Only existing design local variables can be changed')
            changed = ['NAME:ChangedProps']
            for name, value in sorted(variables.items()):
                changed.append(['NAME:' + name, 'Value:=', value])
            design.ChangeProperty(['NAME:AllTabs', ['NAME:LocalVariableTab',
                ['NAME:PropServers', 'LocalVariables'], changed]])
            result['applied_variables'] = {name: design.GetVariableValue(name) for name in variables}
            if any(not same_quantity(variables[name], result['applied_variables'][name]) for name in variables):
                raise ValueError('HFSS variable readback differs from requested values')
        analysis = design.GetModule('AnalysisSetup')
        if request['setup'] not in list(analysis.GetSetups()):
            raise ValueError('Unknown solution setup')
        sweeps = list(analysis.GetSweeps(request['setup']))
        sweep = request.get('sweep') or (sweeps[0] if sweeps else 'LastAdaptive')
        if sweep != 'LastAdaptive' and sweep not in sweeps:
            raise ValueError('Unknown frequency sweep')
        excitation = list(design.GetModule('BoundarySetup').GetExcitations())
        ports = len(excitation) // 2
        if ports not in (1, 2):
            raise ValueError('First adapter supports only one or two excitations')
        if design.ValidateDesign(os.path.join(folder, 'validation.log')) != 1:
            raise ValueError('HFSS design validation failed; inspect validation.log')
        result['exports'].append('validation.log')
    # 副本未携带原工程缓存，清理其中的旧求解索引后完整重算。
    with timings.stage('clear_solutions'):
        design.DeleteFullVariation(['All'], False)
    with timings.stage('analyze'):
        if not request.get('cores'):
            design.Analyze(request['setup'], True)
        else:
            # 单独的本机批处理任务继承服务的 Job Object，外层超时覆盖全部阶段。
            from System.Diagnostics import Process, ProcessStartInfo
            from subprocess import list2cmdline
            cores = int(request['cores'])
            if not 1 <= cores <= 32 or any(':' in request[k] for k in ('design', 'setup')):
                raise ValueError('Invalid batch solve parameters')
            project.Save()
            oDesktop.CloseProject(project.GetName())
            project = None
            path = os.path.join(folder, 'input.aedt')
            args = ['-ng', '-Distributed', '-Auto', '-MachineList', 'list=localhost:-1:%d:90%%' % cores,
                    '-Batchoptions', "'TempDirectory'='%s'" % os.path.join(folder, '_aedt_temp').replace('\\', '/'),
                    '-LogFile', os.path.join(folder, 'batch.log'), '-BatchSolve',
                    request['design'] + ':Nominal:' + request['setup'], path]
            info = ProcessStartInfo(Process.GetCurrentProcess().MainModule.FileName, list2cmdline(args))
            info.UseShellExecute = False
            info.CreateNoWindow = True
            info.WorkingDirectory = folder
            child = Process.Start(info)
            child.WaitForExit()
            if child.ExitCode != 0:
                raise RuntimeError('BatchSolve failed: %s' % child.ExitCode)
            project = oDesktop.OpenProject(path)
            design = project.SetActiveDesign(request['design'])
            if any(not same_quantity(variables[name], design.GetVariableValue(name)) for name in variables):
                raise ValueError('BatchSolve variable mismatch')
    with timings.stage('export_results'):
        variation = ''
        if variables or (request.get('cores') and design.GetVariables()):
            # BatchSolve 也会为未覆盖参数的参数化工程生成标称变体，空键可能无法导出。
            nominal = design.GetNominalVariation()
            result['available_variations'] = list(design.GetModule('Solutions').GetAvailableVariations(request['setup'] + ':' + sweep))
            variation = export_variation(nominal, result['available_variations'], variables)
            result['variation'] = variation
        if 'touchstone' in request['outputs']:
            name = 'network.s%dp' % ports
            design.GetModule('Solutions').ExportNetworkData(variation, [request['setup'] + ':' + sweep], 3,
                os.path.join(folder, name), ['all'], True, 50, 'S', -1, 0, 15, True, True, False)
            result['exports'].append(name)
        if 'convergence' in request['outputs']:
            design.ExportConvergence(request['setup'], variation, os.path.join(folder, 'convergence.conv'), True)
            result['exports'].append('convergence.conv')
        messages = list(oDesktop.GetMessages(project.GetName(), request['design'], 0))
        with open(os.path.join(folder, 'solver.log'), 'w') as stream:
            stream.write(u'\n'.join(unicode(message) for message in messages).encode('utf-8'))
        result['exports'].append('solver.log')
    try:
        with timings.stage('save_project'):
            before = fingerprint(design)
            project.Save()
        with timings.stage('reopen_verify'):
            oDesktop.CloseProject(project.GetName())
            project = None
            project = oDesktop.OpenProject(os.path.join(folder, 'input.aedt'))
            design = project.SetActiveDesign(request['design'])
            after = fingerprint(design)
            result['save_verification'] = dict(before=before, after=after)
            if before != after or design.ValidateDesign(os.path.join(folder, 'saved-validation.log')) != 1:
                raise ValueError('Saved project changed geometry, ports or setup, or failed design validation')
            # 已保存的工程须能再次读取已求解的数据，避免只有空壳工程通过校验。
            verified_solution = False
            if 'touchstone' in request['outputs']:
                design.GetModule('Solutions').ExportNetworkData(variation, [request['setup'] + ':' + sweep], 3,
                    os.path.join(folder, 'saved-network.s%dp' % ports), ['all'], True, 50, 'S', -1, 0, 15, True, True, False)
                verified_solution = True
            if 'convergence' in request['outputs']:
                design.ExportConvergence(request['setup'], variation, os.path.join(folder, 'saved-convergence.conv'), True)
                verified_solution = True
            result['project_saved'] = True
            result['project_verified'] = verified_solution
            if not verified_solution:
                result['warnings'].append('Saved project reopened, but no solved data output was requested for reopen verification.')
    except:
        result['project_saved'] = False
        result['project_save_error'] = traceback.format_exc()
        result['project_verified'] = False
        result['warnings'].append('Project save or reopen verification failed; exported results are retained. See result.json and run.log.')
    result['success'] = True
    result['solution'] = request['setup'] + ':' + sweep
except:
    result['error'] = traceback.format_exc()
finally:
    if project is not None:
        try:
            with timings.stage('close_project'):
                oDesktop.CloseProject(project.GetName())
        except:
            result['warnings'].append('Project close failed')
    result['timings'] = timings.finish()
    with open(os.path.join(folder, 'result.json'), 'w') as stream:
        json.dump(result, stream)

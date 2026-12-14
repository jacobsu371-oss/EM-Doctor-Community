import importlib.util
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from backend.engines import optimization as opt
from backend.engines.base import SolverResult, SolverExecutionError
from backend.engines.trial_cache import TrialCache


class BandSearch(unittest.TestCase):
    def setUp(self):
        self.params = dict(base_params=dict(project='input.aedt', design='D', setup='S'),
            search_space=[dict(name='angle', low=45, high=55, unit='deg')],
            objective='worst_s11_db', band_ghz=[1, 3])

    def test_linear_power_and_edges(self):
        points = [dict(f=i, s11=v) for i, v in enumerate([0, -10, -20, -30, 0])]
        result = opt.band_metrics(points, 1, 3)
        self.assertEqual(result['worst_s11_db'], -10)
        self.assertAlmostEqual(result['mean_reflected_power_db'], 10 * math.log10(.111 / 3))
        for bounds in [(1, 2), (0, 5), (2, 1)]:
            with self.assertRaises(ValueError):
                opt.band_metrics(points, *bounds)

    def test_reject_ambiguous_requests(self):
        for change in [dict(band_ghz=None), dict(band_ghz=[2, 1]), dict(startup_trials=4),
                       dict(objective='min_s11_db'), dict(s11_limit_db=float('nan'))]:
            with self.assertRaises(ValueError):
                opt.OptimizationParams.model_validate(self.params | change)

    @unittest.skipUnless(importlib.util.find_spec('optuna'), '需要 Optuna')
    def test_search_cache_and_constraints(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        project = root / 'input.aedt'
        project.write_bytes(b'input')
        resource = root / 'restored_files' / 'a'
        resource.parent.mkdir()
        resource.write_bytes(b'a')
        self.params['base_params']['project'] = str(project)
        calls = []

        def simulate(inputs):
            folder = root / str(uuid4())
            folder.mkdir()
            calls.append(folder)
            for name in ['saved-project.zip', 'convergence.conv', 'result.json']:
                (folder / name).write_bytes(b'test')
            level = -float(inputs['variables']['angle'].removesuffix('deg'))
            (folder / 'network.s1p').write_text(f'# GHz S DB R 50\n1 -80 0\n2 {level} 0\n3 -60 0\n')
            return SolverResult('completed', summary=dict(run_id=folder.name, project_verified=True,
                project_saved=True, validation_status='passed_basic_checks', convergence_status='converged',
                network=dict(filename='network.s1p')), artifacts=opt.collect_artifacts(folder))

        engine = opt.OptimizationEngine()
        with patch.object(opt, 'ARTIFACT_DIR', root), patch.object(opt, 'cache', TrialCache()), \
             patch('backend.engines.trial_cache.find_hfss', return_value=project), patch.object(opt, 'get_engine') as get:
            get.return_value.run.side_effect = simulate
            params = self.params | dict(reuse_verified=True)
            first = engine.run(params).summary
            self.assertEqual(first['best']['score'], min(t['score'] for t in first['trials']))
            self.assertEqual(first['startup_trials'], 2)
            self.assertEqual(engine.run(params).summary['cache_hits'], 3)
            self.assertEqual(len(calls), 3)
            with self.assertRaises(SolverExecutionError):
                engine.run(params | dict(s11_limit_db=-70))
            (calls[0] / 'network.s1p').write_bytes(b'changed')
            self.assertEqual(engine.run(params).summary['cache_hits'], 2)
            resource.write_bytes(b'b')
            self.assertEqual(engine.run(params).summary['cache_hits'], 0)
            self.assertEqual(engine.run(self.params).summary['cache_hits'], 0)

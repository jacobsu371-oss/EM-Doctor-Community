"""智能规划只提方案，执行幂等，项目记忆和可选依赖不会破坏原有工作台。"""
import importlib.util
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from backend import agent, agent_store
from backend.engines.base import SolverExecutionError, SolverResult, registry
from backend.engines.adapters import HFSSParams
from backend.engines.optimization import OptimizationEngine, OptimizationParams
from uuid import uuid4
from backend.jobs import JobManager
from backend.main import app


class AgentStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for target, value in [('backend.agent_store.STATE_PATH', self.root / 'agent.db'),
                              ('backend.engines.hfss_native.ARTIFACT_DIR', self.root / 'artifacts')]:
            p = patch(target, value)
            p.start()
            self.addCleanup(p.stop)
        self.manager = JobManager(self.root / 'jobs.db')
        self.addCleanup(self.manager.close)
        p = patch('backend.agent.manager', self.manager)
        p.start()
        self.addCleanup(p.stop)

    def plan(self, project='A'):
        draft = agent.PlanDraft(solver='fdtd-1d', params={'nx': 100, 'steps': 40}, explanation='短窗口稳定性演示')
        request = agent.PlanRequest(prompt='运行一维 FDTD', project_id=project)
        return agent_store.save_plan(project, request.prompt, agent.compile_draft(draft, request))

    def completed(self, plan):
        job = agent.execute(plan['id'])
        until = time.monotonic() + 3
        while self.manager.get(job['id'])['status'] in ('queued', 'running') and time.monotonic() < until:
            time.sleep(.01)
        return job

    def test_repeated_execution_is_one_persistent_job(self):
        plan = self.plan()
        first = self.completed(plan)
        second = agent.execute(plan['id'])
        self.assertEqual(first['id'], second['id'])
        with self.manager.connection() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)
        self.manager.close()
        other = JobManager(self.manager.path)
        try:
            with patch('backend.agent.manager', other):
                self.assertEqual(agent.execute(plan['id'])['id'], first['id'])
        finally:
            other.close()

    def test_local_job_does_not_create_automatic_hfss_memory(self):
        job = dict(id='local', project_id='A', status='completed', solver='fdtd-1d')
        with patch.object(agent_store, 'remember_job') as remember:
            self.manager._remember_hfss_run(job)
            remember.assert_not_called()

    def test_memory_failure_does_not_change_job(self):
        job = dict(id='test', project_id='A', status='completed', solver='hfss')
        with patch.object(agent_store, 'remember_job', side_effect=OSError), self.assertLogs(level='ERROR'):
            self.manager._remember_hfss_run(job)
        self.assertEqual(job['status'], 'completed')

    def test_failed_link_then_retry_does_not_resubmit(self):
        plan = self.plan()
        with patch('backend.agent_store.link_job', side_effect=OSError('disk error')):
            with self.assertRaises(OSError):
                agent.execute(plan['id'])
        agent.execute(plan['id'])
        with self.manager.connection() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)

    def test_real_job_report_is_scoped_compact_and_not_accuracy_claim(self):
        plan = self.plan()
        self.completed(plan)
        result = agent.report(plan['id'])
        self.assertEqual(result['job']['status'], 'completed')
        self.assertTrue(result['memory_saved'])
        self.assertFalse(result['accuracy_verified'])
        stored = agent_store.memories('A')
        self.assertEqual(len(stored), 1)
        self.assertNotIn('snapshots', stored[0]['summary'])
        self.assertEqual(agent_store.memories('B'), [])
        agent.report(plan['id'])
        self.assertEqual(len(agent_store.memories('A')), 1)

    def test_missing_information_cannot_execute(self):
        draft = agent.PlanDraft(solver='clarify', questions=['工程路径？'], explanation='缺工程信息')
        proposal = agent.compile_draft(draft, agent.PlanRequest(prompt='跑 HFSS'))
        plan = agent_store.save_plan('A', '跑 HFSS', proposal)
        with self.assertRaises(ValueError):
            agent.execute(plan['id'])
        self.assertEqual(self.manager.state, 'new')

    def test_restart_keeps_completed_optimization_trials_without_resubmitting(self):
        job_id = str(uuid4())
        folder = self.root / 'artifacts' / str(uuid4())
        folder.mkdir(parents=True)
        (folder / 'trials.json').write_text(json.dumps(dict(job_id=job_id, trials=[dict(number=0, valid=False)])))
        self.manager.start()
        self.manager._save(dict(id=job_id, solver='hfss-optimize', params={}, status='running'))
        self.manager.close()
        resumed = JobManager(self.manager.path)
        try:
            resumed.start()
            job = resumed.get(job_id)
            self.assertEqual(job['status'], 'interrupted')
            self.assertEqual(len(job['result']['summary']['trials']), 1)
            self.assertTrue(any(a['name'] == 'trials.json' for a in job['result']['artifacts']))
            self.assertFalse(resumed.futures)
        finally:
            resumed.close()

    def test_invented_design_and_out_of_range_params_rejected(self):
        source = self.root / 'test.aedt'
        source.write_text('test')
        request = agent.PlanRequest(prompt='运行这个工程', context=dict(project=str(source), design='Actual', setup='Setup1'))
        draft = agent.PlanDraft(solver='hfss', params=dict(project=str(source), design='Invented', setup='Setup1'), explanation='run')
        with self.assertRaisesRegex(ValueError, 'design'):
            agent.compile_draft(draft, request)
        for params in ({'nx': 900}, {'cfl': float('nan')}, {'script': 'bad'}):
            with self.assertRaises(ValueError):
                agent.compile_draft(agent.PlanDraft(solver='fdtd-1d', params=params, explanation='bad'), request)

    def test_variables_are_numbers_not_scripts_and_ranges_are_bounded(self):
        HFSSParams(project='x.aedt', design='D', setup='S', variables={'length': '12.5mm'})
        for values in ({'$global': '1'}, {'length': '1;exec(bad)'}, {'length': 'nan'}, {'length': '1e999'}):
            with self.assertRaises(ValueError):
                HFSSParams(project='x.aedt', design='D', setup='S', variables=values)
        with self.assertRaises(ValueError):
            OptimizationParams(base_params=dict(project='x.aedt', design='D', setup='S'),
                search_space=[dict(name='L', low=2, high=1)], n_trials=99)


@unittest.skipUnless(importlib.util.find_spec('pydantic_ai'), '可选 Pydantic AI 未安装')
class PlannerTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_compatible_wire_protocol_without_external_requests(self):
        from pydantic_ai.models.openai import OpenAIChatModel
        from pydantic_ai.providers import openai as provider
        sent = []
        def respond(request):
            body = json.loads(request.content)
            sent.append(body)
            name = body['tools'][0]['function']['name']
            content = dict(solver='fdtd-1d', params={'steps': 40}, questions=[], explanation='协议验收')
            return provider.httpx.Response(200, json=dict(id='local-test', object='chat.completion',
                created=1, model='test-model', choices=[dict(index=0, finish_reason='tool_calls',
                message=dict(role='assistant', content=None, tool_calls=[dict(id='call1', type='function',
                function=dict(name=name, arguments=json.dumps(content)))]))]))
        async with provider.httpx.AsyncClient(transport=provider.httpx.MockTransport(respond)) as client:
            model = OpenAIChatModel('test-model', provider=provider.OpenAIProvider(
                base_url='https://local.invalid/v1', api_key='fake', http_client=client))
            with tempfile.TemporaryDirectory() as root, patch('backend.agent_store.STATE_PATH', Path(root) / 'agent.db'):
                result = await agent.propose(agent.PlanRequest(prompt='运行40步一维FDTD'), model_override=model)
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['params']['steps'], 40)
        self.assertEqual(len(sent), 1)

    async def test_framework_structured_output_and_retry_without_external_model(self):
        from pydantic_ai.models.function import FunctionModel
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        with tempfile.TemporaryDirectory() as root, patch('backend.agent_store.STATE_PATH', Path(root) / 'agent.db'):
            count = []
            def model(messages, info):
                count.append(1)
                params = {'nx': 900} if len(count) == 1 else {'nx': 100, 'steps': 40}
                return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name,
                    dict(solver='fdtd-1d', params=params, questions=[], explanation='稳定性演示'))])
            result = await agent.propose(agent.PlanRequest(prompt='运行短窗口 FDTD'), model_override=FunctionModel(model))
            self.assertEqual(result['status'], 'ready')
            self.assertEqual(result['params']['nx'], 100)
            self.assertEqual(len(count), 2)
            self.assertIsNone(result['job_id'])
            self.assertNotIn('api_key', json.dumps(result))


@unittest.skipUnless(importlib.util.find_spec('pydantic_ai') and importlib.util.find_spec('skrf'), '集成依赖未安装')
class AgentHTTPTests(unittest.TestCase):
    def test_plan_execute_report_memory_and_rf_http_roundtrip(self):
        from fastapi.testclient import TestClient
        from pydantic_ai.models.function import FunctionModel
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            manager = JobManager(root / 'jobs.db')
            def model(messages, info):
                return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, dict(solver='fdtd-1d',
                    params={'nx': 100, 'steps': 40}, questions=[], explanation='运行短窗口 FDTD'))])
            with patch('backend.db.DB_PATH', root / 'main.db'), patch('backend.agent_store.STATE_PATH', root / 'agent.db'), \
                 patch('backend.engines.hfss_native.ARTIFACT_DIR', root / 'artifacts'), \
                 patch('backend.routers.jobs.manager', manager), patch('backend.agent.manager', manager), \
                 patch('backend.agent.configured_model', return_value=FunctionModel(model)), TestClient(app) as client:
                response = client.post('/api/agent/plans', json=dict(prompt='运行短窗口FDTD', project_id='A', api_key='test-secret'))
                self.assertEqual(response.status_code, 200, response.text)
                plan = response.json()
                self.assertEqual(plan['status'], 'ready')
                self.assertEqual(manager.futures, {})
                first = client.post('/api/agent/plans/' + plan['id'] + '/execute')
                second = client.post('/api/agent/plans/' + plan['id'] + '/execute')
                self.assertEqual(first.status_code, 202, first.text)
                self.assertEqual(first.json()['id'], second.json()['id'])
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    result = client.get('/api/agent/plans/' + plan['id'] + '/report').json()
                    if result['job']['status'] == 'completed':
                        break
                    time.sleep(.01)
                self.assertTrue(result['memory_saved'])
                self.assertFalse(result['accuracy_verified'])
                self.assertEqual(len(client.get('/api/agent/memory', params={'project_id': 'A'}).json()['items']), 1)
                self.assertEqual(client.get('/api/agent/memory', params={'project_id': 'B'}).json()['items'], [])
                text = '# GHz S MA R 50\n1 .1 0\n2 .2 0\n3 .1 0\n'
                network = client.post('/api/solvers/rf-analysis', json=dict(filename='sample.s1p', text=text))
                self.assertEqual(network.status_code, 200, network.text)
                self.assertEqual(network.json()['engine'], 'scikit-rf')
                self.assertNotIn(b'test-secret', (root / 'agent.db').read_bytes())

    def test_missing_optional_planner_returns_explicit_error(self):
        from fastapi.testclient import TestClient
        # 此路由故障测试无需 lifespan，避免初始化真实数据库。
        client = TestClient(app)
        try:
            with patch('backend.agent.propose', side_effect=RuntimeError('智能规划需要安装 requirements-integrations.txt')):
                response = client.post('/api/agent/plans', json={'prompt': 'run fdtd'})
                self.assertEqual(response.status_code, 503)
                self.assertIn('requirements-integrations.txt', response.json()['detail'])
        finally:
            client.close()


@unittest.skipUnless(importlib.util.find_spec('skrf'), '可选 scikit-rf 未安装')
class RFTests(unittest.TestCase):
    def test_passive_reciprocal_and_active_network_are_distinguished(self):
        from backend.solvers.rf_analysis import analyze_rf
        text = '# GHz S RI R 50\n' + ''.join('%s .1 0 .8 0 .8 0 .1 0\n' % f for f in (1, 2, 3))
        result = analyze_rf(text, 'network.s2p')
        self.assertTrue(result['passivity_within_tolerance'])
        self.assertEqual(result['reciprocity_max_abs_error'], 0)
        self.assertFalse(result['accuracy_verified'])
        self.assertFalse(analyze_rf(text.replace('.8', '1.8'), 'network.s2p')['passivity_within_tolerance'])
        for bad in (text.replace('.8', 'nan'), text + '4 0', text.replace('2 .1', '1 .1')):
            with self.assertRaises(ValueError):
                analyze_rf(bad, 'network.s2p')

    def test_three_ports_without_loosening_original_parser(self):
        from backend.solvers.rf_analysis import analyze_rf
        from backend.solvers.touchstone import parse_touchstone
        row = ' '.join('.1 0' if i == j else '0 0' for i in range(3) for j in range(3))
        text = '# GHz S RI R 50\n' + ''.join('%s %s\n' % (f, row) for f in (1, 2, 3))
        self.assertEqual(analyze_rf(text, 'network.s3p')['n_ports'], 3)
        with self.assertRaises(ValueError):
            parse_touchstone(text, 'network.s3p')
        with self.assertRaises(ValueError):
            analyze_rf(text + '4 .1', 'network.s3p')


@unittest.skipUnless(importlib.util.find_spec('optuna'), '可选 Optuna 未安装')
class OptimizationTests(unittest.TestCase):
    def test_real_optimizer_calls_solver_with_bounded_values_and_keeps_best(self):
        with tempfile.TemporaryDirectory() as root:
            inputs = []
            class FakeHFSS:
                def validate_params(self, params):
                    return HFSSParams.model_validate(params).model_dump()
                def run(self, params):
                    inputs.append(params)
                    value = float(params['variables']['length'].removesuffix('mm'))
                    return SolverResult('completed', summary=dict(convergence_status='converged',
                        project_verified=True, project_saved=True, validation_status='passed_basic_checks',
                        network=dict(min_s11_db=-value, bw10_ghz=value)))
            with patch.dict(registry._items, hfss=FakeHFSS()), patch('backend.engines.optimization.ARTIFACT_DIR', Path(root)):
                params = dict(base_params=dict(project='x.aedt', design='D', setup='S'),
                    search_space=[dict(name='length', low=1, high=2, unit='mm')], n_trials=3)
                engine = OptimizationEngine()
                result = engine.run(engine.validate_params(params))
                self.assertEqual(len(inputs), 3)
                self.assertTrue(all(1 <= float(item['variables']['length'][:-2]) <= 2 for item in inputs))
                self.assertEqual(result.summary['best']['score'], min(item['score'] for item in result.summary['trials']))
                self.assertNotIn('variables', params['base_params'])
                self.assertFalse(result.summary['accuracy_verified'])
                self.assertTrue(any(a['name'] == 'trials.json' for a in result.artifacts))

    def test_unconverged_trials_cannot_be_winners(self):
        from backend.engines.base import SolverExecutionError
        with tempfile.TemporaryDirectory() as root, patch('backend.engines.optimization.ARTIFACT_DIR', Path(root)):
            fake = unittest.mock.Mock()
            fake.run.return_value = SolverResult('completed', summary=dict(convergence_status='not_converged',
                project_verified=True, network=dict(min_s11_db=-100)))
            with patch.dict(registry._items, hfss=fake):
                with self.assertRaises(SolverExecutionError) as exc:
                    OptimizationEngine().run(dict(base_params=dict(project='x.aedt', design='D', setup='S'),
                        search_space=[dict(name='L', low=1, high=2)], n_trials=2))
                self.assertEqual(exc.exception.result['summary']['valid_trials'], 0)


if __name__ == '__main__':
    unittest.main()

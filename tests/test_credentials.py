"""只使用临时配置和模拟上游，检查凭据保存、地址绑定及错误脱敏。"""
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from pydantic import SecretStr

from backend import agent, config, credentials, db, llm
from backend.main import app


BASE = 'https://model.invalid/v1'
KEY = 'fake-only-for-local-tests'


class CredentialsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(db, 'DB_PATH', self.root / 'test.db'))
        self.enterContext(patch.object(config, 'DEFAULT_LLM_BASE_URL', BASE))
        self.enterContext(patch.object(config, 'DEFAULT_LLM_API_KEY', KEY))
        db.init_db()
        self.client = TestClient(app)
        self.chat = dict(messages=[dict(role='user', content='test')], use_rag=False, stream=False)

    def test_url_binding(self):
        for url in (BASE+'/', BASE+'/chat/completions', 'https://MODEL.invalid:443/v1'):
            self.assertEqual(credentials.resolve(url, None, 'm'), (BASE, KEY, 'm'))
        for url in ('https://other.invalid/v1', BASE+'other', BASE+'/child', 'https://model.invalid:444/v1',
                    'https://model.invalid/V1', 'http://127.0.0.1:8080/v1'):
            with self.assertRaises(credentials.CredentialError):
                credentials.resolve(url, None, 'm')
            self.assertEqual(credentials.resolve(url, SecretStr('explicit'), 'm')[1], 'explicit')
        for url in ('http://model.invalid', 'file:///tmp', 'https://a@b', BASE+'?k=fake', BASE+'#f',
                    BASE+'/../other', BASE+'/%2e', 'https://a\\b', 'http://localhost.bad/v1',
                    'https://host:70000', 'https://host:0', 'https://host:', BASE+'/chat/completions/chat/completions'):
            with self.assertRaises(credentials.CredentialError, msg=url):
                credentials.resolve(url, SecretStr('explicit'), 'm')

    def test_chat_and_plan_cannot_inherit_wrong_key(self):
        with patch('backend.routers.chat.call_llm_once') as upstream:
            r = self.client.post('/api/chat', json=dict(self.chat, base_url=BASE+'/other'))
            self.assertEqual(r.status_code, 400)
            upstream.assert_not_called()
        with self.assertRaises(credentials.CredentialError):
            credentials.resolve('https://api.deepseek.com/v1', None, None)
        if agent.capabilities()['planner']:
            with self.assertRaises(credentials.CredentialError):
                agent.configured_model(agent.PlanRequest(prompt='test', base_url=BASE+'/other'))

    @unittest.skipUnless(os.name == 'nt', 'Windows 用户密钥保护')
    def test_encrypted_profile_bound_to_address(self):
        body = dict(name='private', base_url='https://private.invalid/v1', api_key=KEY, model='m', is_active=True)
        r = self.client.post('/api/profiles', json=body)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn(KEY.encode(), db.DB_PATH.read_bytes())
        with db.get_conn() as c:
            value = c.execute("SELECT api_key FROM profiles WHERE name='private'").fetchone()[0]
        self.assertTrue(value.startswith(credentials.PREFIX))
        profiles = self.client.get('/api/profiles').text
        self.assertNotIn(KEY, profiles)
        self.assertNotIn(value, profiles)
        self.assertEqual(credentials.resolve(None, None, None), (body['base_url'], KEY, 'm'))
        with db.get_conn() as c:
            c.execute("UPDATE profiles SET base_url='https://changed.invalid' WHERE name='private'")
        with self.assertRaises(credentials.CredentialError):
            credentials.resolve(None, None, None)
        self.assertEqual(self.client.post('/api/profiles', json=dict(body, api_key='')).status_code, 200)
        with self.assertRaises(credentials.CredentialError):
            credentials.resolve(None, None, None)

    @unittest.skipUnless(os.name == 'nt', 'Windows 用户密钥保护')
    def test_idempotent_legacy_migration(self):
        with db.get_conn() as c:
            c.execute('UPDATE profiles SET api_key=? WHERE is_active=1', (KEY,))
        db.init_db()
        db.init_db()
        self.assertNotIn(KEY.encode(), db.DB_PATH.read_bytes())
        self.assertEqual(credentials.resolve(None, None, None)[1], KEY)

    def test_no_cleartext_fallback(self):
        with patch.object(credentials, '_dpapi', side_effect=credentials.CredentialError('unavailable')):
            r = self.client.post('/api/profiles', json=dict(name='x', base_url=BASE, api_key=KEY, model='m'))
            self.assertEqual(r.status_code, 400)
            self.assertNotIn(KEY.encode(), db.DB_PATH.read_bytes())

    def test_errors_and_redirects(self):
        requests = []
        def handler(req):
            requests.append(req)
            return httpx.Response(307, headers={'location': BASE+'/unexpected'}, text=KEY)
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        with patch.object(llm, '_client', client):
            for stream in (False, True):
                r = self.client.post('/api/chat', json=dict(self.chat, base_url=BASE, stream=stream))
                self.assertNotIn(KEY, r.text)
                self.assertIn('error' if stream else 'detail', r.text)
        self.assertEqual([str(r.url) for r in requests], [BASE+'/chat/completions']*2)
        for path in ('/api/chat', '/api/agent/plans', '/api/profiles'):
            r = self.client.post(path, json=dict(api_key=KEY))
            self.assertEqual(r.status_code, 422)
            self.assertNotIn(KEY, r.text)
        with patch('backend.agent.propose', side_effect=RuntimeError(KEY)):
            r = self.client.post('/api/agent/plans', json=dict(prompt='test', api_key=KEY))
            self.assertNotIn(KEY, r.text)

    def test_lite_proxy(self):
        proxy = runpy.run_path(str(Path(__file__).resolve().parents[1]/'lite-standalone/proxy.py'))
        self.assertIsNone(proxy['NoRedirect']().redirect_request(None))
        self.assertEqual(proxy['validate_upstream'](BASE), BASE)
        for url in ('http://remote.invalid', 'https://user@remote.invalid', BASE+'?key=x'):
            with self.assertRaises(ValueError):
                proxy['validate_upstream'](url)

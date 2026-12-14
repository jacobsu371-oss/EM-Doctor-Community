"""模型服务地址和凭据统一解析。Windows 使用当前用户的 DPAPI，禁止明文回退。"""
import base64
import ctypes
import logging
import os
import re
from urllib.parse import urlsplit

import httpx

from . import config

PREFIX = 'dpapi:v1:'


class CredentialError(ValueError):
    """只包含可展示的固定信息。"""


def service_base(value):
    """保留路径大小写，按协议、主机、端口和完整 API 前缀绑定。"""
    text = value.strip()
    try:
        if re.search(r'[\s\x00-\x1f\x7f\\?#@%]', text):
            raise ValueError
        parsed = urlsplit(text)
        if (not parsed.hostname or parsed.port == 0 or parsed.netloc.endswith(':')
                or any(p in ('.', '..') for p in parsed.path.split('/'))):
            raise ValueError
        url = httpx.URL(text)
        if url.host != parsed.hostname or url.scheme not in ('https', 'http'):
            raise ValueError
        if url.scheme == 'http' and url.host not in ('localhost', '127.0.0.1', '::1'):
            raise ValueError
        base = str(url).rstrip('/').removesuffix('/chat/completions').rstrip('/')
        if base.lower().endswith('/chat/completions'):
            raise ValueError
        return base
    except (ValueError, httpx.InvalidURL, UnicodeError):
        raise CredentialError('模型地址须为 HTTPS 或本机环回 HTTP，不能含凭据、查询参数或片段') from None


class _Blob(ctypes.Structure):
    _fields_ = [('size', ctypes.c_uint32), ('data', ctypes.c_void_p)]


def _dpapi(data, base, decrypt=False):
    if os.name != 'nt':
        raise CredentialError('此系统不支持 Windows 密钥保存，请使用环境变量或本次请求密钥')
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    func = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    ptr = ctypes.POINTER(_Blob)
    func.argtypes = [ptr, ctypes.c_void_p, ptr, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ptr]
    free = ctypes.WinDLL('kernel32').LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    entropy = ('EM-Doctor/profile/v1/' + base).encode()
    source = _Blob(len(data), ctypes.cast(ctypes.c_char_p(data), ctypes.c_void_p))
    binding = _Blob(len(entropy), ctypes.cast(ctypes.c_char_p(entropy), ctypes.c_void_p))
    output = _Blob()
    # 只禁用交互提示，不启用整机共享。
    if not func(source, None, binding, None, None, 1, output):
        raise CredentialError('当前系统用户无法处理此模型密钥，请重新配置')
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        ctypes.memset(output.data, 0, output.size)
        free(output.data)


def protect(key, base):
    if not key:
        return ''
    return PREFIX + base64.b64encode(_dpapi(key.encode(), base)).decode('ascii')


def _open(value, base):
    if not value.startswith(PREFIX):
        raise CredentialError('旧模型密钥未加密，已禁止使用，请重新配置')
    try:
        raw = base64.b64decode(value[len(PREFIX):], validate=True)
        return _dpapi(raw, base, decrypt=True).decode()
    except ValueError:
        raise CredentialError('无法读取此地址的模型密钥，请重新配置') from None


def migrate_profiles(conn):
    """在原事务中更新旧配置，失败时不破坏原数据，也不使用明文。"""
    for row in conn.execute("SELECT id, base_url, api_key FROM profiles WHERE api_key != ''").fetchall():
        key = row['api_key']
        if key.startswith(PREFIX):
            continue
        try:
            base = service_base(row['base_url'])
            if key == 'ollama' and base == 'http://127.0.0.1:11434/v1':
                key = ''
            encrypted = protect(key, base)
        except CredentialError:
            logging.warning('模型配置 %s 未能迁移，原记录可能含明文，请重设或删除', row['id'])
            continue
        conn.execute('UPDATE profiles SET api_key=? WHERE id=?', (encrypted, row['id']))


def resolve(base_url, supplied, model):
    from .db import get_conn
    with get_conn() as conn:
        row = conn.execute('SELECT * FROM profiles ORDER BY is_active DESC, id LIMIT 1').fetchone()
    profile = dict(row) if row else {}
    base = service_base(base_url or profile.get('base_url') or config.DEFAULT_LLM_BASE_URL)

    def matches(address):
        try:
            return bool(address) and service_base(address) == base
        except CredentialError:
            return False

    same_profile = matches(profile.get('base_url'))
    key = supplied.get_secret_value().strip() if supplied else ''
    if not key and same_profile and profile.get('api_key'):
        key = _open(profile['api_key'], base)
    if not key and matches(config.DEFAULT_LLM_BASE_URL):
        key = config.DEFAULT_LLM_API_KEY.strip()
    if not key and base == 'http://127.0.0.1:11434/v1':
        key = 'ollama'
    if not key or not re.fullmatch(r'[!-~]+', key):
        raise CredentialError('此模型地址没有可用的 API Key，请核对地址并重新配置')
    return base, key, model or (profile.get('model') if same_profile else None) or config.DEFAULT_LLM_MODEL

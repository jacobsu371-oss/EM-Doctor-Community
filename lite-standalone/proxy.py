# -*- coding: utf-8 -*-
"""
EM-Doctor 本地代理（仅在浏览器直连模型接口被 CORS 拦截时使用）

用法：
    1. 把下面的 UPSTREAM 改成厂商真实的接口地址（不带 /chat/completions）
       例：https://api.deepseek.com/v1
    2. 运行： python proxy.py
    3. 回到 EM-Doctor「模型设置」页，把 Base URL 改成 http://127.0.0.1:8787/v1
    4. 点「测试连通性」

说明：
    - 只做请求转发，不记录、不落盘你的 API Key。
    - 端口 8787 若被占用，改脚本顶部的 PORT。
    - 本脚本只监听 127.0.0.1，局域网内其他机器访问不到。
"""

import argparse
import json
import os
import re
from urllib.parse import urlsplit
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ============ 默认配置（也可通过命令行 --upstream / --port 覆盖） ============
UPSTREAM = os.environ.get("EM_UPSTREAM", "https://api.deepseek.com/v1")
PORT = int(os.environ.get("EM_PORT", "8787"))
# =========================================================================


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def validate_upstream(value):
    if re.search(r'[\s\x00-\x1f\x7f\\?#@%]', value):
        raise ValueError('代理地址含不允许的字符')
    url = urlsplit(value)
    if (not url.hostname or url.port == 0 or url.scheme not in ('http', 'https')
            or (url.scheme == 'http' and url.hostname not in ('127.0.0.1', 'localhost', '::1'))
            or any(p in ('.', '..') for p in url.path.split('/'))):
        raise ValueError('代理仅支持 HTTPS 和本机环回 HTTP')
    return value.rstrip('/')


opener = urllib.request.build_opener(NoRedirect())


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        # 简单的健康检查
        body = json.dumps({"ok": True, "upstream": UPSTREAM}).encode("utf-8")
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path not in ('/v1/chat/completions', '/chat/completions'):
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)

        path = self.path
        if path == "/v1" or path.startswith("/v1/"):
            path = path[3:]
        target = UPSTREAM.rstrip("/") + path

        headers = {
            "Content-Type": "application/json",
            "User-Agent": "EM-Doctor-Proxy/1.0",
        }
        auth = self.headers.get("Authorization")
        if auth:
            headers["Authorization"] = auth

        req = urllib.request.Request(target, data=raw, headers=headers, method="POST")
        is_stream = False
        try:
            payload = json.loads(raw.decode("utf-8"))
            is_stream = bool(payload.get("stream"))
        except Exception:
            pass

        if is_stream:
            try:
                with opener.open(req, timeout=180) as resp:
                    self.send_response(resp.status)
                    self._cors()
                    ct = resp.headers.get("Content-Type") or "text/event-stream; charset=utf-8"
                    self.send_header("Content-Type", ct)
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    while True:
                        chunk = resp.read(1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    self.close_connection = True
                    return
            except Exception:
                data = b'{"error":{"message":"upstream unavailable"}}'
                code = 502
                content_type = "application/json; charset=utf-8"
        else:
            content_type = "application/json; charset=utf-8"
            try:
                with opener.open(req, timeout=180) as resp:
                    data = resp.read()
                    code = resp.status
                    content_type = resp.headers.get("Content-Type") or content_type
            except Exception:
                data = b'{"error":{"message":"upstream unavailable"}}'
                code = 502

        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        print("[proxy] " + (fmt % args))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="EM-Doctor 本地跨域代理（支持普通与 SSE 流式转发）")
    parser.add_argument("--upstream", default=UPSTREAM, help="上游 OpenAI 兼容接口地址（不带 /chat/completions）")
    parser.add_argument("--port", type=int, default=PORT, help="本地监听端口（默认 8787）")
    args = parser.parse_args()
    UPSTREAM = validate_upstream(args.upstream)
    PORT = args.port

    print("EM-Doctor 代理已启动： http://127.0.0.1:%d/v1" % PORT)
    print("上游地址： %s" % UPSTREAM)
    print("提示：也可用 python proxy.py --upstream https://... --port 8787 指定参数")
    print("按 Ctrl+C 停止。")
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[proxy] 已停止。")
        server.server_close()

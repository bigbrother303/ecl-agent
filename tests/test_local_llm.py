"""内置 llama.cpp 本地模型管理测试：模型列表/导入安全、启动/停止与配置切换、API 入口。"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from conftest import http_json, http_request

from core import local_llm as ll


FAKE_SERVER = r'''#!/usr/bin/env python3
import json, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
port = 8082
for i, a in enumerate(sys.argv):
    if a == '--port' and i + 1 < len(sys.argv):
        port = int(sys.argv[i + 1])
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_GET(self):
        body = json.dumps({'status': 'ok', 'data': [{'id': 'fake'}]}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
HTTPServer(('127.0.0.1', port), H).serve_forever()
'''


def _fake_bin(tmp_path, monkeypatch):
    p = tmp_path / 'fake_llama_server.py'
    p.write_text(FAKE_SERVER, encoding='utf-8')
    p.chmod(0o755)
    monkeypatch.setenv('ECL_LLAMA_SERVER', str(p))
    return p


def test_model_import_target_and_list(tmp_path, monkeypatch):
    monkeypatch.delenv('ECL_LLAMA_SERVER', raising=False)
    wd = tmp_path / 'work'
    res = tmp_path / 'res'
    target = ll.model_import_target(wd, 'qwen.gguf')
    assert target.parent == (wd / 'models').resolve()
    # 路径分隔符被剥离为文件名，只能落在 models/ 内
    t2 = ll.model_import_target(wd, '../../evil.gguf')
    assert t2.parent == (wd / 'models').resolve() and t2.name == 'evil.gguf'
    with pytest.raises(ValueError):
        ll.model_import_target(wd, 'x.bin')
    with pytest.raises(ValueError):
        ll.model_import_target(wd, 'a:b.gguf')
    (wd / 'models').mkdir(parents=True, exist_ok=True)
    (wd / 'models' / 'a.gguf').write_bytes(b'x')
    models = ll.list_models(wd)
    assert [m['name'] for m in models] == ['a.gguf']
    st = ll.status(wd, res)
    assert st['available'] is False and st['models'][0]['name'] == 'a.gguf'
    assert ll.available(res)['available'] is False


@pytest.mark.skipif(os.name == 'nt', reason='假 llama-server 以 POSIX 可执行脚本测试')
def test_fake_llama_start_status_stop_restores_settings(tmp_path, monkeypatch):
    ll.reset_state()
    _fake_bin(tmp_path, monkeypatch)
    wd = tmp_path / 'work'
    res = tmp_path / 'res'
    (wd / 'models').mkdir(parents=True, exist_ok=True)
    (wd / 'models' / 'tiny.gguf').write_bytes(b'GGUF fake')
    settings = {'ai_base_url': 'https://api.deepseek.com/v1', 'ai_api_key': 'real-key', 'ai_model': 'deepseek-chat'}

    def loader():
        return dict(settings)

    def saver(s):
        settings.clear()
        settings.update(s)

    try:
        st = ll.start_model(wd, res, 'tiny.gguf', settings_loader=loader, settings_saver=saver, ctx_size=1024)
        assert st['starting'] or st['running']
        deadline = time.time() + 8
        while time.time() < deadline:
            st = ll.status(wd, res)
            if st['running']:
                break
            time.sleep(0.2)
        assert st['running'] is True, st
        assert st['model'] == 'tiny.gguf'
        assert st['base_url'].startswith('http://127.0.0.1:')
        assert settings['ai_base_url'] == st['base_url']
        assert settings['ai_model'] == 'tiny'
        assert settings['ai_api_key'] == 'real-key'
        meta = (wd / 'models' / 'local_llm.json').read_text(encoding='utf-8')
        assert 'real-key' not in meta
        if os.name == 'posix':
            assert (wd / 'models' / 'local_llm.json').stat().st_mode & 0o777 == 0o600
        # 重复启动应被拒绝
        with pytest.raises(ValueError):
            ll.start_model(wd, res, 'tiny.gguf', settings_loader=loader, settings_saver=saver)
        st2 = ll.stop_model(wd, res, settings_loader=loader, settings_saver=saver)
        assert st2['running'] is False
        assert settings['ai_base_url'] == 'https://api.deepseek.com/v1'
        assert settings['ai_api_key'] == 'real-key'
        assert settings['ai_model'] == 'deepseek-chat'
        assert not (wd / 'models' / 'local_llm.json').exists()
    finally:
        ll.reset_state()


def test_local_llm_api_import_list_and_start_error(api_server, tmp_path, monkeypatch):
    base = api_server['base']
    monkeypatch.setenv('ECL_LLAMA_SERVER', str(tmp_path / 'no_such_llama.exe'))
    code, st = http_json(base + '/api/local-llm')
    assert st['ok'] is True and st['models'] == [] and st['available'] is False
    # 导入 GGUF（raw body）
    code, body, _ = http_request(base + '/api/models/import', data=b'GGUF-demo-bytes',
                                 headers={'Content-Type': 'application/octet-stream',
                                          'X-Filename': 'demo.gguf'}, method='POST')
    j = json.loads(body.decode('utf-8'))
    assert j['ok'] is True and j['model'] == 'demo.gguf'
    saved = api_server['work'] / 'models' / 'demo.gguf'
    assert saved.is_file() and saved.read_bytes() == b'GGUF-demo-bytes'
    code, st2 = http_json(base + '/api/local-llm')
    assert any(m['name'] == 'demo.gguf' for m in st2['models'])
    # 非 GGUF 拒绝
    code, body, _ = http_request(base + '/api/models/import', data=b'abc',
                                 headers={'Content-Type': 'application/octet-stream', 'X-Filename': 'x.bin'}, method='POST')
    assert json.loads(body.decode())['ok'] is False
    # 无内置引擎时启动返回可读错误
    code, bad = http_json(base + '/api/local-llm/start', {'model': 'demo.gguf'})
    assert bad['ok'] is False and ('llama.cpp' in bad['error'] or '引擎' in bad['error'])
    # 伪造文件名的路径穿越被限制在 models 目录
    code, body, _ = http_request(base + '/api/models/import', data=b'GGUF',
                                 headers={'Content-Type': 'application/octet-stream',
                                          'X-Filename': '..%2F..%2Fevil.gguf'}, method='POST')
    j = json.loads(body.decode())
    assert j['ok'] is True and j['model'] == 'evil.gguf'
    assert (api_server['work'] / 'models' / 'evil.gguf').is_file()
    assert not (api_server['work'].parent / 'evil.gguf').exists()


def test_recover_stale_settings_restores_after_crash(tmp_path, monkeypatch):
    """模拟异常退出：遗留 local_llm.json 且配置仍指向本地地址时，recover_stale 恢复原配置。"""
    wd = tmp_path / 'work'
    res = tmp_path / 'res'
    (wd / 'models').mkdir(parents=True, exist_ok=True)
    meta = {
        'prev_settings': {'ai_base_url': 'https://api.deepseek.com/v1', 'ai_model': 'deepseek-chat', 'had_key': True},
        'port': 8082, 'model': 'tiny.gguf', 'base_url': 'http://127.0.0.1:8082/v1',
    }
    (wd / 'models' / 'local_llm.json').write_text(json.dumps(meta), encoding='utf-8')
    settings = {'ai_base_url': 'http://127.0.0.1:8082/v1', 'ai_model': 'tiny', 'ai_api_key': 'real-key'}
    ll.recover_stale(wd, settings_loader=lambda: dict(settings), settings_saver=lambda s: settings.update(s))
    assert settings['ai_base_url'] == 'https://api.deepseek.com/v1'
    assert settings['ai_model'] == 'deepseek-chat'
    assert settings['ai_api_key'] == 'real-key'
    assert not (wd / 'models' / 'local_llm.json').exists()


SLOW_SERVER = r'''#!/usr/bin/env python3
import time
time.sleep(60)
'''


@pytest.mark.skipif(os.name == 'nt', reason='假 llama-server 以 POSIX 可执行脚本测试')
def test_start_timeout_kills_process_and_restores_settings(tmp_path, monkeypatch):
    ll.reset_state()
    slow = tmp_path / 'slow_llama_server.py'
    slow.write_text(SLOW_SERVER, encoding='utf-8')
    slow.chmod(0o755)
    monkeypatch.setenv('ECL_LLAMA_SERVER', str(slow))
    monkeypatch.setattr(ll, 'START_TIMEOUT_SEC', 0.6)
    wd = tmp_path / 'work'
    res = tmp_path / 'res'
    (wd / 'models').mkdir(parents=True, exist_ok=True)
    (wd / 'models' / 'tiny.gguf').write_bytes(b'GGUF fake')
    settings = {'ai_base_url': 'https://api.deepseek.com/v1', 'ai_api_key': 'real-key', 'ai_model': 'deepseek-chat'}

    def loader():
        return dict(settings)

    def saver(s):
        settings.clear()
        settings.update(s)

    try:
        st = ll.start_model(wd, res, 'tiny.gguf', settings_loader=loader, settings_saver=saver, ctx_size=512)
        pid = st['pid']
        assert pid
        deadline = time.time() + 8
        while time.time() < deadline:
            st = ll.status(wd, res)
            if not st['starting']:
                break
            time.sleep(0.15)
        assert st['starting'] is False and st['running'] is False
        assert '超时' in (st['error'] or '') and '已终止' in (st['error'] or '')
        # 进程确实被终止，不是只改状态
        for _ in range(30):
            if not ll._pid_alive(pid):
                break
            time.sleep(0.1)
        assert ll._pid_alive(pid) is False
        assert settings['ai_base_url'] == 'https://api.deepseek.com/v1'
        assert settings['ai_model'] == 'deepseek-chat'
        assert not (wd / 'models' / 'local_llm.json').exists()
    finally:
        ll.reset_state()


@pytest.mark.skipif(os.name == 'nt', reason='假 llama-server 以 POSIX 可执行脚本测试')
def test_recover_stale_kills_orphan_process(tmp_path, monkeypatch):
    import subprocess, sys
    ll.reset_state()
    fake = _fake_bin(tmp_path, monkeypatch)
    wd = tmp_path / 'work'
    res = tmp_path / 'res'
    (wd / 'models').mkdir(parents=True, exist_ok=True)
    model = wd / 'models' / 'tiny.gguf'
    model.write_bytes(b'GGUF fake')
    port = ll._pick_port()
    proc = subprocess.Popen([sys.executable, str(fake), '--port', str(port), '-m', str(model), '--alias', 'tiny'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        deadline = time.time() + 8
        while time.time() < deadline and not ll._health_ok(port):
            time.sleep(0.1)
        assert ll._health_ok(port)
        meta = {
            'prev_settings': {'ai_base_url': 'https://api.deepseek.com/v1', 'ai_model': 'deepseek-chat', 'had_key': True},
            'port': port, 'model': 'tiny.gguf', 'base_url': f'http://127.0.0.1:{port}/v1',
            'pid': proc.pid, 'binary': str(fake),
        }
        (wd / 'models' / 'local_llm.json').write_text(json.dumps(meta), encoding='utf-8')
        settings = {'ai_base_url': f'http://127.0.0.1:{port}/v1', 'ai_model': 'tiny', 'ai_api_key': 'real-key'}
        ll.recover_stale(wd, settings_loader=lambda: dict(settings), settings_saver=lambda s: settings.update(s))
        proc.wait(timeout=6)
        assert proc.poll() is not None
        assert settings['ai_base_url'] == 'https://api.deepseek.com/v1'
        assert settings['ai_model'] == 'deepseek-chat'
        assert settings['ai_api_key'] == 'real-key'
        assert not (wd / 'models' / 'local_llm.json').exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)
        ll.reset_state()

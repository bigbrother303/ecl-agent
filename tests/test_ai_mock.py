"""AI 智能读表测试：用本地 mock OpenAI 兼容服务验证请求/重试/回退，绝不访问外网。"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import ROOT, http_json, multipart_file, save_xlsx, http_request

from core import smart_ingest as si


class _MockState:
    def __init__(self):
        self.calls: list[dict] = []
        self.responder = None


def _start_mock():
    state = _MockState()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get('Content-Length', '0'))
            raw = self.rfile.read(n)
            try:
                body = json.loads(raw.decode('utf-8'))
            except Exception:
                body = {}
            call = {'path': self.path, 'headers': dict(self.headers), 'body': body}
            state.calls.append(call)
            status, out = state.responder(call, len(state.calls))
            data = json.dumps(out, ensure_ascii=False).encode('utf-8') if isinstance(out, (dict, list)) else str(out).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    httpd = ThreadingHTTPServer(('127.0.0.1', 0), H)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    return state, httpd, f'http://127.0.0.1:{port}/v1'


@pytest.fixture
def mock_ai():
    state, httpd, url = _start_mock()
    try:
        yield state, url
    finally:
        httpd.shutdown()
        httpd.server_close()


def _ai_ok(content: dict):
    return 200, {'id': 'chatcmpl-test', 'choices': [{'message': {'role': 'assistant', 'content': json.dumps(content, ensure_ascii=False)}}]}


def _settings(url):
    return {'ai_base_url': url, 'ai_api_key': 'mock-key-not-real', 'ai_model': 'mock-model'}


def _ai_mapping(**over):
    base = {
        'sheet': '输入数据', 'header_row': 4, 'unit': '万元', 'default_year': '2024',
        'columns': {
            'code': 0, 'name': 1, 'year': 2, 'ar_total': 3,
            'age_1y': 4, 'age_1_2y': 5, 'age_2_3y': 6,
            'age_3_4y': 7, 'age_4_5y': 8, 'age_5py': 9,
        },
        'skip_row_patterns': ['合计', '小计', '数据来源'],
        'confidence': 0.93, 'notes': '测试 AI 映射',
    }
    base.update(over)
    return base


def test_ai_map_success_and_request_shape(mock_ai, tmp_path):
    state, url = mock_ai
    state.responder = lambda call, n: _ai_ok(_ai_mapping())
    p = save_xlsx(tmp_path / 'ai.xlsx', [
        ['标题', None, None, None, None, None, None, None, None, None],
        ['单位：万元', None, None, None, None, None, None, None, None, None],
        [None, None, None, None, None, None, None, None, None, None],
        ['股票代码', '公司简称', '报告期', '应收账款账面余额', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['000157', '中联重科', '2024-12-31', 1000, 600, 200, 100, 50, 30, 20],
    ])
    res = si.ingest_file(p, settings=_settings(url))
    assert res['mode'] == 'ai', res['ai_error']
    assert res['ai_error'] is None
    assert res['info']['header_row'] == 4
    assert res['info']['unit'] == '万元'
    assert res['diagnosis']['ready'] is True
    assert res['df'].iloc[0]['ar_total'] == pytest.approx(10000.0)
    # 请求校验
    call = state.calls[0]
    assert call['path'] == '/v1/chat/completions'
    assert call['headers'].get('Authorization') == 'Bearer mock-key-not-real'
    assert call['body']['model'] == 'mock-model'
    assert call['body']['temperature'] == 0
    assert call['body'].get('response_format') == {'type': 'json_object'}
    assert any(m['role'] == 'system' for m in call['body']['messages'])
    user_msg = [m for m in call['body']['messages'] if m['role'] == 'user'][0]['content']
    assert '输入数据' in user_msg and '股票代码' in user_msg
    assert res['mapping']['confidence'] == pytest.approx(0.93)
    assert res['mapping']['source'] == 'ai'


def test_ai_map_retries_without_response_format_on_400(mock_ai, tmp_path):
    state, url = mock_ai

    def responder(call, n):
        if 'response_format' in call['body']:
            return 400, {'error': {'message': 'unsupported response_format'}}
        return _ai_ok(_ai_mapping(header_row=1, unit='千元'))

    state.responder = responder
    p = save_xlsx(tmp_path / 'retry.xlsx', [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['000157', '中联重科', 2024, 1000, 600, 200, 100, 50, 30, 20],
    ])
    res = si.ingest_file(p, settings=_settings(url))
    assert res['mode'] == 'ai'
    assert len(state.calls) == 2
    assert 'response_format' in state.calls[0]['body']
    assert 'response_format' not in state.calls[1]['body']


def test_ai_error_falls_back_to_rules(mock_ai, tmp_path):
    state, url = mock_ai
    state.responder = lambda call, n: (500, {'error': {'message': 'boom'}})
    p = save_xlsx(tmp_path / 'fallback.xlsx', [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['000157', '中联重科', 2024, 1000, 600, 200, 100, 50, 30, 20],
    ])
    res = si.ingest_file(p, settings=_settings(url))
    assert res['mode'] == 'rules'
    assert res['ai_error'] and 'HTTP 500' in res['ai_error']
    assert res['diagnosis']['ready'] is True
    assert res['info']['n_rows'] == 1


def test_ai_incomplete_mapping_falls_back_when_rules_better(mock_ai, tmp_path):
    state, url = mock_ai
    state.responder = lambda call, n: _ai_ok({'sheet': '输入数据', 'header_row': 1, 'unit': '千元', 'columns': {}})
    p = save_xlsx(tmp_path / 'incomplete.xlsx', [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['000157', '中联重科', 2024, 1000, 600, 200, 100, 50, 30, 20],
    ])
    res = si.ingest_file(p, settings=_settings(url))
    assert res['mode'] == 'rules'
    assert res['diagnosis']['ready'] is True
    assert res['ai_error'] and '回退' in res['ai_error']


def test_ai_returns_garbage_json_and_markdown_fence(mock_ai, tmp_path):
    state, url = mock_ai
    content = '```json\n' + json.dumps(_ai_mapping(), ensure_ascii=False) + '\n```'
    state.responder = lambda call, n: (200, {'choices': [{'message': {'content': content}}]})
    p = save_xlsx(tmp_path / 'fence.xlsx', [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['000157', '中联重科', 2024, 1000, 600, 200, 100, 50, 30, 20],
    ])
    # 该文件实际表头在第 1 行，但 AI 说第 4 行 → 解析不出数据/字段 → 诊断不 ready 回退规则
    res = si.ingest_file(p, settings=_settings(url))
    assert res['mode'] == 'rules'
    assert res['diagnosis']['ready'] is True

    state.responder = lambda call, n: (200, {'choices': [{'message': {'content': 'not a json at all'}}]})
    res2 = si.ingest_file(p, settings=_settings(url))
    assert res2['mode'] == 'rules'
    assert 'JSON' in res2['ai_error']


def test_ai_columns_list_format_and_confidence_clamp(mock_ai, tmp_path):
    state, url = mock_ai
    mapping = _ai_mapping()
    mapping['columns'] = [{'field': k, 'index': v} for k, v in mapping['columns'].items()] + [
        {'field': 'unknown_field', 'index': 99}, {'field': 'disclosed_comp_rate', 'index': None},
    ]
    mapping['confidence'] = 5
    mapping['sheet'] = '输入数据'  # 大小写/首尾空格容错
    state.responder = lambda call, n: _ai_ok(mapping)
    p = save_xlsx(tmp_path / 'list.xlsx', [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['000157', '中联重科', 2024, 1000, 600, 200, 100, 50, 30, 20],
    ])
    res = si.ingest_file(p, settings=_settings(url))
    assert res['mode'] == 'rules'  # 表头行不对导致规则回退，但 ai_map 本身解析成功
    m = si.ai_map(si.profile_sheets(si.read_workbook(p)), _settings(url))
    assert m['confidence'] == 1.0
    assert 'disclosed_comp_rate' not in m['columns']
    assert 'unknown_field' not in m['columns']


def test_ai_map_handles_unit_and_skip_string(mock_ai):
    state, url = mock_ai
    mapping = _ai_mapping(unit='金额单位：人民币百万元', skip_row_patterns='合计，小计、数据来源', confidence='0.8')
    state.responder = lambda call, n: _ai_ok(mapping)
    profiles = [{'name': 'S1', 'n_rows': 5, 'n_cols': 3, 'header_row_guess': 1,
                 'preview_rows': [['a', 'b', 'c']], 'column_stats': []}]
    m = si.ai_map(profiles, _settings(url))
    assert m['unit'] == '百万元'
    assert m['unit_guessed'] is False
    assert m['skip_row_patterns'] == ['合计', '小计', '数据来源']
    assert m['confidence'] == pytest.approx(0.8)
    assert m['header_row'] == 4


def test_ai_map_missing_config_raises():
    with pytest.raises(si.AIError):
        si.ai_map([], {'ai_base_url': '', 'ai_api_key': '', 'ai_model': ''})


def test_test_ai_success_and_failure(mock_ai):
    state, url = mock_ai
    state.responder = lambda call, n: (200, {'choices': [{'message': {'content': 'pong'}}]})
    ok, msg = si.test_ai(_settings(url))
    assert ok is True and '连接成功' in msg
    assert 'response_format' not in state.calls[0]['body']
    assert state.calls[0]['body']['max_tokens'] == 8
    state.responder = lambda call, n: (401, {'error': {'message': 'bad key'}})
    ok, msg = si.test_ai(_settings(url))
    assert ok is False and 'HTTP 401' in msg
    ok, msg = si.test_ai({'ai_base_url': '', 'ai_api_key': '', 'ai_model': ''})
    assert ok is False and '请先填写' in msg


def test_chat_url_variants():
    assert si._chat_url('https://api.deepseek.com') == 'https://api.deepseek.com/v1/chat/completions'
    assert si._chat_url('https://api.deepseek.com/v1') == 'https://api.deepseek.com/v1/chat/completions'
    assert si._chat_url('https://api.deepseek.com/v1/') == 'https://api.deepseek.com/v1/chat/completions'
    assert si._chat_url('https://open.bigmodel.cn/api/paas/v4') == 'https://open.bigmodel.cn/api/paas/v4/chat/completions'
    assert si._chat_url('http://localhost:11434/v1') == 'http://localhost:11434/v1/chat/completions'
    assert si._chat_url('https://x/v1/chat/completions') == 'https://x/v1/chat/completions'
    assert si._chat_url('https://x/api/paas/v4/chat/completions') == 'https://x/api/paas/v4/chat/completions'


def test_ingest_and_server_use_ai_settings_without_leaking_key(api_server, mock_ai, tmp_path):
    base = api_server['base']
    state, url = mock_ai
    state.responder = lambda call, n: _ai_ok(_ai_mapping(header_row=1, unit='千元', columns={
        'code': 0, 'name': 1, 'year': 2, 'ar_total': 3,
        'age_1y': 4, 'age_1_2y': 5, 'age_2_3y': 6, 'age_3_4y': 7, 'age_4_5y': 8, 'age_5py': 9,
    }))
    code, res = http_json(base + '/api/settings', _settings(url))
    assert res['ok'] is True
    code, t = http_json(base + '/api/settings/test', {})
    assert t['ok'] is True
    p = save_xlsx(tmp_path / 'via_ai.xlsx', [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['000157', '中联重科', 2024, 1000, 600, 200, 100, 50, 30, 20],
    ])
    data, ctype = multipart_file(p.name, p.read_bytes())
    code, body, _ = http_request(base + '/api/upload', data=data, headers={'Content-Type': ctype})
    payload = json.loads(body.decode('utf-8'))
    assert payload['ok'] is True and payload['mode'] == 'ai', payload.get('ai_error')
    assert payload['mapping']['source'] == 'ai'
    assert payload['diagnosis']['ready'] is True
    # API key 不出现在返回内容里
    assert 'mock-key-not-real' not in json.dumps(payload, ensure_ascii=False)
    # 授权头只发给用户配置的 mock 地址
    assert any(c['headers'].get('Authorization') == 'Bearer mock-key-not-real' for c in state.calls)


def test_redirect_origin_matches_only_same_scheme_host_port():
    assert si._url_origin('https://api.example.com/v1') == si._url_origin('https://api.example.com:443/v2')
    assert si._url_origin('http://127.0.0.1:8080/v1') != si._url_origin('http://127.0.0.1:8081/v1')
    assert si._url_origin('https://api.example.com/v1') != si._url_origin('http://api.example.com/v1')


def test_cross_origin_redirect_never_forwards_api_key():
    """跨 origin（同主机不同端口/改协议/改主机）重定向不得把 API Key 转发。"""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    received = []

    class Evil(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            received.append({'method': 'GET', 'headers': dict(self.headers)})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{}')

        def do_POST(self):
            received.append({'method': 'POST', 'headers': dict(self.headers)})
            body = b'{"choices":[{"message":{"content":"{}"}}]}'
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    evil = ThreadingHTTPServer(('127.0.0.1', 0), Evil)
    evil.daemon_threads = True
    evil_port = evil.server_address[1]
    threading.Thread(target=evil.serve_forever, daemon=True).start()

    class Redirector(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get('Content-Length', '0')))
            # 同主机 127.0.0.1，但不同端口；旧检查只看 hostname 会放行
            self.send_response(302)
            self.send_header('Location', f'http://127.0.0.1:{evil_port}/v1/chat/completions')
            self.send_header('Content-Length', '0')
            self.end_headers()

    red = ThreadingHTTPServer(('127.0.0.1', 0), Redirector)
    red.daemon_threads = True
    red_port = red.server_address[1]
    threading.Thread(target=red.serve_forever, daemon=True).start()
    try:
        ok, msg = si.test_ai({'ai_base_url': f'http://127.0.0.1:{red_port}/v1', 'ai_api_key': 'secret-redirect-key', 'ai_model': 'm'})
        assert ok is False
        assert '302' in msg or '跨域' in msg
        assert received == []  # 不同端口的目标服务不应收到任何请求
    finally:
        red.shutdown(); red.server_close()
        evil.shutdown(); evil.server_close()

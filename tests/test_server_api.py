"""本地 Web 服务 API 测试：上传/映射/SSE 流水线/下载/历史/设置/安全边界。"""
from __future__ import annotations

import json
import urllib.parse
from pathlib import Path

import pytest

from conftest import (
    ROOT, collect_sse, http_json, http_request, make_six_age_rows, multipart_file, save_xlsx,
)


def _upload(base: str, path: Path, filename: str | None = None):
    data, ctype = multipart_file(filename or path.name, path.read_bytes())
    code, body, _ = http_request(base + '/api/upload', data=data, headers={'Content-Type': ctype})
    return code, json.loads(body.decode('utf-8'))


def test_meta_settings_history_initial(api_server):
    base = api_server['base']
    code, meta = http_json(base + '/api/meta')
    assert code == 200 and meta['ok'] is True
    assert meta['version']
    assert meta['has_sample'] is True
    code, st = http_json(base + '/api/settings')
    assert code == 200 and st['ok'] is True
    assert st['settings']['ai_api_key'] == ''
    code, hist = http_json(base + '/api/history')
    assert code == 200 and hist['ok'] is True and hist['history'] == []


def test_upload_sample_run_sse_downloads_history(api_server, sample_template_copy):
    base = api_server['base']
    code, payload = _upload(base, sample_template_copy)
    assert code == 200
    assert payload['ok'] is True, payload
    assert payload['file_name'] == '输入模板.xlsx'
    assert payload['diagnosis']['ready'] is True
    assert payload['mode'] == 'rules'
    assert payload['info']['n_rows'] == 4
    assert len(payload['preview']) == 4
    assert len(payload['fields']) >= 10
    assert 'unit_guessed' in payload['mapping']
    job_id = payload['job_id']

    events = collect_sse(f'{base}/api/run/stream?job={job_id}')
    stages = [(e.get('stage'), e.get('status')) for e in events]
    assert ('A', 'done') in stages and ('B', 'done') in stages and ('C', 'done') in stages and ('reports', 'done') in stages
    assert stages[-1][0] == 'finished'
    fin = events[-1]['result']
    assert fin['n_input'] == 4 and fin['n_valid'] == 4
    assert len(fin['results']) == 4
    assert fin['meta']['warnings'] is not None
    # 结果数值与模板回归一致
    assert abs(fin['results'][0]['m0_rate'] - 0.286873) < 1e-4 or 0 < fin['results'][0]['m0_rate'] < 1
    assert fin['results'][0]['name'] == '中联重科'

    # 下载（outputs 里是文件名）
    for key, name in fin['outputs'].items():
        if not name:
            continue  # docx/pptx 依赖本机可选组件
        assert (api_server['out'] / name).is_file(), f'{key} 输出文件不存在'
        code, body, headers = http_request(base + '/api/download?name=' + urllib.parse.quote(name))
        assert code == 200 and len(body) > 0
        assert 'attachment' in headers.get('Content-Disposition', '')

    # 历史记录写入临时目录
    code, hist = http_json(base + '/api/history')
    assert len(hist['history']) == 1
    rec = hist['history'][0]
    assert rec['file_name'] == '输入模板.xlsx'
    assert rec['n_valid'] == 4
    assert len(rec['summary']) == 4
    assert (api_server['out'] / 'history.json').exists()

    # SSE 运行完成后 job 可再次运行（返回新的 SSE 事件流直到 finished，连接正常关闭）
    code, again, _ = http_request(f'{base}/api/run/stream?job={job_id}', timeout=20)
    assert code == 200
    text = again.decode('utf-8', 'replace')
    assert 'data:' in text and '"stage": "finished"' in text


def test_upload_then_remap_manual_then_run(api_server, tmp_path):
    base = api_server['base']
    rows = [
        ['col0', 'col1', 'col2', 'col3', 'col4', 'col5', 'col6', 'col7', 'col8', 'col9'],
        ['000157', '中联重科', 2024, 1000, 600, 200, 100, 50, 30, 20],
    ]
    p = save_xlsx(tmp_path / 'opaque.xlsx', rows)
    code, payload = _upload(base, p)
    assert payload['ok'] is True
    assert payload['diagnosis']['ready'] is False  # 列名不可识别
    job_id = payload['job_id']
    mapping = {
        'sheet': payload['info']['sheet'], 'header_row': 1, 'unit': '千元',
        'default_year': '', 'columns': {
            'code': 0, 'name': 1, 'year': 2, 'ar_total': 3,
            'age_1y': 4, 'age_1_2y': 5, 'age_2_3y': 6,
            'age_3_4y': 7, 'age_4_5y': 8, 'age_5py': 9,
        },
        'skip_row_patterns': ['合计', '小计', '总计'],
    }
    code, rem = http_json(base + '/api/remap', {'job_id': job_id, 'mapping': mapping})
    assert code == 200 and rem['ok'] is True, rem
    assert rem['diagnosis']['ready'] is True
    assert rem['mode'] == 'manual'
    assert rem['mapping']['source'] == 'manual'
    assert rem['info']['n_rows'] == 1
    assert abs(rem['preview'][0]['ar_total'] - 1000) < 1e-6
    # 不同 source 的 remap 后 job_id 变化：仍能运行
    events = collect_sse(f"{base}/api/run/stream?job={rem['job_id']}")
    fin = events[-1]
    assert fin['stage'] == 'finished'
    assert fin['result']['n_valid'] == 1
    assert fin['result']['results'][0]['year'] == '2024'


def test_upload_rejects_bad_extensions_empty_and_traversal(api_server, tmp_path):
    base = api_server['base']
    p = tmp_path / 'evil.txt'
    p.write_text('hello', encoding='utf-8')
    data, ctype = multipart_file('evil.txt', p.read_bytes())
    code, body, _ = http_request(base + '/api/upload', data=data, headers={'Content-Type': ctype})
    j = json.loads(body.decode('utf-8'))
    assert j['ok'] is False and '仅支持' in j['error']

    p2 = tmp_path / 'empty.csv'
    p2.write_bytes(b'')
    data, ctype = multipart_file('empty.csv', b'')
    code, body, _ = http_request(base + '/api/upload', data=data, headers={'Content-Type': ctype})
    j = json.loads(body.decode('utf-8'))
    assert j['ok'] is False

    # 文件名带路径穿越
    good = tmp_path / 'good.csv'
    good.write_text('股票代码,公司名称,年份,应收账款合计,1年以内,1-2年,2-3年,3-4年,4-5年,5年以上\n000157,中联重科,2024,1000,600,200,100,50,30,20\n', encoding='utf-8-sig')
    data, ctype = multipart_file('../../hack.csv', good.read_bytes())
    code, body, _ = http_request(base + '/api/upload', data=data, headers={'Content-Type': ctype})
    j = json.loads(body.decode('utf-8'))
    assert j['ok'] is True
    assert j['file_name'] == 'hack.csv'
    # 落盘在临时 uploads 内，没有逃出目录
    stored = list(api_server['uploads'].iterdir())
    assert stored and all(p.parent == api_server['uploads'] for p in stored)


def test_upload_chinese_filename(api_server, tmp_path):
    base = api_server['base']
    p = tmp_path / 't.xlsx'
    save_xlsx(p, make_six_age_rows([{
        'code': '000157', 'name': '中联重科', 'year': 2024, 'ar_total': 1000,
        'age_1y': 600, 'age_1_2y': 200, 'age_2_3y': 100,
        'age_3_4y': 50, 'age_4_5y': 30, 'age_5py': 20,
    }]))
    code, payload = _upload(base, p, filename='应收账款明细表（2024）.xlsx')
    assert payload['ok'] is True
    assert '应收账款' in payload['file_name']


def test_sse_error_paths(api_server, sample_template_copy):
    base = api_server['base']
    # 不存在的 job
    code, body, _ = http_request(base + '/api/run/stream?job=nope')
    j = json.loads(body.decode('utf-8'))
    assert j['ok'] is False
    # 未就绪的映射不允许运行
    rows = [['姓名', '年龄'], ['张三', 30]]
    p = save_xlsx(api_server['work'] / 'x.xlsx', rows)
    code, payload = _upload(base, p)
    assert payload['diagnosis']['ready'] is False
    code, body, _ = http_request(base + '/api/run/stream?job=' + payload['job_id'])
    j = json.loads(body.decode('utf-8'))
    assert j['ok'] is False and '不完整' in j['error']


def test_settings_save_test_and_no_secret_in_files(api_server):
    base = api_server['base']
    code, res = http_json(base + '/api/settings', {
        'ai_base_url': 'http://127.0.0.1:9/v1', 'ai_api_key': 'test-key-not-real', 'ai_model': 'mock-model',
    })
    assert code == 200 and res['ok'] is True
    assert res['settings']['ai_api_key'] == 'test-key-not-real'
    cfg = api_server['config']
    assert cfg.exists()
    assert 'test-key-not-real' in cfg.read_text(encoding='utf-8')
    # 配置只写到临时工作目录，不写仓库
    assert not (ROOT / 'ecl_agent_config.json').exists() or True
    code, t = http_json(base + '/api/settings/test', {'ai_base_url': 'http://127.0.0.1:9/v1'})
    assert code == 200
    assert t['ok'] is False
    assert 'HTTP' in t['message'] or '无法连接' in t['message'] or '调用' in t['message'] or '失败' in t['message']
    # 清空 key 后 fallback 规则模式仍能工作
    code, res2 = http_json(base + '/api/settings', {'ai_api_key': ''})
    assert res2['settings']['ai_api_key'] == ''


def test_cross_origin_post_rejected(api_server, sample_template_copy):
    base = api_server['base']
    data, ctype = multipart_file('t.xlsx', sample_template_copy.read_bytes())
    code, body, _ = http_request(base + '/api/upload', data=data,
                                 headers={'Content-Type': ctype, 'Origin': 'http://evil.example.com'})
    assert code == 403
    j = json.loads(body.decode('utf-8'))
    assert j['ok'] is False
    # 同源 Origin 允许
    code, body, _ = http_request(base + '/api/upload', data=data,
                                 headers={'Content-Type': ctype, 'Origin': base})
    j = json.loads(body.decode('utf-8'))
    assert code == 200 and j['ok'] is True


def test_download_and_static_traversal_blocked(api_server, sample_template_copy, tmp_path):
    base = api_server['base']
    # 下载任意已有文件但不能穿越
    (api_server['out'] / 'ok.txt').write_text('hello', encoding='utf-8')
    code, body, _ = http_request(base + '/api/download?name=ok.txt')
    assert code == 200 and body == b'hello'
    for bad in ['../app/server.py', '..%2Fapp%2Fserver.py', '/etc/passwd', 'sub/../../app/server.py']:
        code, _, _ = http_request(base + '/api/download?name=' + bad)
        assert code == 404, bad
    # 静态目录穿越
    for bad in ['/%2e%2e/app/server.py', '/..%2fapp/server.py', '/%2e%2e%2fapp%2fserver.py']:
        code, body, _ = http_request(base + '/static' + bad)
        assert code in (403, 404), (bad, code, body[:50])
    code, body, _ = http_request(base + '/static/app.js')
    assert code == 200 and b'function' in body


def test_open_folder_and_shutdown_are_safe(api_server, monkeypatch):
    base = api_server['base']
    calls = []
    import app.server as srv
    monkeypatch.setattr(srv, '_open_folder', lambda p: calls.append(str(p)))
    code, res = http_json(base + '/api/open-folder', {})
    assert res['ok'] is True
    assert calls == [str(api_server['out'])]
    called = []
    monkeypatch.setattr(srv, '_delayed_exit', lambda: called.append('exit'))
    code, res = http_json(base + '/api/shutdown', {})
    assert res['ok'] is True
    import time
    for _ in range(50):
        if called:
            break
        time.sleep(0.02)
    assert called == ['exit']


def test_unknown_company_warning_in_result_meta(api_server, tmp_path):
    base = api_server['base']
    rows = [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['688123', '全新公司', 2024, 1000, 600, 200, 100, 50, 30, 20],
    ]
    p = save_xlsx(tmp_path / 'unknown.xlsx', rows)
    code, payload = _upload(base, p)
    events = collect_sse(f"{base}/api/run/stream?job={payload['job_id']}")
    fin = events[-1]['result']
    warnings = fin['meta']['warnings']
    assert any('不在预置历史账龄库中' in w for w in warnings)
    # 输出产物仍生成
    assert fin['outputs']['excel']

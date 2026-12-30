"""独立审计发现问题的回归测试。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd
import pytest

from conftest import ROOT, http_json, save_xlsx

from core import advice, backtest, local_llm as ll, pipeline, workspace as ws

TINY_PNG = __import__('base64').b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9Z1x8AAAAASUVORK5CYII=')


def _row(**kw):
    base = {
        'code': '300103', 'name': '测试公司', 'year': '2024', 'ar_total': 272180.2308,
        'age_1y': 91195.67329, 'age_1_2y': 47694.39962, 'age_2_3y': 75944.8347,
        'age_3_4y': 22938.36397, 'age_4_5y': 21568.91396, 'age_5py': 12838.04526,
        'age_3py_merged': None,
    }
    base.update(kw)
    return base


def test_pipeline_p0_six_buckets_with_consistent_merged_prefers_six():
    df = pipeline._normalize_df(pd.DataFrame([_row(age_3py_merged=57345.32319)]))
    ok, errors = pipeline.agent_a_validate(df)
    assert len(errors) == 0, errors
    assert len(ok) == 1 and pd.isna(ok.iloc[0]['age_3py_merged'])
    b = pipeline.agent_b_compute(ok, pipeline.load_history(ROOT), pipeline.load_labels(ROOT), pipeline.load_macro(ROOT))
    assert b[0]['mode'] == '六档迁徙'


def test_pipeline_conflicts_and_duplicates_are_rejected():
    bad = pipeline._normalize_df(pd.DataFrame([_row(age_3py_merged=12345.0)]))
    ok, errors = pipeline.agent_a_validate(bad)
    assert len(ok) == 0 and any('小计不一致' in e['error'] for e in errors)
    dup = pipeline._normalize_df(pd.DataFrame([_row(), _row()]))
    ok2, errors2 = pipeline.agent_a_validate(dup)
    assert len(ok2) == 1 and any('重复的公司-年份' in e['error'] for e in errors2)


def test_pipeline_excel_date_year_normalized():
    df = pd.DataFrame([_row(year=pd.Timestamp('2024-12-31'))])
    nd = pipeline._normalize_df(df)
    assert nd.iloc[0]['year'] == '2024'


def test_image_ai_record_is_ready_not_false_review(tmp_path, monkeypatch):
    img = tmp_path / '截图.png'
    img.write_bytes(TINY_PNG)
    doc = ws.read_document(img, img.name)
    captured = {}

    def fake_chat(settings, docs_payload, images=None):
        captured['images'] = images
        return {'records': [{
            'code': '688001', 'name': '视觉公司', 'year': '2024', 'unit': '千元',
            'ar_total': 1000, 'age_1y': 600, 'age_1_2y': 200, 'age_2_3y': 100,
            'age_3_4y': 50, 'age_4_5y': 30, 'age_5py': 20,
            'source_file': img.name, 'source_locator': '图片整体',
            'evidence_quote': '视觉公司 2024 应收账款合计 1000', 'confidence': 0.86,
        }], 'unresolved': [], 'summary': 'vision'}

    monkeypatch.setattr(ws, '_chat', fake_chat)
    settings = {'ai_base_url': 'http://mock/v1', 'ai_api_key': 'k', 'ai_model': 'vision'}
    res = ws.extract_workspace([doc], {img.name: img}, settings)
    assert len(res['records']) == 1
    assert res['records'][0]['status'] == 'ready', res['records'][0]['issues']
    assert captured['images']


def test_rule_table_raw_quote_and_pure_year_format(tmp_path, monkeypatch):
    p = tmp_path / 'table.csv'
    p.write_text('单位：千元\n股票代码,公司简称,年份,应收账款合计,1年以内,1-2年,2-3年,3-4年,4-5年,5年以上\n'
                 '300103,达刚控股,2024,1000,600,200,100,50,30,20\n', encoding='utf-8')
    doc = ws.read_document(p, p.name)
    doc.pop('sheets', None)  # 模拟 API 工作区剥离预览
    res = ws.heuristic_extract([doc], {p.name: p})
    assert len(res['records']) == 1
    rec = ws.merge_candidates(res['records'], {p.name}, ws.build_doc_texts([doc], {p.name: p}))[0]
    assert rec['status'] == 'ready', rec['issues']
    assert rec['evidence_quote'].startswith('表格行：') and '300103' in rec['evidence_quote']


def test_ai_non_dict_records_and_units_and_totals(tmp_path, monkeypatch):
    txt = tmp_path / '账龄.txt'
    txt.write_text('达刚控股 300103 2024 单位：元 应收账款合计 1000 元 1年以内 600 元 1-2年 200 元 '
                   '2-3年 100 元 3-4年 50 元 4-5年 30 元 5年以上 20 元', encoding='utf-8')
    doc = ws.read_document(txt, txt.name)

    def fake_chat(settings, docs_payload):
        return {'records': [
            'not-a-dict',
            {'code': '300103', 'name': '达刚控股', 'year': '2024', 'unit': '美元',
             'ar_total': 1000, 'age_1y': 600, 'age_1_2y': 200, 'age_2_3y': 100,
             'age_3_4y': 50, 'age_4_5y': 30, 'age_5py': 20,
             'source_file': txt.name, 'source_locator': '全文',
             'evidence_quote': '达刚控股 300103 2024 单位：元 应收账款合计 1000 元', 'confidence': 0.9},
            {'code': '', 'name': '合计', 'year': '2024', 'unit': '元', 'ar_total': 1000,
             'age_1y': 600, 'age_1_2y': 200, 'age_2_3y': 100, 'age_3_4y': 50,
             'age_4_5y': 30, 'age_5py': 20, 'source_file': txt.name,
             'source_locator': '全文', 'evidence_quote': '合计 1000 元', 'confidence': 0.8},
        ], 'unresolved': [], 'summary': 't'}

    monkeypatch.setattr(ws, '_chat', fake_chat)
    res = ws.extract_workspace([doc], {txt.name: txt}, {'ai_base_url': 'http://x/v1', 'ai_api_key': 'k', 'ai_model': 'm'})
    assert any('非对象记录' in u.get('reason', '') for u in res['unresolved'])
    dollar = [r for r in res['records'] if r['status'] == 'needs_review']
    assert len(res['records']) == 2
    assert any('金额单位' in i for r in dollar for i in r['issues'])
    total = [r for r in res['records'] if r['name'] == '合计'][0]
    assert total['status'] == 'needs_review' and any('合计' in i for i in total['issues'])


def test_rate_out_of_range_is_flagged():
    raw = _row(disclosed_comp_rate='15.12', rate_unit='decimal', unit='千元', source_file='a.txt',
               evidence_quote='x', confidence=0.9)
    rec = ws.normalize_candidate(raw, {'a.txt'}, None)
    assert rec['status'] == 'needs_review' and any('0–100%' in i or '0-100%' in i for i in rec['issues'])


def test_edit_candidate_keeps_quote_validation(tmp_path):
    txt = tmp_path / 'doc.txt'
    txt.write_text('300103 达刚控股 2024 应收账款合计 1000 千元；1年以内 600；1-2年 200；2-3年 100；3-4年 50；4-5年 30；5年以上 20',
                   encoding='utf-8')
    doc = ws.read_document(txt, txt.name)
    doc_texts = {txt.name: doc['text']}
    raw = _row(unit='千元', source_file=txt.name, source_locator='全文',
               evidence_quote='不存在的摘录 99999 千元', confidence=0.8)
    rec = ws.normalize_candidate(raw, {txt.name}, doc_texts)
    assert rec['status'] == 'needs_review'
    # 只改年份/金额也必须保留摘录校验，不能再次编辑后变 ready
    edited = ws.update_candidate(rec, {'year': '2024'}, {txt.name}, doc_texts)
    assert edited['status'] == 'needs_review'
    assert any('证据摘录' in i for i in edited['issues'])


def test_advice_filters_fabricated_evidence_refs():
    result = {
        'errors': [], 'results': [
            {'code': '300103', 'name': '达刚控股', 'year': '2024', 'm0_rate': 0.25, 'm1_rate': 0.25,
             'disclosed_rate': 0.10, 'diff_m0_vs_disclosed_pp': 15.0, 'diff_m1_vs_disclosed_pp': 15.0,
             'forward_significant': False, 'forward_fallback': 'insufficient_years'}],
        'meta': {'evidence': [{'code': '300103', 'name': '达刚控股', 'year': '2024',
                               'sources': [{'file': '真实年报.txt', 'locator': '第3行'}]}]},
    }
    ad = advice.generate_advice(result, {})
    assert ad['mode'] == 'rules'
    # AI 路径：伪造引用被清除，合法引用保留
    def fake_post(url, api_key, payload, timeout=60, with_json_format=False):
        content = json.dumps({
            'summary': 's', 'findings': [{'company': '达刚控股', 'year': '2024', 'severity': 'high',
                                         'title': 't', 'detail': 'd',
                                         'evidence_refs': ['真实年报.txt / 第3行', '伪造文件.txt / 第9行']}],
            'review_questions': [], 'suggested_actions': [], 'limitations': []}, ensure_ascii=False)
        return {'choices': [{'message': {'content': content}}]}
    old = advice.si._post_json
    advice.si._post_json = fake_post
    try:
        ad2 = advice.generate_advice(result, {'ai_base_url': 'http://x/v1', 'ai_api_key': 'k', 'ai_model': 'm'})
    finally:
        advice.si._post_json = old
    assert ad2['mode'] == 'ai'
    assert ad2['findings'][0]['evidence_refs'] == ['真实年报.txt / 第3行']
    assert any('未见于已确认证据' in x for x in ad2['limitations'])


def test_chat_truncation_adds_unresolved(tmp_path, monkeypatch):
    docs, paths = [], {}
    for i in range(5):
        p = tmp_path / f'doc{i}.txt'
        p.write_text('达刚控股 300103 2024 应收账款合计 1000 元 1年以内 600 元 1-2年 200 元 2-3年 100 元 '
                     '3-4年 50 元 4-5年 30 元 5年以上 20 元\n' + ('填充文本' * 3500), encoding='utf-8')
        d = ws.read_document(p, p.name)
        docs.append(d); paths[p.name] = p
    captured = {}

    def fake_post(url, api_key, payload, timeout=60, with_json_format=False):
        captured['payload'] = payload
        return {'choices': [{'message': {'content': json.dumps({'records': [], 'unresolved': [], 'summary': 'ok'})}}]}

    monkeypatch.setattr(ws.si, '_post_json', fake_post)
    res = ws.extract_workspace(docs, paths, {'ai_base_url': 'http://mock/v1', 'ai_api_key': 'k', 'ai_model': 'm'})
    # 5 份文档每份约 12000+ 字符，必然有被总长度 omitted 的
    assert any('总长度超过模型输入上限' in u.get('reason', '') for u in res['unresolved'])


def test_scanned_pdf_over_4_pages_marks_unresolved(tmp_path, monkeypatch):
    pdf = tmp_path / 'scan.pdf'
    pdf.write_bytes(b'%PDF-1.4\n')
    doc = {'display_name': pdf.name, 'kind': 'pdf', 'suffix': '.pdf', 'scanned': True,
           'pages': 7, 'stored': 'scan.pdf', 'size': 10, 'sha256': 'x', 'uploaded_at': 'now'}
    monkeypatch.setattr(ws, '_render_pdf_images', lambda path, max_pages=4: [(i, TINY_PNG) for i in range(1, 5)])
    monkeypatch.setattr(ws, '_chat', lambda settings, docs_payload, images=None: {'records': [], 'unresolved': [], 'summary': 's'})
    res = ws.extract_workspace([doc], {pdf.name: pdf}, {'ai_base_url': 'http://x/v1', 'ai_api_key': 'k', 'ai_model': 'm'})
    assert any('仅前 4 页' in u.get('reason', '') for u in res['unresolved'])


def test_backtest_industry_baseline_metric_is_correct():
    res = backtest.run_backtest(ROOT, 2022, 2025)
    s = res['summary']
    import statistics
    expected = statistics.mean(abs(c['industry_avg_rate'] - c['disclosed_rate']) * 100
                               for c in res['cases'] if c['disclosed_rate'] is not None and c['industry_avg_rate'] is not None)
    assert s['mae_industry_pp'] == pytest.approx(expected, abs=1e-3)
    assert s['mae_hist_pp'] is None
    assert s['mae_improvement_vs_hist_pct'] is None
    assert res['cases'][0]['diff_m0_vs_industry_pp'] is not None


SLOW_EXIT_SERVER = r'''#!/usr/bin/env python3
import time
time.sleep(0.08)
'''


@pytest.mark.skipif(os.name == 'nt', reason='假 llama-server 以 POSIX 可执行脚本测试')
def test_local_llm_status_race_restores_settings(tmp_path, monkeypatch):
    ll.reset_state()
    script = tmp_path / 'fast_exit.py'
    script.write_text(SLOW_EXIT_SERVER, encoding='utf-8')
    script.chmod(0o755)
    monkeypatch.setenv('ECL_LLAMA_SERVER', str(script))
    wd, res_dir = tmp_path / 'work', tmp_path / 'res'
    (wd / 'models').mkdir(parents=True)
    (wd / 'models' / 'tiny.gguf').write_bytes(b'GGUF')
    settings = {'ai_base_url': 'https://api.deepseek.com/v1', 'ai_api_key': 'real-key', 'ai_model': 'deepseek-chat'}

    def loader():
        return dict(settings)

    def saver(s):
        settings.clear(); settings.update(s)

    try:
        ll.start_model(wd, res_dir, 'tiny.gguf', settings_loader=loader, settings_saver=saver, ctx_size=512)
        # 在 monitor 线程运行前主动 status，旧实现会清 _STATE['proc'] 导致配置永不恢复
        time.sleep(0.2)
        ll.status(wd, res_dir)
        deadline = time.time() + 5
        while time.time() < deadline:
            if settings['ai_base_url'] == 'https://api.deepseek.com/v1' and not (wd / 'models' / 'local_llm.json').exists():
                break
            time.sleep(0.1)
        assert settings['ai_base_url'] == 'https://api.deepseek.com/v1'
        assert settings['ai_model'] == 'deepseek-chat'
        assert not (wd / 'models' / 'local_llm.json').exists()
    finally:
        ll.reset_state()


def test_local_health_bypasses_system_proxy(tmp_path, monkeypatch):
    fake = tmp_path / 'fake.py'
    fake.write_text('''import json\nfrom http.server import BaseHTTPRequestHandler, HTTPServer\nimport sys\nport=8082\nfor i,a in enumerate(sys.argv):\n    if a=="--port" and i+1<len(sys.argv): port=int(sys.argv[i+1])\nclass H(BaseHTTPRequestHandler):\n    def log_message(self,*a): pass\n    def do_GET(self):\n        b=json.dumps({"status":"ok"}).encode()\n        self.send_response(200); self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b)\nHTTPServer(("127.0.0.1",port),H).serve_forever()\n''', encoding='utf-8')
    port = ll._pick_port()
    proc = subprocess.Popen([sys.executable, str(fake), '--port', str(port)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        monkeypatch.setenv('HTTP_PROXY', 'http://127.0.0.1:9')
        monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:9')
        monkeypatch.delenv('NO_PROXY', raising=False)
        monkeypatch.delenv('no_proxy', raising=False)
        deadline = time.time() + 5
        while time.time() < deadline:
            if ll._health_ok(port):
                break
            time.sleep(0.1)
        assert ll._health_ok(port) is True
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()


def test_stop_local_llm_on_exit_calls_stop(monkeypatch):
    sys.path.insert(0, str(ROOT / 'app'))
    import server as srv
    called = {}
    monkeypatch.setattr(srv.ecl_local_llm, 'stop_model', lambda *a, **k: called.setdefault('stop', True))
    srv.stop_local_llm_on_exit()
    assert called.get('stop') is True


def test_security_headers_and_download_boundary(api_server):
    from conftest import http_request
    base, out = api_server['base'], api_server['out']
    code, body, headers = http_request(base + '/api/meta')
    assert code == 200
    assert headers.get('X-Content-Type-Options') == 'nosniff'
    assert headers.get('X-Frame-Options') == 'DENY'
    assert "frame-ancestors 'none'" in headers.get('Content-Security-Policy', '')
    assert headers.get('Referrer-Policy') == 'no-referrer'
    # 准备目录/文件：workspace.json、uploads、history、普通交付物
    (out / 'workspace').mkdir(parents=True, exist_ok=True)
    (out / 'workspace' / 'workspace.json').write_text('{}', encoding='utf-8')
    (out / 'uploads').mkdir(parents=True, exist_ok=True)
    (out / 'uploads' / 'secret.txt').write_text('uploaded', encoding='utf-8')
    (out / 'history.json').write_text('[]', encoding='utf-8')
    (out / 'ok.xlsx').write_bytes(b'PK\x03\x04test')
    for bad in ('workspace/workspace.json', 'uploads/secret.txt', 'history.json'):
        code, _, _ = http_request(base + '/api/download?name=' + __import__('urllib.parse').parse.quote(bad))
        assert code == 404, bad
    code, body, _ = http_request(base + '/api/download?name=ok.xlsx')
    assert code == 200 and body == b'PK\x03\x04test'


def test_local_llm_reserved_model_names(tmp_path, monkeypatch):
    monkeypatch.delenv('ECL_LLAMA_SERVER', raising=False)
    wd = tmp_path / 'w'
    for bad in ('CON.gguf', 'nul.gguf', 'COM1.gguf'):
        with pytest.raises(ValueError):
            ll.model_import_target(wd, bad)


@pytest.mark.skipif(os.name == 'nt', reason='假 llama-server 以 POSIX 可执行脚本测试')
def test_local_llm_start_rollback_and_log(tmp_path, monkeypatch):
    # 启动后配置保存异常：进程被杀掉、状态清理、原配置恢复
    monkeypatch.delenv('ECL_LLAMA_SERVER', raising=False)
    wd = tmp_path / 'w'
    ll.reset_state()
    slow = tmp_path / 'slow.py'
    slow.write_text('#!/usr/bin/env python3\nimport time\ntime.sleep(30)\n', encoding='utf-8')
    slow.chmod(0o755)
    monkeypatch.setenv('ECL_LLAMA_SERVER', str(slow))
    (wd / 'models').mkdir(parents=True, exist_ok=True)
    (wd / 'models' / 'tiny.gguf').write_bytes(b'GGUF')
    old_log = tmp_path / 'w' / 'logs' / 'llama-server.log'
    old_log.parent.mkdir(parents=True, exist_ok=True)
    old_log.write_text('old stale error\n', encoding='utf-8')
    settings = {'ai_base_url': 'https://api.deepseek.com/v1', 'ai_api_key': 'secret-key', 'ai_model': 'deepseek-chat'}

    def loader():
        return dict(settings)

    def bad_saver(s):
        raise RuntimeError('disk full')

    try:
        with pytest.raises(ValueError, match='保存 AI 配置失败'):
            ll.start_model(wd, tmp_path / 'res', 'tiny.gguf', settings_loader=loader, settings_saver=bad_saver, ctx_size=512)
        assert ll.status(wd, tmp_path / 'res')['running'] is False
        assert ll._STATE.get('proc') is None
        assert not (wd / 'models' / 'local_llm.json').exists()
        assert not old_log.read_text(encoding='utf-8').startswith('old stale error')
    finally:
        ll.reset_state()


def test_advice_compact_context_is_valid_json():
    result = {'errors': [], 'results': [], 'meta': {'evidence': [
        {'code': f'00000{i}', 'name': '公司' * 50, 'year': '2024',
         'sources': [{'file': '文件' * 200, 'locator': '很长定位' * 100, 'quote': '摘录' * 500}]}
        for i in range(10)
    ]}}
    # 构造超长结果：大量 results_top
    result['results'] = [
        {'code': f'00000{i}', 'name': '公司' * 50, 'year': '2024', 'm0_rate': 0.1, 'disclosed_rate': 0.2,
         'diff_m0_vs_disclosed_pp': -10.0, 'hist_mean_rate': 0.1, 'industry_avg_rate': 0.2,
         'forward_factor': 1.0, 'forward_significant': False, 'forward_fallback': 'insufficient_years'}
        for i in range(60)
    ]
    captured = {}

    def fake_post(url, api_key, payload, timeout=60, with_json_format=False):
        captured['payload'] = payload
        return {'choices': [{'message': {'content': json.dumps({
            'summary': 's', 'findings': [], 'review_questions': [], 'suggested_actions': [], 'limitations': []})}}]}

    old = advice.si._post_json
    advice.si._post_json = fake_post
    try:
        ad = advice.generate_advice(result, {'ai_base_url': 'http://x/v1', 'ai_api_key': 'k', 'ai_model': 'm'})
    finally:
        advice.si._post_json = old
    assert ad['mode'] == 'ai'
    user = captured['payload']['messages'][1]['content']
    raw_json = user.split('如下（JSON）：\n', 1)[1]
    parsed = json.loads(raw_json)
    assert 'stats' in parsed and 'results_top' in parsed and len(raw_json) <= advice.MAX_CONTEXT_CHARS


def test_csv_sniffer_semicolon_with_thousands_commas(tmp_path):
    from core import smart_ingest as si
    p = tmp_path / 'semi.csv'
    p.write_text('股票代码;公司名称;年份;应收账款合计;1年以内;1-2年;2-3年;3-4年;4-5年;5年以上;公司自披露综合计提率\n'
                 '000157;中联重科;2024;28,874,158.02;16,876,251.98;3,786,900.30;1,220,828.09;1,547,338.94;444,755.29;4,998,083.42;15.12%\n'
                 '002685;华东重机;2023;76,696.60;45,950.69;1,370.74;10,327.00;1,356.98;10,752.81;6,938.37;28.694%\n',
                 encoding='utf-8')
    res = si.ingest_file(p)
    df = res['df']
    assert len(df) == 2
    assert abs(float(df.iloc[0]['ar_total']) - 28874158.02) < 0.01
    assert abs(float(df.iloc[1]['ar_total']) - 76696.60) < 0.01


def test_chat_builds_real_multimodal_payload(tmp_path, monkeypatch):
    p = tmp_path / 'a.txt'
    p.write_text('测试公司 300103 2024 应收账款合计 1000 元', encoding='utf-8')
    captured = {}

    def fake_post(url, api_key, payload, timeout=60, with_json_format=False):
        captured['url'] = url
        captured['api_key'] = api_key
        captured['payload'] = payload
        return {'choices': [{'message': {'content': json.dumps({'records': [], 'unresolved': [], 'summary': 'ok'})}}]}

    monkeypatch.setattr(ws.si, '_post_json', fake_post)
    obj = ws._chat({'ai_base_url': 'http://127.0.0.1:8081/v1', 'ai_api_key': 'k', 'ai_model': 'vision-model'},
                   [{'filename': 'a.txt', 'kind': 'text', 'text': '测试'}],
                   images=[{'filename': 'a.png', 'label': 'a.png', 'mime': 'image/png',
                            'b64': __import__('base64').b64encode(TINY_PNG).decode('ascii')}])
    assert '_omitted_files' not in obj
    content = captured['payload']['messages'][1]['content']
    assert isinstance(content, list)
    assert content[0]['type'] == 'text' and 'a.png' in content[0]['text']
    img = content[1]
    assert img['type'] == 'image_url'
    assert img['image_url']['url'].startswith('data:image/png;base64,')
    assert captured['payload']['model'] == 'vision-model'
    assert captured['api_key'] == 'k'


def test_test_ai_non_object_json_returns_readable_error(monkeypatch):
    from core import smart_ingest as si
    monkeypatch.setattr(si, '_post_json', lambda *a, **k: ['not', 'dict'])
    ok, msg = si.test_ai({'ai_base_url': 'http://mock/v1', 'ai_api_key': 'k', 'ai_model': 'm'})
    assert ok is False and 'JSON 对象' in msg


def test_forward_factor_prior_pairs_and_company_alignment():
    macro = pd.DataFrame([
        {'period': str(y), '挖掘机销量同比_pct': (y - 2020) * 2.5, 'pmi_期末月': 49.0 + (y - 2020) * 0.8}
        for y in range(2021, 2026)
    ])
    def make_labels(extra_2024=0.0, extra_2025=0.0, extra_c_2024=0.0):
        rows = []
        for code, ar, base_wo in (('A', 1000.0, 10.0), ('B', 2000.0, 30.0)):
            for y in range(2021, 2026):
                wo = base_wo + (y - 2021) * 0.5 + (extra_2024 if y == 2024 else 0.0) + (extra_2025 if y == 2025 else 0.0)
                rows.append({'code': code, 'year': str(y), 'ar_total': ar, 'actual_writeoff': wo})
        # C 只有 2024 年核销，没有 2023 年应收：必须不能进入 2023->2024 训练对
        rows.append({'code': 'C', 'year': '2024', 'ar_total': 9999.0, 'actual_writeoff': 5000.0 + extra_c_2024})
        return pd.DataFrame(rows)
    r1 = pipeline._forward_factor(make_labels(), macro, 2025)
    r2 = pipeline._forward_factor(make_labels(extra_2024=0.0, extra_2025=12345.0), macro, 2025)
    r3 = pipeline._forward_factor(make_labels(extra_c_2024=7777.0), macro, 2025)
    assert r1['n_years'] == 3
    # 评估年度 2025 的核销标签不得进入训练
    assert (r1.get('beta'), r1.get('t'), r1.get('n_years')) == (r2.get('beta'), r2.get('t'), r2.get('n_years'))
    # 新公司 C 只有 2024 核销、无 2023 应收，不得影响 2023->2024 训练对
    assert r1.get('beta') == r3.get('beta') and r1.get('n_years') == r3.get('n_years')


def test_forward_factor_ybar_uses_strict_prior_years_only():
    # 构造斜率高度显著的 4 对训练样本（T=2026，训练对 s=2021..2024），
    # 验证归一化基准 ybar 不读取评估年度 T 的核销标签。
    macro = pd.DataFrame([
        {'period': str(y), 'pmi_期末月': 50.0 + 10.0 * (y - 2020), '挖掘机销量同比_pct': 0.0}
        for y in range(2021, 2027)
    ])

    def make_labels(extra_2026=0.0):
        rows = []
        for code, ar in (('A', 1000.0), ('B', 2000.0)):
            for y in range(2021, 2027):
                rate = 0.02 + 0.005 * ((y - 1) - 2020)
                if code == 'B':
                    rate += 0.0005
                if y == 2026:
                    rate += extra_2026
                rows.append({'code': code, 'year': str(y), 'ar_total': ar,
                             'actual_writeoff': ar * rate})
        return pd.DataFrame(rows)

    base = pipeline._forward_factor(make_labels(), macro, 2026)
    changed = pipeline._forward_factor(make_labels(extra_2026=0.5), macro, 2026)
    assert base['significant'] is True and base['reg_done'] is True
    assert base['forward_factor'] != 1.0
    # 修改评估年度 2026 的核销标签，不得改变因子（旧实现会把 2026 计入 ybar 导致因子变化）
    assert changed['forward_factor'] == pytest.approx(base['forward_factor'], abs=1e-12)
    assert changed['beta'] == pytest.approx(base['beta'], abs=1e-12)
    # Huber 对照同样遵循严格先验 ybar
    h1 = backtest._huber_forward_factor(make_labels(), macro, 2026)
    h2 = backtest._huber_forward_factor(make_labels(extra_2026=0.5), macro, 2026)
    assert h1['robust_factor'] != 1.0
    assert h2['robust_factor'] == pytest.approx(h1['robust_factor'], abs=1e-12)
    assert h2['robust_beta'] == pytest.approx(h1['robust_beta'], abs=1e-12)


def test_industry_average_leaves_out_own_disclosure():
    answer_key = pd.DataFrame([
        {'code': 'A', 'year': '2024', 'disclosed_comp_rate': 0.10},
        {'code': 'B', 'year': '2024', 'disclosed_comp_rate': 0.20},
        {'code': 'C', 'year': '2024', 'disclosed_comp_rate': 0.30},
        {'code': 'A', 'year': '2025', 'disclosed_comp_rate': 0.40},
    ])
    def _res(code, year, rate):
        return {'code': code, 'year': year, 'm0_rate': rate, 'm1_rate': rate,
                'hist_mean_rate': rate}

    results = [
        _res('A', '2024', 0.1),
        _res('B', '2024', 0.2),
        _res('C', '2024', 0.3),
        _res('D', '2024', 0.1),  # 不在参考库，保留全量同年均值
        _res('A', '2025', 0.4),  # 同年仅剩自身，留一后无基准
    ]
    out = {r['code'] + r['year']: r for r in pipeline.agent_c_judge(results, answer_key)}
    assert out['A2024']['industry_avg_rate'] == pytest.approx(0.25)
    assert out['B2024']['industry_avg_rate'] == pytest.approx(0.20)
    assert out['C2024']['industry_avg_rate'] == pytest.approx(0.15)
    assert out['D2024']['industry_avg_rate'] == pytest.approx(0.20)
    assert out['A2025']['industry_avg_rate'] is None
    # 留一法性质：修改 A 自身披露值不影响 A 的行业均值，但会改变 B 的行业均值
    ak2 = answer_key.copy()
    ak2.loc[(ak2['code'] == 'A') & (ak2['year'] == '2024'), 'disclosed_comp_rate'] = 0.99
    out2 = {r['code'] + r['year']: r for r in pipeline.agent_c_judge(results, ak2)}
    assert out2['A2024']['industry_avg_rate'] == pytest.approx(0.25)
    assert out2['B2024']['industry_avg_rate'] == pytest.approx((0.99 + 0.30) / 2)


def test_source_entity_mismatch_is_flagged(tmp_path):
    a = tmp_path / '甲.txt'
    b = tmp_path / '乙.txt'
    a.write_text('甲公司 000001 2024 应收账款合计 1000 元；1年以内 600；1-2年 200；2-3年 100；3-4年 50；4-5年 30；5年以上 20',
                 encoding='utf-8')
    b.write_text('乙公司 000002 2024 应收账款合计 2000 元；1年以内 1200；1-2年 400；2-3年 200；3-4年 100；4-5年 60；5年以上 40',
                 encoding='utf-8')
    texts = {'甲.txt': a.read_text(encoding='utf-8'), '乙.txt': b.read_text(encoding='utf-8')}
    raw = _row(code='000001', name='甲公司', unit='元', source_file='乙.txt',
               source_locator='全文', evidence_quote='乙公司 000002 2024 应收账款合计 2000 元', confidence=0.9)
    rec = ws.normalize_candidate(raw, {'甲.txt', '乙.txt'}, texts)
    assert rec['status'] == 'needs_review'
    assert any('未出现该公司' in i for i in rec['issues'])
    raw['source_file'] = '甲.txt'
    raw['evidence_quote'] = '甲公司 000001 2024 应收账款合计 1000 元'
    rec2 = ws.normalize_candidate(raw, {'甲.txt', '乙.txt'}, texts)
    assert rec2['status'] == 'ready', rec2['issues']


def test_poppler_fetch_extract_and_tool_lookup(tmp_path, monkeypatch):
    import zipfile
    import importlib.util
    spec = importlib.util.spec_from_file_location('fetch_poppler', ROOT / 'scripts' / 'fetch_poppler.py')
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    z = tmp_path / 'p.zip'
    with zipfile.ZipFile(z, 'w') as zf:
        zf.writestr('poppler-24.08.0/Library/bin/pdftotext.exe', b'bin1')
        zf.writestr('poppler-24.08.0/Library/bin/pdftoppm.exe', b'bin2')
        zf.writestr('poppler-24.08.0/Library/bin/foo.dll', b'dll')
        zf.writestr('poppler-24.08.0/Library/bin/ignore.exe', b'no')
        zf.writestr('poppler-24.08.0/share/poppler/COPYING', b'GPL')
    out = tmp_path / 'poppler'
    meta = mod.extract_poppler(z, out)
    assert meta['tag'] == mod.POPPLER_TAG
    assert (out / 'pdftotext.exe').read_bytes() == b'bin1'
    assert (out / 'pdftoppm.exe').read_bytes() == b'bin2'
    assert (out / 'foo.dll').is_file() and (out / 'COPYING').is_file()
    assert not (out / 'ignore.exe').exists()
    # 运行时优先使用 ECL_POPPLER_DIR（Windows 存在 .exe 时优先返回 .exe）
    for name in ('pdftotext', 'pdftoppm'):
        p = out / name
        p.write_text('#!/bin/sh\n')
        if os.name != 'nt':
            p.chmod(0o755)
    monkeypatch.setenv('ECL_POPPLER_DIR', str(out))
    expected = out / ('pdftotext.exe' if os.name == 'nt' else 'pdftotext')
    assert ws._pdf_tool('pdftotext') == str(expected)


def test_poppler_and_pillow_licenses_present():
    for rel in ('licenses/poppler-COPYING', 'licenses/poppler-COPYING.gpl2', 'licenses/Pillow-LICENSE'):
        p = ROOT / rel
        assert p.is_file() and p.stat().st_size > 100, rel
    notices = (ROOT / 'THIRD_PARTY_NOTICES.md').read_text(encoding='utf-8')
    assert 'Poppler' in notices and 'Pillow' in notices
    assert 'Pillow' in (ROOT / 'THIRD_PARTY_NOTICES.md').read_text(encoding='utf-8')
    wf = (ROOT / '.github' / 'workflows' / 'build.yml').read_text(encoding='utf-8')
    assert 'fetch_poppler.py' in wf and 'pdftotext.exe' in wf

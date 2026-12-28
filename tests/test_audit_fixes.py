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

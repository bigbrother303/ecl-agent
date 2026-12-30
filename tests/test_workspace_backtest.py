"""证据工作区、AI/规则抽取、候选确认与盲算回测实验室测试。"""
from __future__ import annotations

import json
import urllib.parse
from pathlib import Path

import pandas as pd
import pytest

from conftest import (
    ROOT, collect_sse, http_json, http_request, multipart_files, save_xlsx,
)

from core import backtest, pipeline, workspace as ws


def test_read_document_table_and_text_and_no_local_path_in_prompt(tmp_path):
    csv_path = tmp_path / '账龄.csv'
    csv_path.write_text('标题\n股票代码,公司名称,年份,应收账款合计,1年以内,1-2年,2-3年,3-4年,4-5年,5年以上\n'
                        '000157,中联重科,2024,1000,600,200,100,50,30,20\n', encoding='utf-8-sig')
    txt_path = tmp_path / '标注.txt'
    txt_path.write_text('中联重科 2024 年公司自披露综合计提率 15.12%', encoding='utf-8')
    d1 = ws.read_document(csv_path, '账龄.csv')
    d2 = ws.read_document(txt_path, '标注.txt')
    assert d1['kind'] == 'table' and d1['sheets']
    assert d2['kind'] == 'text' and '15.12%' in d2['text']
    payload = ws.doc_for_prompt({'display_name': '账龄.csv', 'kind': 'table', 'sheets': d1['sheets']}, csv_path)
    assert str(tmp_path) not in json.dumps(payload, ensure_ascii=False)


def test_heuristic_extract_and_merge_with_citations(tmp_path):
    sample_dir = ROOT / 'data' / 'workspace_samples'
    docs, paths = [], {}
    for f in sorted(sample_dir.iterdir()):
        if f.is_file():
            docs.append(ws.read_document(f, f.name))
            paths[f.name] = f
    res = ws.extract_workspace(docs, paths, settings={})
    assert res['mode'] == 'rules'
    recs = res['records']
    assert len(recs) == 2
    by_key = {(r['code'], r['year']): r for r in recs}
    r = by_key[('000157', '2024')]
    assert r['name'] == '中联重科'
    assert r['ar_total'] == pytest.approx(28874158.02, rel=1e-6)
    assert r['age_1y'] == pytest.approx(16876251.98, rel=1e-6)
    assert r['disclosed_comp_rate'] == pytest.approx(0.151224, rel=1e-6)
    assert r['actual_writeoff'] == pytest.approx(252288.37, rel=1e-6)
    assert r['status'] == 'ready' and r['confirmed'] is False
    assert r['sources'] and r['sources'][0]['file'] in ('账龄片段_2024.csv', '文字标注_披露与核销.txt')
    assert r['id'] in {x['id'] for x in recs}
    # 确认后转 DataFrame 可直接被 pipeline 接收
    for x in recs:
        x['confirmed'] = True
    df = ws.records_to_df(recs)
    assert len(df) == 2
    ok, errs = pipeline.agent_a_validate(pipeline._normalize_df(df))
    assert len(ok) == 2 and errs == []


def test_ai_extract_validation_rejects_invented_source_and_merges(tmp_path, monkeypatch):
    csv_path = tmp_path / '片段.csv'
    csv_path.write_text('股票代码,公司名称,年份,应收账款合计,1年以内,1-2年,2-3年,3-4年,4-5年,5年以上\n'
                        '688001,测试公司,2024,1000,600,200,100,50,30,20\n', encoding='utf-8-sig')
    docs = [ws.read_document(csv_path, '片段.csv')]
    paths = {'片段.csv': csv_path}
    monkeypatch.setattr(ws, '_chat', lambda settings, payload: {
        'records': [
            {'code': '688001', 'name': '测试公司', 'year': '2024', 'ar_total': '1000万元',
             'age_1y': '600万元', 'age_1_2y': '200万元', 'age_2_3y': '100万元',
             'age_3_4y': '50万元', 'age_4_5y': '30万元', 'age_5py': '20万元', 'unit': '万元',
             'disclosed_comp_rate': '0.85', 'rate_unit': 'percent', 'actual_writeoff': '10万元',
             'source_file': '片段.csv', 'source_locator': '第2行', 'evidence_quote': '688001 …',
             'confidence': 0.9},
            # 另一个来源不存在的记录：必须被标记来源问题，不能静默通过
            {'code': '688002', 'name': '捏造来源公司', 'year': '2024', 'ar_total': 1000,
             'age_1y': 600, 'age_1_2y': 200, 'age_2_3y': 100, 'age_3_4y': 50, 'age_4_5y': 30, 'age_5py': 20,
             'unit': '千元', 'source_file': '/etc/passwd', 'source_locator': 'x', 'evidence_quote': 'x'},
        ],
        'unresolved': [{'source_file': '片段.csv', 'reason': '缺少某年度'}],
        'summary': 'test',
    })
    res = ws.extract_workspace(docs, paths, {'ai_base_url': 'http://x', 'ai_api_key': 'k', 'ai_model': 'm'})
    assert res['mode'] == 'ai'
    by_code = {r['code']: r for r in res['records']}
    r1 = by_code['688001']
    assert r1['ar_total'] == pytest.approx(10000.0)  # 1000 万元 -> 10000 千元
    assert r1['disclosed_comp_rate'] == pytest.approx(0.0085)  # percent 模式 0.85% -> 0.0085
    assert r1['status'] == 'ready'
    r2 = by_code['688002']
    assert '/' not in r2.get('source_file', '') and '..' not in r2.get('source_file', '')
    assert r2['source_file'] == 'passwd' and r2['sources'][0].get('missing') is True
    assert r2['status'] == 'needs_review'
    assert any('来源' in i for i in r2['issues'])
    assert len(res['unresolved']) == 1


def test_backtest_metrics_and_no_lookahead_smoke():
    res = backtest.run_backtest(ROOT, 2022, 2025)
    s = res['summary']
    assert s['n'] == 124 and s['matched'] == 124
    assert s['mae_m0_pp'] == pytest.approx(4.8203, abs=1e-4)
    assert s['mae_m1_pp'] == pytest.approx(4.8203, abs=1e-4)
    assert s['mae_industry_pp'] == pytest.approx(6.5199, abs=1e-3)
    assert s['mae_hist_pp'] is None and s['mae_improvement_vs_hist_pct'] is None
    assert s['corr_m0_disclosed'] == pytest.approx(0.8827, abs=1e-4)
    assert s['mae_m0_shrunk_pp'] == pytest.approx(3.7754, abs=1e-3)
    assert s['mae_robust_m1_pp'] == pytest.approx(4.7684, abs=1e-3)
    assert s['n_significant_years'] == 0 and s['n_fallback_years'] == s['n']
    assert len(res['by_year']) == 4
    assert all(c['year'].isdigit() for c in res['cases'])
    # 每个结果的前瞻因子回退原因有记录
    assert any(c['forward_fallback'] in ('not_significant', 'insufficient_years', 'missing_macro_current') for c in res['cases'])


def test_workspace_api_flow_sample_confirm_run_and_backtest(api_server):
    base = api_server['base']
    # 初始空状态
    code, st = http_json(base + '/api/workspace')
    assert st['ok'] is True and st['docs'] == [] and st['records'] == []
    # 空工作区不能抽取
    code, bad = http_json(base + '/api/workspace/extract', {})
    assert bad['ok'] is False
    # 载入示例工作区
    code, sample = http_json(base + '/api/workspace/sample', {})
    assert code == 200 and sample['ok'] is True and len(sample['docs']) == 2
    # 无 AI 配置时用规则抽取（api_server 临时配置默认无 key）
    code, ext = http_json(base + '/api/workspace/extract', {})
    assert code == 200 and ext['ok'] is True, ext
    assert ext['mode'] == 'rules' and len(ext['records']) == 2
    assert ext['summary_counts']['ready_count'] == 2
    # 未确认不能运行
    code, run_bad = http_json(base + '/api/workspace/run', {})
    assert run_bad['ok'] is False
    # 确认全部
    code, conf = http_json(base + '/api/workspace/confirm', {'all': True})
    assert conf['summary_counts']['confirmed_count'] == 2
    # 启动工作区流水线（reuse SSE）
    code, job = http_json(base + '/api/workspace/run', {})
    assert job['ok'] is True and job['diagnosis']['ready'] is True, job
    evs = collect_sse(f"{base}/api/run/stream?job={job['job_id']}")
    fin = evs[-1]
    assert fin['stage'] == 'finished'
    res = fin['result']
    assert res['n_valid'] == 2 and len(res['results']) == 2
    r = [x for x in res['results'] if x['code'] == '000157' and x['year'] == '2024'][0]
    assert r['disclosed_source'] == 'input'
    assert r['disclosed_rate'] == pytest.approx(0.151224, rel=1e-5)
    assert res['outputs']['excel'] and res['outputs']['docx']
    # 回测 API
    code, bt = http_json(base + '/api/backtest/run', {'start_year': 2022, 'end_year': 2025})
    assert code == 200 and bt['ok'] is True, bt
    assert bt['result']['summary']['matched'] >= 80
    code, latest = http_json(base + '/api/backtest')
    assert latest['ok'] is True and latest['result']['summary']['matched'] == bt['result']['summary']['matched']
    # 清空工作区
    code, cleared = http_json(base + '/api/workspace/clear', {})
    assert cleared['docs'] == [] and cleared['records'] == []


def test_workspace_extract_stream_record_edit_delete_and_evidence_reports(api_server):
    base = api_server['base']
    # 载入示例工作区，用 SSE 流式抽取（临时配置无 AI -> 规则兜底）
    code, sample = http_json(base + '/api/workspace/sample', {})
    assert sample['ok'] is True and len(sample['docs']) == 2
    events = collect_sse(base + '/api/workspace/extract/stream', timeout=30)
    stages = [e.get('stage') for e in events]
    assert 'read_docs' in stages and 'validate' in stages and 'done' in stages and stages[-1] == 'finished'
    payload = events[-1]['payload']
    assert payload['mode'] == 'rules' and len(payload['records']) == 2
    recs = payload['records']
    r0 = [r for r in recs if r['code'] == '000157'][0]
    # 编辑成不合法的应收合计 -> 重新校验标记 needs_review 且未确认
    code, upd = http_json(base + '/api/workspace/record/update', {'id': r0['id'], 'patch': {'ar_total': '100'}})
    assert upd['ok'] is True
    edited = [r for r in upd['records'] if r['id'] == r0['id']][0]
    assert edited['status'] == 'needs_review' and edited['confirmed'] is False
    assert any('六档' in i or '账龄' in i for i in edited['issues'])
    # 改回正确值 -> ready
    code, upd2 = http_json(base + '/api/workspace/record/update', {'id': r0['id'], 'patch': {'ar_total': '28874158.02'}})
    edited2 = [r for r in upd2['records'] if r['id'] == r0['id']][0]
    assert edited2['status'] == 'ready' and edited2['confirmed'] is False
    # 确认并删除另一条记录
    code, conf = http_json(base + '/api/workspace/confirm', {'ids': [r0['id']], 'confirmed': True})
    assert conf['summary_counts']['confirmed_count'] == 1
    other_id = [r['id'] for r in conf['records'] if r['id'] != r0['id']][0]
    code, deleted = http_json(base + '/api/workspace/record/delete', {'id': other_id})
    assert deleted['ok'] is True and len(deleted['records']) == 1 and deleted['records'][0]['id'] == r0['id']
    # 运行工作区并检查报告证据附录
    code, job = http_json(base + '/api/workspace/run', {})
    assert job['ok'] is True
    evs = collect_sse(f"{base}/api/run/stream?job={job['job_id']}")
    res = evs[-1]['result']
    assert res['n_valid'] == 1 and len(res['results']) == 1
    xlsx = api_server['out'] / res['outputs']['excel']
    md = api_server['out'] / res['outputs']['markdown']
    docx = api_server['out'] / res['outputs']['docx']
    sheets = pd.ExcelFile(xlsx).sheet_names
    assert '证据来源' in sheets
    ev_df = pd.read_excel(xlsx, sheet_name='证据来源')
    assert '账龄片段_2024.csv' in ' '.join(ev_df['来源文件'].astype(str).tolist())
    assert '证据摘录' in ev_df.columns
    res_df = pd.read_excel(xlsx, sheet_name='对比结果')
    assert '披露值来源' in res_df.columns and '当年实际核销(千元)' in res_df.columns
    md_text = md.read_text(encoding='utf-8')
    assert '证据来源附录' in md_text and '账龄片段_2024.csv' in md_text
    if docx.exists():
        import zipfile
        with zipfile.ZipFile(docx) as zf:
            xml = zf.read('word/document.xml').decode('utf-8')
        assert '证据来源附录' in xml and '账龄片段_2024.csv' in xml


def test_backtest_alternatives_and_exports_api(api_server):
    base = api_server['base']
    code, bt = http_json(base + '/api/backtest/run', {'start_year': 2022, 'end_year': 2025})
    assert code == 200 and bt['ok'] is True
    res = bt['result']
    s = res['summary']
    for k in ['mae_m0_shrunk_pp', 'corr_m0_shrunk_disclosed', 'mae_robust_m1_pp', 'corr_robust_m1_disclosed']:
        assert k in s
    assert s['mae_m0_shrunk_pp'] is not None and s['mae_robust_m1_pp'] is not None
    assert 'exports' in res and res['exports']['xlsx'].startswith('backtests/')
    # 个股明细包含替代模型字段
    c0 = res['cases'][0]
    assert 'm0_shrunk_rate' in c0 and 'robust_m1_rate' in c0 and 'robust_factor' in c0
    # 导出文件可下载，Excel 包含各 sheet
    code, body, headers = http_request(base + '/api/download?name=' + urllib.parse.quote(res['exports']['xlsx']))
    assert code == 200 and len(body) > 1000
    assert 'attachment' in headers.get('Content-Disposition', '')
    out_xlsx = api_server['out'] / res['exports']['xlsx']
    assert set(['配置', '摘要', '分年度', '个股明细', '口径']) <= set(pd.ExcelFile(out_xlsx).sheet_names)
    code, md_body, _ = http_request(base + '/api/download?name=' + urllib.parse.quote(res['exports']['markdown']))
    assert code == 200 and b'#' in md_body and len(md_body) > 500


def test_source_quote_unit_and_merged_conflict_validation():
    doc_names = {'doc.txt'}
    doc_texts = {'doc.txt': '中联重科 2024 应收账款合计 1000 万元；1年以内 600 万元；1-2年 200；2-3年 100；3-4年 50；4-5年 30；5年以上 20'}
    base_raw = {
        'code': '000157', 'name': '中联重科', 'year': '2024', 'unit': '万元',
        'ar_total': 1000, 'age_1y': 600, 'age_1_2y': 200, 'age_2_3y': 100,
        'age_3_4y': 50, 'age_4_5y': 30, 'age_5py': 20,
        'source_file': 'doc.txt', 'source_locator': 'p1',
        'evidence_quote': '中联重科 2024 应收账款合计 1000 万元', 'confidence': 0.9,
    }
    r_ok = ws.normalize_candidate(dict(base_raw), doc_names, doc_texts)
    assert r_ok['status'] == 'ready', r_ok['issues']
    # 空文件名来源：必须判缺失
    r_empty = ws.normalize_candidate(dict(base_raw, source_file=''), doc_names, doc_texts)
    assert r_empty['status'] == 'needs_review' and any('来源' in i for i in r_empty['issues'])
    # 证据摘录中的数字在源文档中不存在：需复核
    r_fake = ws.normalize_candidate(dict(base_raw, evidence_quote='中联重科 2024 应收账款合计 99999 万元'), doc_names, doc_texts)
    assert r_fake['status'] == 'needs_review' and any('证据摘录' in i for i in r_fake['issues'])
    # 缺金额单位：需复核
    no_unit = dict(base_raw)
    no_unit.pop('unit')
    r_unit = ws.normalize_candidate(no_unit, doc_names, doc_texts)
    assert r_unit['status'] == 'needs_review' and any('金额单位' in i for i in r_unit['issues'])
    # 同时给六档和合并档且不一致：需复核
    r_merge = ws.normalize_candidate(dict(base_raw, age_3py_merged=200), doc_names, doc_texts)
    assert r_merge['status'] == 'needs_review' and any('不一致' in i for i in r_merge['issues'])


def test_text_fallback_unit_suffix_and_unknown_unit(tmp_path):
    p1 = tmp_path / 'with_yuan.txt'
    p1.write_text('中联重科 000157 2024 应收账款合计 1000000 元；1年以内 600000 元；1-2年 200000 元；2-3年 100000 元；3-4年 50000 元；4-5年 30000 元；5年以上 20000 元；公司自披露综合计提率 10%',
                  encoding='utf-8')
    d1 = ws.read_document(p1, 'with_yuan.txt')
    res1 = ws.extract_workspace([d1], {'with_yuan.txt': p1}, {})
    r1 = res1['records'][0]
    assert r1['unit'] == '元'
    assert r1['ar_total'] == pytest.approx(1000.0)  # 1,000,000 元 = 1000 千元
    assert r1['age_1y'] == pytest.approx(600.0)
    p2 = tmp_path / 'no_unit.txt'
    p2.write_text('中联重科 000157 2024 应收账款合计 1000；1年以内 600；1-2年 200；2-3年 100；3-4年 50；4-5年 30；5年以上 20；公司自披露综合计提率 10%',
                  encoding='utf-8')
    d2 = ws.read_document(p2, 'no_unit.txt')
    res2 = ws.extract_workspace([d2], {'no_unit.txt': p2}, {})
    r2 = res2['records'][0]
    assert r2['status'] == 'needs_review'
    assert any('金额单位' in i for i in r2['issues'])


def test_workspace_ai_sse_end_to_end_with_mock_chat(api_server, monkeypatch):
    base = api_server['base']
    from core import workspace as ws_mod
    http_json(base + '/api/settings', {'ai_base_url': 'http://127.0.0.1:9/v1',
                                       'ai_api_key': 'unit-test-key', 'ai_model': 'mock-model'})
    http_json(base + '/api/workspace/sample', {})

    def fake_chat(settings, payload_docs):
        return {
            'records': [{
                'code': '000157', 'name': '中联重科', 'year': '2024', 'unit': '万元',
                'ar_total': 2887415.802, 'age_1y': 1687625.198, 'age_1_2y': 378690.03,
                'age_2_3y': 122082.809, 'age_3_4y': 154733.894, 'age_4_5y': 44475.529,
                'age_5py': 499808.342, 'disclosed_comp_rate': '15.1224', 'rate_unit': 'percent',
                'actual_writeoff': 25228.837, 'source_file': '账龄片段_2024.csv',
                'source_locator': '第3行', 'evidence_quote': '000157 中联重科 2024',
                'confidence': 0.9,
            }],
            'unresolved': [], 'summary': 'mock ai summary',
        }

    monkeypatch.setattr(ws_mod, '_chat', fake_chat)
    events = collect_sse(base + '/api/workspace/extract/stream', timeout=30)
    stages = [e.get('stage') for e in events]
    assert 'ai_request' in stages and 'ai_parse' in stages and 'validate' in stages and stages[-1] == 'finished'
    payload = events[-1]['payload']
    assert payload['mode'] == 'ai' and payload['ai_error'] is None
    assert len(payload['records']) == 1
    r = payload['records'][0]
    assert r['ar_total'] == pytest.approx(28874158.02, rel=1e-6)
    assert r['disclosed_comp_rate'] == pytest.approx(0.151224, abs=1e-6)
    assert r['status'] == 'ready', r['issues']


TINY_PNG = __import__('base64').b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9Z1x8AAAAASUVORK5CYII=')


def test_image_document_and_vision_channel(tmp_path, monkeypatch):
    img = tmp_path / '标注截图.png'
    img.write_bytes(TINY_PNG)
    doc = ws.read_document(img, '标注截图.png')
    assert doc['kind'] == 'image' and doc['suffix'] == '.png'
    captured = {}

    def fake_chat(settings, docs_payload, images=None):
        captured['docs'] = docs_payload
        captured['images'] = images
        return {'records': [{
            'code': '688001', 'name': '视觉公司', 'year': '2024', 'unit': '千元',
            'ar_total': 1000, 'age_1y': 600, 'age_1_2y': 200, 'age_2_3y': 100,
            'age_3_4y': 50, 'age_4_5y': 30, 'age_5py': 20,
            'disclosed_comp_rate': '12%', 'rate_unit': 'percent',
            'source_file': '标注截图.png', 'source_locator': '图片整体',
            'evidence_quote': '视觉公司 2024 应收账款合计 1000', 'confidence': 0.86,
        }], 'unresolved': [], 'summary': 'vision test'}

    monkeypatch.setattr(ws, '_chat', fake_chat)
    settings = {'ai_base_url': 'http://mock/v1', 'ai_api_key': 'k', 'ai_model': 'vision-model'}
    res = ws.extract_workspace([doc], {'标注截图.png': img}, settings)
    assert res['mode'] == 'ai' and len(res['records']) == 1
    assert captured['images'] and captured['images'][0]['filename'] == '标注截图.png'
    assert captured['images'][0]['mime'] == 'image/png'
    assert 'data:image/png;base64,' not in captured['docs'][0].get('note', '')
    r = res['records'][0]
    assert r['name'] == '视觉公司' and r['disclosed_comp_rate'] == pytest.approx(0.12)
    # 未配置 AI 时图片提示需要视觉模型，不会伪装成已解析
    res2 = ws.extract_workspace([doc], {'标注截图.png': img}, {})
    assert res2['mode'] == 'rules' and res2['unresolved']
    assert any('视觉' in u['reason'] for u in res2['unresolved'])


def test_scanned_pdf_uses_rendered_page_images(tmp_path, monkeypatch):
    pdf = tmp_path / '扫描年报.pdf'
    pdf.write_bytes(b'%PDF-1.4\n% fake\n')
    doc = {'file_id': 'f1', 'display_name': '扫描年报.pdf', 'suffix': '.pdf', 'kind': 'pdf',
           'size': 20, 'sha256': 'x', 'uploaded_at': 'now', 'scanned': True, 'stored': 'stored.pdf'}
    captured = {}

    def fake_render(path, max_pages=4):
        return [(1, TINY_PNG), (2, TINY_PNG)]

    def fake_chat(settings, docs_payload, images=None):
        captured['images'] = images
        return {'records': [], 'unresolved': [{'source_file': '扫描年报.pdf', 'reason': 'test'}], 'summary': 'pdf vision'}

    monkeypatch.setattr(ws, '_render_pdf_images', fake_render)
    monkeypatch.setattr(ws, '_chat', fake_chat)
    settings = {'ai_base_url': 'http://mock/v1', 'ai_api_key': 'k', 'ai_model': 'vision-model'}
    res = ws.extract_workspace([doc], {'扫描年报.pdf': pdf}, settings)
    assert res['mode'] == 'ai'
    assert [im['label'] for im in captured['images']] == ['扫描年报.pdf 第 1 页', '扫描年报.pdf 第 2 页']
    assert all(im['mime'] == 'image/png' and im['b64'] for im in captured['images'])


def test_workspace_upload_accepts_images_api(api_server, tmp_path):
    base = api_server['base']
    from conftest import multipart_files
    body, ctype = multipart_files([('标注截图.png', TINY_PNG)])
    code, resp, _ = http_request(base + '/api/workspace/upload', data=body, headers={'Content-Type': ctype}, method='POST')
    j = json.loads(resp.decode('utf-8'))
    assert j['ok'] is True and j['docs'][0]['kind'] == 'image'
    assert j['docs'][0]['display_name'] == '标注截图.png'


def test_vision_image_downsampling_and_total_cap(tmp_path, monkeypatch):
    import io as _io
    from PIL import Image

    # 大图降采样：最长边不超过 1600，非透明图转 JPEG
    big = Image.new('RGB', (2400, 1200), (120, 130, 140))
    buf = _io.BytesIO()
    big.save(buf, 'PNG')
    prepared, mime = ws._prepare_image(buf.getvalue(), '.png')
    assert mime == 'image/jpeg'
    out = Image.open(_io.BytesIO(prepared))
    assert max(out.size) <= ws.MAX_IMAGE_DIM

    # 透明图保持 PNG；小图（<=1600 且 <=2MB）不重编码
    tiny_prepared, tiny_mime = ws._prepare_image(TINY_PNG, '.png')
    assert tiny_mime == 'image/png' and tiny_prepared == TINY_PNG

    # 总像素字节上限：第二张图超出总额度时跳过并写入未解决项
    docs, paths = [], {}
    for name in ('a.png', 'b.png'):
        f = tmp_path / name
        f.write_bytes(TINY_PNG)
        docs.append(ws.read_document(f, name))
        paths[name] = f
    captured = {}

    def fake_chat(settings, docs_payload, images=None):
        captured['images'] = images or []
        return {'records': [], 'unresolved': [], 'summary': 'cap test'}

    monkeypatch.setattr(ws, 'MAX_TOTAL_IMAGE_BYTES', len(TINY_PNG))
    monkeypatch.setattr(ws, '_chat', fake_chat)
    settings = {'ai_base_url': 'http://mock/v1', 'ai_api_key': 'k', 'ai_model': 'vision'}
    res = ws.extract_workspace(docs, paths, settings)
    assert len(captured['images']) == 1
    assert any('总大小' in u.get('reason', '') for u in res['unresolved'])


def test_six_buckets_with_consistent_merged_bucket_is_cleared(tmp_path):
    txt = tmp_path / '年报账龄.txt'
    txt.write_text('达刚控股 300103 2024 年 单位：元\n'
                   '1年以内 91,195,673.29\n1至2年 47,694,399.62\n2至3年 75,944,834.70\n'
                   '3至4年 22,938,363.97\n4至5年 21,568,913.96\n5年以上 12,838,045.26\n'
                   '3年以上 57,345,323.19\n合计 272,180,230.80\n', encoding='utf-8')
    doc = ws.read_document(txt, txt.name)
    raw = {
        'code': '300103', 'name': '达刚控股', 'year': '2024', 'unit': '元',
        'ar_total': '272,180,230.80', 'age_1y': '91,195,673.29', 'age_1_2y': '47,694,399.62',
        'age_2_3y': '75,944,834.70', 'age_3_4y': '22,938,363.97', 'age_4_5y': '21,568,913.96',
        'age_5py': '12,838,045.26', 'age_3py_merged': '57,345,323.19',
        'source_file': txt.name, 'source_locator': '账龄表',
        'evidence_quote': '1年以内 91,195,673.29', 'confidence': 0.9,
    }
    rec = ws.normalize_candidate(raw, {txt.name}, {txt.name: doc['text']})
    assert rec['age_3py_merged'] is None
    assert rec['status'] == 'ready', rec['issues']
    assert rec['ar_total'] == pytest.approx(272180.2308)


def test_quote_supported_combined_rows_with_chinese_labels():
    doc = ('1 年以内（含 1 年） 9,249,128,810.02\n3 年以上 79,807,480.29\n'
           '3至 4年 48,247,603.02\n4至 5年 0.00\n5 年以上 31,559,877.27\n合计 9,350,615,229.44\n')
    q1 = '1 年以内（含 1 年） 9,249,128,810.02 …… 合计 9,350,615,229.44'
    q2 = '3 年以上 79,807,480.29；3至 4年 48,247,603.02；4至 5年 0.00；5 年以上 31,559,877.27'
    assert ws._quote_supported(q1, doc)
    assert ws._quote_supported(q2, doc)
    assert not ws._quote_supported('3 年以上 79,807,480.29；5 年以上 99,999,999.99', doc)

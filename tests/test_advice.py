"""AI 复核意见层测试：规则兜底、AI mock、文件输出、API 与安全边界。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import ROOT, collect_sse, http_json, http_request

from core import advice, pipeline


@pytest.fixture(scope='module')
def sample_result(tmp_path_factory):
    out = tmp_path_factory.mktemp('advice_out')
    r = pipeline.run_pipeline(Path(ROOT / 'data' / '输入模板.xlsx'), out_dir=out, base=ROOT)
    return {
        'timestamp': r['timestamp'], 'n_input': r['n_input'], 'n_valid': r['n_valid'],
        'errors': r['errors'], 'results': r['results'], 'outputs': r['outputs'],
        'meta': {'file_name': '输入模板.xlsx', 'warnings': []},
    }


def test_rules_advice_structure_and_markdown(sample_result, tmp_path):
    ad = advice.generate_advice(sample_result, {}, out_dir=tmp_path)
    assert ad['mode'] == 'rules' and ad['ai_error'] is None
    assert ad['findings']
    assert any('差异' in f['title'] or '3pp' in f['title'] for f in ad['findings'])
    assert ad['review_questions'] and ad['suggested_actions'] and ad['limitations']
    assert '不改变任何计量数字' in ad['disclaimer']
    md = (tmp_path / ad['file']).read_text(encoding='utf-8')
    assert 'ECL AI 复核意见' in md and '复核发现' in md and '规则' in md
    # 回退统计应出现（当前样本全部回退）
    assert any('回退' in f['title'] for f in ad['findings'])


def test_ai_advice_via_mock_client_and_prompt_safety(sample_result, monkeypatch, tmp_path):
    captured = {}

    def fake_post(url, api_key, payload, timeout=60, with_json_format=False):
        captured['url'] = url
        captured['api_key'] = api_key
        captured['payload'] = payload
        content = json.dumps({
            'summary': 'AI 摘要：4 条结果，差异集中在 1 家中联重科。',
            'findings': [{
                'company': '中联重科', 'year': '2024', 'severity': 'high',
                'title': '差异需复核', 'detail': 'M0 28.69% 与披露 15.12% 相差 +13.57pp。',
                'evidence_refs': ['输入模板.xlsx / 第2行'],
            }],
            'review_questions': ['核对年报附注。'],
            'suggested_actions': ['补充账龄重分类证据。'],
            'limitations': ['样本较少。'],
        }, ensure_ascii=False)
        return {'choices': [{'message': {'content': content}}]}

    monkeypatch.setattr(advice.si, '_post_json', fake_post)
    settings = {'ai_base_url': 'https://api.example.com/v1', 'ai_api_key': 'secret-advice-key', 'ai_model': 'mock-advice'}
    res_with_ev = dict(sample_result)
    res_with_ev['meta'] = {'evidence': [{'code': '000157', 'name': '中联重科', 'year': '2024',
                                        'sources': [{'file': '输入模板.xlsx', 'locator': '第2行'}]}]}
    ad = advice.generate_advice(res_with_ev, settings, out_dir=tmp_path)
    assert ad['mode'] == 'ai' and ad['model'] == 'mock-advice'
    assert ad['findings'][0]['title'] == '差异需复核'
    assert ad['findings'][0]['evidence_refs'] == ['输入模板.xlsx / 第2行']
    assert captured['url'].endswith('/chat/completions')
    user_msg = captured['payload']['messages'][1]['content']
    assert 'secret-advice-key' not in user_msg
    assert str(ROOT) not in user_msg
    assert '中联重科' in user_msg
    assert '只能使用输入 JSON' in captured['payload']['messages'][0]['content']


def test_ai_advice_failure_falls_back_to_rules(sample_result, monkeypatch, tmp_path):
    def boom(*a, **k):
        raise advice.si.AIError('mock ai down')

    monkeypatch.setattr(advice.si, '_post_json', boom)
    settings = {'ai_base_url': 'http://x/v1', 'ai_api_key': 'k', 'ai_model': 'm'}
    ad = advice.generate_advice(sample_result, settings, out_dir=tmp_path)
    assert ad['mode'] == 'rules'
    assert ad['ai_error'] and 'mock ai down' in ad['ai_error']
    md = (tmp_path / ad['file']).read_text(encoding='utf-8')
    assert 'AI 调用提示' in md and 'mock ai down' in md


def test_advice_api_after_run(api_server, sample_template_copy):
    base = api_server['base']
    # 先上传并跑完流水线
    from conftest import multipart_file
    data, ctype = multipart_file(sample_template_copy.name, sample_template_copy.read_bytes())
    code, body, _ = http_request(base + '/api/upload', data=data, headers={'Content-Type': ctype})
    payload = json.loads(body.decode('utf-8'))
    assert payload['ok'] is True
    job_id = payload['job_id']
    evs = collect_sse(f'{base}/api/run/stream?job={job_id}')
    assert evs[-1]['stage'] == 'finished'
    # 无 job_id 时用最近一次结果；无 AI 配置走规则
    code, adv = http_json(base + '/api/advice/run', {'job_id': job_id})
    assert code == 200 and adv['ok'] is True
    assert adv['advice']['mode'] == 'rules'
    assert adv['file'] and (api_server['out'] / adv['file']).is_file()
    import urllib.parse
    code, md, headers = http_request(base + '/api/download?name=' + urllib.parse.quote(adv['file']))
    assert code == 200 and b'ECL AI' in md
    # 尚未运行任何结果时（新 fixture 不共享）不存在校验：此处已有结果，重复生成应该成功
    code, adv2 = http_json(base + '/api/advice/run', {})
    assert adv2['ok'] is True


def test_rules_advice_matches_evidence_by_company():
    """规则兜底必须只引用当前差异公司-年份的证据，不能挂 evidence[0] 的其他公司来源。"""
    result = {
        'errors': [],
        'results': [
            {'code': '000001', 'name': '甲公司', 'year': '2024', 'm0_rate': 0.25, 'm1_rate': 0.25,
             'disclosed_rate': 0.10, 'diff_m0_vs_disclosed_pp': 15.0, 'diff_m1_vs_disclosed_pp': 15.0,
             'forward_significant': False, 'forward_fallback': 'insufficient_years'},
            {'code': '000002', 'name': '乙公司', 'year': '2024', 'm0_rate': 0.11, 'm1_rate': 0.11,
             'disclosed_rate': 0.10, 'diff_m0_vs_disclosed_pp': 1.0, 'diff_m1_vs_disclosed_pp': 1.0,
             'forward_significant': False, 'forward_fallback': 'not_significant'},
        ],
        'meta': {'evidence': [
            {'code': '000002', 'name': '乙公司', 'year': '2024',
             'sources': [{'file': '乙公司标注.txt', 'locator': '第3行', 'quote': '乙公司 11%'}]},
            {'code': '000001', 'name': '甲公司', 'year': '2024',
             'sources': [{'file': '甲公司标注.txt', 'locator': '第9行', 'quote': '甲公司 10%'}]},
        ]},
    }
    ad = advice.generate_advice(result, {})
    top = ad['findings'][0]
    assert top['company'] == '甲公司'
    assert top['evidence_refs'] == ['甲公司标注.txt / 第9行']
    assert '甲公司标注.txt' in top['detail']
    assert '乙公司标注.txt' not in top['detail']


def test_rules_advice_no_evidence_ref_when_no_match():
    result = {
        'errors': [],
        'results': [
            {'code': '000001', 'name': '甲公司', 'year': '2024', 'm0_rate': 0.25, 'm1_rate': 0.25,
             'disclosed_rate': 0.10, 'diff_m0_vs_disclosed_pp': 15.0, 'diff_m1_vs_disclosed_pp': 15.0,
             'forward_significant': False, 'forward_fallback': 'insufficient_years'},
        ],
        'meta': {'evidence': [
            {'code': '000999', 'name': '无关公司', 'year': '2024',
             'sources': [{'file': '无关.txt', 'locator': '第1行', 'quote': '无关'}]},
        ]},
    }
    ad = advice.generate_advice(result, {})
    top = ad['findings'][0]
    assert top['company'] == '甲公司'
    assert top['evidence_refs'] == []
    assert '无关.txt' not in top['detail']

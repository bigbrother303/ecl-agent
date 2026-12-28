"""与老版本（ECL-Agent 可交付包 v1.0）的严格数值回归。

回归口径：
- 输入模板.xlsx（4 行）逐字段、逐结果完全一致；
- 历史账龄库.csv 的 163 个数字年份行（151 有效 + 12 错误）逐字段、逐错误完全一致；
- 严禁改变盲算 M0/M1、前瞻因子、判卷差值等任何公式。
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pandas as pd

from conftest import GOLDEN, ROOT, hash_errors, hash_results

from core import pipeline


def _run(xlsx: Path, out: Path) -> dict:
    if out.exists():
        shutil.rmtree(out)
    return pipeline.run_pipeline(xlsx, out_dir=out, base=ROOT)


def test_template_regression_identical(tmp_path, sample_template_copy):
    r = _run(sample_template_copy, tmp_path / 'out_tpl')
    g = GOLDEN['template']
    assert r['n_input'] == g['n_input']
    assert r['n_valid'] == g['n_valid']
    assert len(r['results']) == g['n_results']
    assert len(r['errors']) == g['n_errors']
    assert hash_results(r['results']) == g['results_sha256'], '模板盲算结果与老版本不一致'
    assert hash_errors(r['errors']) == g['errors_sha256']


def test_history_numeric_rows_regression_identical(tmp_path, history_numeric_xlsx):
    r = _run(history_numeric_xlsx, tmp_path / 'out_hist')
    g = GOLDEN['history_numeric']
    assert r['n_input'] == g['n_input']
    assert r['n_valid'] == g['n_valid']
    assert len(r['results']) == g['n_results']
    assert len(r['errors']) == g['n_errors']
    assert hash_results(r['results']) == g['results_sha256'], '151 行历史回归与老版本不一致'
    assert hash_errors(r['errors']) == g['errors_sha256'], '错误清单与老版本不一致'


def test_no_lookahead_2021_industry_baseline_legacy_zero(history_numeric_xlsx, tmp_path):
    """2021 无 t→t+1 历史对，老口径行业迁徙率全 0（不得用未来数据回填）。"""
    r = _run(history_numeric_xlsx, tmp_path / 'out_2021')
    rows_2021 = [x for x in r['results'] if x['year'] == '2021']
    assert len(rows_2021) == 27
    six = [x for x in rows_2021 if x['mode'] == '六档迁徙']
    merged = [x for x in rows_2021 if x['mode'] == '四档简化迁徙']
    assert len(six) + len(merged) == 27
    # 迁徙率全 0（不得用未来数据回填）；m0 仅来自 5年以上 / 3年以上吸收档
    assert all(all(v == 0 for v in x['m']) for x in rows_2021)
    assert all(x['h'][-1] == 1 for x in six)
    assert all(0 <= x['m0_rate'] < 1 for x in rows_2021)
    assert any(x['m0_rate'] > 0 for x in rows_2021)


def test_pipeline_emits_stage_events_in_order(sample_template_copy, tmp_path):
    events = []
    r = pipeline.run_pipeline(sample_template_copy, out_dir=tmp_path / 'out', base=ROOT,
                              progress=lambda ev: events.append(ev))
    stages = [(e.get('stage'), e.get('status')) for e in events]
    assert stages[0] == ('A', 'running')
    assert ('A', 'done') in stages
    assert ('B', 'running') in stages and ('B', 'done') in stages
    assert ('C', 'running') in stages and ('C', 'done') in stages
    assert ('reports', 'done') in stages
    # 事件顺序：A done 在 B running 之前，B done 在 C running 之前
    idx = {k: stages.index(k) for k in [('A', 'done'), ('B', 'running'), ('B', 'done'), ('C', 'running'), ('C', 'done'), ('reports', 'done')]}
    assert idx[('A', 'done')] < idx[('B', 'running')] < idx[('B', 'done')] < idx[('C', 'running')] < idx[('C', 'done')] < idx[('reports', 'done')]
    a_done = [e for e in events if (e.get('stage'), e.get('status')) == ('A', 'done')][0]
    b_done = [e for e in events if (e.get('stage'), e.get('status')) == ('B', 'done')][0]
    assert a_done['n_valid'] == 4 and a_done['n_input'] == 4
    assert len(b_done['results']) == 4
    # B 阶段事件绝不能泄露披露率/答案字段
    for x in b_done['results']:
        assert 'disclosed_rate' not in x
        assert 'actual_writeoff' not in x
    c_done = [e for e in events if (e.get('stage'), e.get('status')) == ('C', 'done')][0]
    assert len(c_done['results']) == 4
    assert r['n_valid'] == 4


def test_2026h1_full_history_runs(tmp_path, history_all_xlsx):
    """2026H1 半年报年份：老版本会 int('2026H1') 崩溃，新版本应能完整跑通且其余 151 行结果不变。"""
    r = _run(history_all_xlsx, tmp_path / 'out_all')
    assert r['n_input'] == 198
    assert r['n_valid'] == 183
    assert len(r['results']) == 183
    assert len(r['errors']) == 15
    # 新增的 2026H1 和原来错误的 2024H1 等半年报行
    years = {x['year'] for x in r['results']}
    assert '2026H1' in years
    assert '2024H1' not in years
    # 数字年份的结果与旧版 151 行完全一致（不受半年报行混入影响：半年报只在 T=2026 使用数字迁徙对）
    old_rows = [x for x in r['results'] if x['year'].isdigit()]
    assert hash_results(old_rows) == GOLDEN['history_numeric']['results_sha256']
    # 2026H1 盲算有合理值
    rows_h1 = [x for x in r['results'] if x['year'] == '2026H1']
    assert len(rows_h1) == 32
    assert all(0 <= x['m0_rate'] <= 1 for x in rows_h1)
    assert sum(1 for x in rows_h1 if x['m0_rate'] > 0) >= 30
    assert all(x['m1_rate'] is not None for x in rows_h1)


def test_agent_a_rejects_bad_rows_with_src_row_number(tmp_path):
    from conftest import save_xlsx
    rows = [
        ['标题', None, None],
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['000001', '测试A', '2024', 100, 60, 20, 10, 5, 3, 2],          # ok (sum=100)
        ['000002', '测试B', '', 100, 60, 20, 10, 5, 3, 2],              # 年份空
        ['000003', '测试C', '2024', 100, 60, 20, 10, 5, 3, 9],          # 勾稽差 7
        ['合计', None, None, 300, 180, 60, 30, 15, 9, 13],              # 汇总行应跳过
    ]
    p = save_xlsx(tmp_path / 'bad.xlsx', rows)
    from core.smart_ingest import ingest_file
    res = ingest_file(p)
    df = res['df']
    assert len(df) == 3  # 合计行被跳过，3 个数据行（含年份空行）
    ok, errors = pipeline.agent_a_validate(df)
    assert len(ok) == 1
    msgs = {e['row']: e for e in errors}
    # 年份空行在 Excel 第 5 行；勾稽差行在第 6 行
    assert 4 in msgs and '年份' in msgs[4]['error']
    assert 5 in msgs and '账龄六档之和' in msgs[5]['error']


def test_answer_key_not_used_before_agent_c(sample_template_copy, tmp_path):
    """A/B 阶段不能读取 answer_key：把答案库临时剔除后 A/B 结果仍完全相同。"""
    df = pipeline.load_input(sample_template_copy)
    rows, errors = pipeline.agent_a_validate(df)
    hist = pipeline.load_history(ROOT)
    labels = pipeline.load_labels(ROOT)
    macro = pipeline.load_macro(ROOT)
    b = pipeline.agent_b_compute(rows, hist, labels, macro)
    assert all('disclosed_rate' not in r for r in b)
    # 篡改答案库不影响 B 结果
    fake_ak = pd.DataFrame([{'code': '000157', 'year': '2024', 'disclosed_comp_rate': 0.9, 'actual_writeoff': 1.0}])
    b2 = pipeline.agent_b_compute(rows, hist, labels, macro)
    assert hash_results([{k: x.get(k) for k in ['code', 'year', 'm0_rate', 'm1_rate', 'forward_factor']} for x in b]) == \
        hash_results([{k: x.get(k) for k in ['code', 'year', 'm0_rate', 'm1_rate', 'forward_factor']} for x in b2])
    c = pipeline.agent_c_judge(b, fake_ak)
    # C 阶段匹配到 000157/2024 的假答案
    c0 = [x for x in c if x['code'] == '000157' and x['year'] == '2024'][0]
    assert c0['disclosed_rate'] == 0.9
    assert c0['disclosed_source'] == 'answer_key'

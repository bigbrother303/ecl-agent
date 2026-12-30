"""数值回归：与金标准（tests/golden.json）逐字段一致。

说明：
- 金标准仅用于锁定当前实现的可复现数值，不代表认可旧口径：
  * M0、迁徙率、历史均值、披露对比等字段与老版本逐字段一致（legacy_m0_results_sha256 校验）；
  * 前瞻因子按“统计显著”规则修复后：不显著时 forward_factor=1.0、M1=M0；
  * 行业均值改为留一法（剔除被预测公司自身披露值）后，含 industry_avg_rate 的行哈希同步更新。
"""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pandas as pd

from conftest import GOLDEN, ROOT, canon, hash_errors, hash_results

from core import pipeline

LEGACY_KEYS = ['code', 'name', 'year', 'mode', 'ar_total', 'm', 'h', 'm0_rate',
               'hist_mean_rate', 'disclosed_rate', 'disclosed_page', 'actual_writeoff',
               'industry_avg_rate', 'diff_m0_vs_disclosed_pp', 'diff_histmean_vs_disclosed_pp',
               'diff_m0_vs_histmean_pp', 'diff_m0_vs_industry_pp']


def _hash_legacy_m0(results: list[dict]) -> str:
    rows = [{k: canon(r.get(k)) for k in LEGACY_KEYS} for r in results]
    raw = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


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
    assert g.get('legacy_m0_equal') is True
    assert hash_results(r['results']) == g['results_sha256'], '模板盲算结果与金标准不一致'
    assert _hash_legacy_m0(r['results']) == g['legacy_m0_results_sha256'], '模板 M0 等字段应与老版本一致'
    assert hash_errors(r['errors']) == g['errors_sha256']


def test_history_numeric_rows_regression_identical(tmp_path, history_numeric_xlsx):
    r = _run(history_numeric_xlsx, tmp_path / 'out_hist')
    g = GOLDEN['history_numeric']
    assert r['n_input'] == g['n_input']
    assert r['n_valid'] == g['n_valid']
    assert len(r['results']) == g['n_results']
    assert len(r['errors']) == g['n_errors']
    assert hash_results(r['results']) == g['results_sha256'], '151 行历史回归与金标准不一致'
    assert hash_errors(r['errors']) == g['errors_sha256'], '错误清单与老版本不一致'
    assert _hash_legacy_m0(r['results']) == g['legacy_m0_results_sha256'], '151 行 M0 等字段应与老版本一致'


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
        assert 'disclosed_comp_rate' not in x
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
    # 2026H1 等半年报行（与当前金标准对比；老版本 M0 另由 legacy 哈希校验）
    years = {x['year'] for x in r['results']}
    assert '2026H1' in years
    assert '2024H1' not in years
    # 数字年份结果与当前金标准的 151 行一致（legacy M0 由专门哈希另行校验）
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


def test_answer_key_not_used_before_agent_c(sample_template_copy, tmp_path, monkeypatch):
    """A/B 阶段不能读取 answer_key：禁用 load_answer_key 后 A/B 仍可计算且结果不变。"""
    df = pipeline.load_input(sample_template_copy)
    rows, errors = pipeline.agent_a_validate(df)
    hist = pipeline.load_history(ROOT)
    labels = pipeline.load_labels(ROOT)
    macro = pipeline.load_macro(ROOT)
    b = pipeline.agent_b_compute(rows, hist, labels, macro)
    assert all('disclosed_rate' not in r for r in b)
    def boom(*a, **k):
        raise AssertionError('A/B 阶段不应读取 answer_key')
    monkeypatch.setattr(pipeline, 'load_answer_key', boom)
    b2 = pipeline.agent_b_compute(rows, hist, labels, macro)
    assert hash_results([{k: x.get(k) for k in ['code', 'year', 'm0_rate', 'm1_rate', 'forward_factor']} for x in b]) == \
        hash_results([{k: x.get(k) for k in ['code', 'year', 'm0_rate', 'm1_rate', 'forward_factor']} for x in b2])
    fake_ak = pd.DataFrame([{'code': '000157', 'year': '2024', 'disclosed_comp_rate': 0.9, 'actual_writeoff': 1.0}])
    c = pipeline.agent_c_judge(b, fake_ak)
    # C 阶段匹配到 000157/2024 的假答案
    c0 = [x for x in c if x['code'] == '000157' and x['year'] == '2024'][0]
    assert c0['disclosed_rate'] == 0.9
    assert c0['disclosed_source'] == 'answer_key'

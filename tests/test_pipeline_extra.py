"""流水线通用性测试：任意公司/年份/口径、披露值兜底、用户数据覆盖、产物完整性。"""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from conftest import ROOT, save_xlsx

from core import pipeline


def _df(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def test_new_company_uses_own_multi_year_migration(tmp_path):
    """不在历史库的新公司，若上传表内自带相邻两年六档数据，应使用自身迁徙率。"""
    rows = [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['688001', '新公司甲', 2023, 1000, 600, 200, 100, 50, 30, 20],
        ['688001', '新公司甲', 2024, 1200, 600, 240, 160, 100, 60, 40],
    ]
    p = save_xlsx(tmp_path / 'new_firm.xlsx', rows)
    r = pipeline.run_pipeline(p, out_dir=tmp_path / 'out', base=ROOT)
    assert r['n_valid'] == 2
    rows24 = [x for x in r['results'] if x['year'] == '2024'][0]
    # 2023→2024: 600→240, 200→160/…，迁徙率来自自身而非 0
    assert rows24['m'][0] == pytest.approx(240 / 600)
    assert rows24['m'][1] == pytest.approx(160 / 200)
    assert rows24['mode'] == '六档迁徙'
    assert rows24['hist_mean_rate'] is None  # 无历史三年平均
    # 无披露答案 → 不给披露对比
    assert rows24['disclosed_rate'] is None
    assert rows24['diff_m0_vs_disclosed_pp'] is None


def test_new_company_single_year_falls_back_to_industry(tmp_path):
    rows = [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['688002', '新公司乙', 2024, 1000, 600, 200, 100, 50, 30, 20],
    ]
    p = save_xlsx(tmp_path / 'single.xlsx', rows)
    r = pipeline.run_pipeline(p, out_dir=tmp_path / 'out', base=ROOT)
    assert len(r['results']) == 1
    x = r['results'][0]
    assert x['mode'] == '六档迁徙'
    assert 0 < x['m0_rate'] < 1
    # 行业迁徙率是历史库 2024 及以前年度各档中位数，不应为 0
    assert any(v > 0 for v in x['m'])


def test_merged_four_bucket_end_to_end(tmp_path):
    rows = [
        ['证券代码', '公司简称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3年以上'],
        ['000157', '中联重科', 2024, 500000, 300000, 100000, 50000, 50000],
        ['002685', '华东重机', 2023, 200000, 100000, 50000, 30000, 20000],
    ]
    p = save_xlsx(tmp_path / 'merged.xlsx', rows)
    r = pipeline.run_pipeline(p, out_dir=tmp_path / 'out', base=ROOT)
    assert r['n_valid'] == 2
    for x in r['results']:
        assert 0 < x['m0_rate'] < 1
        # 四档口径下 m 长度为 3（3 年以上直接吸收），h 长度 4
        assert len(x['m']) == 3
        assert len(x['h']) == 4


def test_input_disclosed_rate_fallback_only_at_agent_c(tmp_path):
    rows = [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上', '公司披露计提率', '本期核销'],
        ['688003', '新公司丙', 2024, 1000, 600, 200, 100, 50, 30, 20, '12%', 50],
    ]
    p = save_xlsx(tmp_path / 'fb.xlsx', rows)
    events = []
    r = pipeline.run_pipeline(p, out_dir=tmp_path / 'out', base=ROOT,
                              progress=lambda ev: events.append(ev))
    b_done = [ev for ev in events if ev.get('stage') == 'B' and ev.get('status') == 'done'][0]
    for x in b_done['results']:
        assert 'disclosed_rate' not in x
        assert 'actual_writeoff' not in x
    x = r['results'][0]
    assert x['disclosed_rate'] == pytest.approx(0.12)
    assert x['disclosed_source'] == 'input'
    assert x['actual_writeoff'] == pytest.approx(50.0)
    assert x['diff_m0_vs_disclosed_pp'] == pytest.approx((x['m0_rate'] - 0.12) * 100)


def test_answer_key_precedence_over_input_disclosed(tmp_path):
    rows = [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上', '公司披露计提率'],
        ['000157', '中联重科', 2024, 1000, 600, 200, 100, 50, 30, 20, '99%'],
    ]
    p = save_xlsx(tmp_path / 'precedence.xlsx', rows)
    r = pipeline.run_pipeline(p, out_dir=tmp_path / 'out', base=ROOT)
    x = r['results'][0]
    assert x['disclosed_source'] == 'answer_key'
    assert x['disclosed_rate'] == pytest.approx(0.1512, abs=1e-4)


def test_user_rows_override_history_same_code_year(tmp_path):
    """用户上传的行与历史库同 code+year 时以用户行为准（并影响后续年度迁徙）。"""
    rows = [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['000157', '中联重科', 2024, 1000, 600, 200, 100, 50, 30, 20],
        ['000157', '中联重科', 2025, 1000, 500, 200, 100, 80, 60, 60],
    ]
    p = save_xlsx(tmp_path / 'override.xlsx', rows)
    r = pipeline.run_pipeline(p, out_dir=tmp_path / 'out', base=ROOT)
    assert r['n_valid'] == 2
    x24 = [x for x in r['results'] if x['year'] == '2024'][0]
    x25 = [x for x in r['results'] if x['year'] == '2025'][0]
    assert x24['ar_total'] == pytest.approx(1000)
    # 上传的 2024 数据覆盖历史库同公司同年 → 2025 年 1-2 年迁徙率中位数被更新
    assert x25['m'][1] == pytest.approx(0.33328736931706004, abs=1e-6)


def test_reports_pipeline_generates_outputs_and_warnings(tmp_path, sample_template_copy):
    r = pipeline.run_pipeline(sample_template_copy, out_dir=tmp_path / 'out', base=ROOT)
    outs = r['outputs']
    assert outs['excel'] and Path(outs['excel']).exists()
    assert outs['markdown'] and Path(outs['markdown']).exists()
    assert outs['docx'] and Path(outs['docx']).exists()
    import importlib.util
    if importlib.util.find_spec('pptx'):
        assert outs['pptx'] and Path(outs['pptx']).exists()
    else:
        assert not outs.get('pptx')
    # docx 取决于是否安装 python-docx，可选
    if outs.get('docx'):
        assert Path(outs['docx']).exists()


def test_invalid_input_does_not_crash(tmp_path):
    p = tmp_path / 'empty.xlsx'
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(['无关表头', '列2'])
    ws.append(['x', 'y'])
    wb.save(p)
    r = pipeline.run_pipeline(p, out_dir=tmp_path / 'out', base=ROOT)
    assert r['n_valid'] == 0
    assert r['results'] == []
    assert len(r['errors']) == 1


def test_pipeline_does_not_modify_repo_data(sample_template_copy, tmp_path):
    before = {p.name: p.stat().st_mtime_ns for p in (ROOT / 'data').iterdir()}
    pipeline.run_pipeline(sample_template_copy, out_dir=tmp_path / 'out', base=ROOT)
    after = {p.name: p.stat().st_mtime_ns for p in (ROOT / 'data').iterdir()}
    assert before == after


def test_forward_factor_significance_gate_on_real_data(sample_template_copy, tmp_path):
    r = pipeline.run_pipeline(sample_template_copy, out_dir=tmp_path / 'out', base=ROOT)
    for x in r['results']:
        if x['year'] in ('2024', '2025'):
            # 实际数据 |t|=0.33/0.86，远小于临界值 12.7/4.3 -> 必须回退 1.0
            assert x['forward_factor'] == 1.0
            assert x['forward_significant'] is False
            assert x['m1_rate'] == pytest.approx(x['m0_rate'])
        else:
            assert x['forward_factor'] == 1.0


def test_forward_factor_allows_significant_synthetic_ols():
    # 2021..2035 共 14 个年度对，Z 与损失率严格同向 -> t 很大，应启用前瞻因子
    macro_rows = []
    labels_rows = []
    zs = {}
    for year in range(2021, 2036):
        z = -3.0 + (year - 2021) * (6.0 / 14.0)
        zs[year] = z
        # pmi=50 -> Z = exc_yoy/100
        macro_rows.append({'period': str(year), '挖掘机销量同比_pct': z * 100.0, 'pmi_期末月': 50.0})
        labels_rows.append({'code': 'SYN', 'year': str(year), 'ar_total': 1000.0, 'actual_writeoff': 0.0})
    for s in range(2021, 2035):
        # y_s = w_{s+1}/ar_s = 0.10 + 0.02 * Z_s
        labels_rows[[r['year'] for r in labels_rows].index(str(s + 1))]['actual_writeoff'] = 1000.0 * (0.10 + 0.02 * zs[s])
    labels_rows[0]['actual_writeoff'] = 1000.0 * 0.10
    macro = pd.DataFrame(macro_rows)
    labels = pd.DataFrame(labels_rows)
    ff = pipeline._forward_factor(labels, macro, 2035)
    assert ff['reg_done'] is True
    assert ff['significant'] is True
    assert ff['n_years'] == 13
    assert 0.5 <= ff['forward_factor'] <= 2.0
    assert ff['forward_factor'] != 1.0


def test_large_table_cache_performance(sample_template_copy):
    import time
    hist = pipeline.load_history(ROOT)
    labels = pipeline.load_labels(ROOT)
    macro = pipeline.load_macro(ROOT)
    df = pipeline.load_input(sample_template_copy)
    rows = pd.concat([df] * 500, ignore_index=True)  # 2000 行，改造成不同公司代码/年份
    rows['code'] = [f'9{i:05d}' for i in range(len(rows))]
    t0 = time.perf_counter()
    out = pipeline.agent_b_compute(rows, hist, labels, macro)
    dt = time.perf_counter() - t0
    assert len(out) == 2000
    assert dt < 5.0, f'2000 行盲算耗时 {dt:.2f}s，缓存未生效'


def test_appended_earlier_year_uses_firm_migration_order_independent(tmp_path):
    """回归 reviewer finding：上传早于历史库的年份会追加到末尾，不能因排序假设丢掉公司自身迁徙率。"""
    rows = [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['001226', '拓山重工', 2021, 1000, 600, 200, 100, 50, 30, 20],
        ['001226', '拓山重工', 2022, 1000, 600, 300, 50, 30, 10, 10],
    ]
    p = save_xlsx(tmp_path / 'early.xlsx', rows)
    r = pipeline.run_pipeline(p, out_dir=tmp_path / 'out', base=ROOT)
    x22 = [x for x in r['results'] if x['year'] == '2022'][0]
    # 2021->2022: 1年以内 600 -> 1-2年 300，自身迁徙率第一档 = 0.5
    assert x22['m'][0] == pytest.approx(0.5, abs=1e-6)


def test_answer_key_env_override_and_b_output_isolation(tmp_path, monkeypatch, sample_template_copy):
    # ECL_ANSWER_KEY 指向仓库外文件，C 阶段应使用该文件
    ak = pd.DataFrame([
        {'code': '000157', 'name': '中联重科', 'year': '2024', 'disclosed_comp_rate': 0.42,
         'actual_writeoff': 111.0, 'prov_page': 1},
    ])
    ak_path = tmp_path / 'outside_answers.csv'
    ak.to_csv(ak_path, index=False)
    monkeypatch.setenv('ECL_ANSWER_KEY', str(ak_path))
    df = pipeline.load_answer_key(ROOT)
    assert len(df) == 1 and abs(float(df.iloc[0]['disclosed_comp_rate']) - 0.42) < 1e-9
    r = pipeline.run_pipeline(sample_template_copy, out_dir=tmp_path / 'out', base=ROOT)
    x = [x for x in r['results'] if x['code'] == '000157' and x['year'] == '2024'][0]
    assert x['disclosed_rate'] == pytest.approx(0.42)
    assert x['actual_writeoff'] == pytest.approx(111.0)
    # B 输出不含披露字段
    events = []
    pipeline.run_pipeline(sample_template_copy, out_dir=tmp_path / 'out2', base=ROOT,
                          progress=lambda ev: events.append(ev))
    b_done = [e for e in events if e.get('stage') == 'B' and e.get('status') == 'done'][0]
    for br in b_done['results']:
        assert 'disclosed_rate' not in br and 'actual_writeoff' not in br

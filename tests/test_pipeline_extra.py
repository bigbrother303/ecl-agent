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

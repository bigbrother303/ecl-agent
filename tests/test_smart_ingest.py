"""智能读表（smart_ingest）测试：任意 Excel/CSV 的字段识别、单位换算、手动映射、边界情况。"""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from conftest import ROOT, save_xlsx

from core import smart_ingest as si


# ---------------------------------------------------------------------------
# 用例 A：中文乱表（前置标题行 + 单位写在表外 + 日期写年份 + 实际核销 + 合计行 + 来源行）
# ---------------------------------------------------------------------------
def make_case_a(tmp_path) -> Path:
    rows = [
        ['某某公司应收账款账龄明细表', None, None, None, None, None, None, None, None, None, None],
        ['单位：万元', None, None, None, None, None, None, None, None, None, None],
        [None, None, None, None, None, None, None, None, None, None, None],
        ['股票代码', '公司简称', '报告期', '应收账款账面余额', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上', '本期实际核销'],
        ['000157', '中联重科', '2024-12-31', 2887.4158, 1800.0, 600.0, 300.0, 100.0, 50.0, 37.4158, 120.5],
        ['002685', '华东重机', '2023年', 7669.66, 4000.0, 2000.0, 1000.0, 400.0, 200.0, 69.66, 50.0],
        ['合 计', None, None, 10557.0758, None, None, None, None, None, None, None],
        ['数据来源：公司年报', None, None, None, None, None, None, None, None, None, None],
    ]
    return save_xlsx(tmp_path / 'A_chinese_messy.xlsx', rows)


def test_case_a_header_unit_and_rows(tmp_path):
    p = make_case_a(tmp_path)
    res = si.ingest_file(p)
    info = res['info']
    assert res['mode'] == 'rules'
    assert info['sheet'] == '输入数据'
    assert info['header_row'] == 4  # 与 Excel 实际行号一致
    assert info['unit'] == '万元'
    assert info['n_rows'] == 2
    assert info['skipped_rows'] == 2  # 合计行 + 来源说明行
    assert res['diagnosis']['ready'] is True
    df = res['df']
    # 字段映射
    cols = info['columns']
    assert cols['code']['header'] == '股票代码'
    assert cols['name']['header'] == '公司简称'
    assert cols['year']['header'] == '报告期'
    assert cols['ar_total']['header'] == '应收账款账面余额'
    assert cols['age_5py']['header'] == '5年以上'
    assert cols['actual_writeoff']['header'] == '本期实际核销'
    # 单位换算：万元 → 千元（×10）
    r0 = df.iloc[0]
    assert r0['year'] == '2024'
    assert r0['ar_total'] == pytest.approx(28874.158)
    assert r0['age_1y'] == pytest.approx(18000.0)
    assert r0['actual_writeoff'] == pytest.approx(1205.0)
    assert r0['_src_row'] == 5
    assert df.iloc[1]['year'] == '2023'
    assert df.iloc[1]['_src_row'] == 6


# ---------------------------------------------------------------------------
# 用例 B：英文表头 + 无单位标注
# ---------------------------------------------------------------------------
def test_case_b_english_headers_and_unit_warning(tmp_path):
    rows = [
        ['Ticker', 'Company Name', 'Fiscal Year', 'Total Accounts Receivable',
         'Within 1 year', '1-2 years', '2-3 years', '3-4 years', '4-5 years', 'Over 5 years'],
        ['000157', 'Zoomlion', 2024, 500000, 300000, 100000, 50000, 30000, 15000, 5000],
    ]
    p = save_xlsx(tmp_path / 'B_english.xlsx', rows)
    res = si.ingest_file(p)
    assert res['info']['header_row'] == 1
    assert res['info']['unit'] == '千元'
    assert any('未明确标注金额单位' in w for w in res['info']['warnings'])
    assert res['diagnosis']['ready'] is True
    df = res['df']
    assert df.iloc[0]['code'] == '000157'
    assert df.iloc[0]['year'] == '2024'
    assert df.iloc[0]['ar_total'] == 500000


# ---------------------------------------------------------------------------
# 用例 C：单位元 + 3 年以上合并档 + 无代码/名称 + 年份写在标题
# ---------------------------------------------------------------------------
def test_case_c_merged_bucket_yuan_default_year(tmp_path):
    rows = [
        ['2024年度应收账款账龄表', None, None, None, None, None, None],
        ['单位：元', None, None, None, None, None, None],
        [None, None, None, None, None, None, None],
        ['项目', '应收账款合计', '1年以内', '1-2年', '2-3年', '3年以上'],
        ['客户A', 1000000, 600000, 200000, 100000, 100000],
        ['合计', 1000000, 600000, 200000, 100000, 100000],
    ]
    p = save_xlsx(tmp_path / 'C_merged.xlsx', rows)
    res = si.ingest_file(p)
    info = res['info']
    assert info['header_row'] == 4
    assert info['unit'] == '元'
    assert info['default_year'] == '2024'
    assert res['diagnosis']['ready'] is True
    df = res['df']
    assert len(df) == 1
    r = df.iloc[0]
    assert r['age_3py_merged'] == pytest.approx(100.0)  # 100000 元 → 100 千元
    assert r['ar_total'] == pytest.approx(1000.0)
    assert r['year'] == '2024'
    assert r['code'].startswith('ROW')  # 未映射名称/代码列时生成可回溯占位编号
    assert r['name'].startswith('第') and r['_src_row'] == 5


# ---------------------------------------------------------------------------
# 用例 D：任意新公司 + 半年报 2024H1 + 空年份 + CSV 编码
# ---------------------------------------------------------------------------
def test_case_d_new_company_half_year_missing_year(tmp_path):
    rows = [
        ['证券代码', '证券简称', '报告期', '应收账款余额', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上', '公司披露计提比例'],
        ['688999', '新公司A', '2024H1', 1000, 500, 200, 150, 80, 40, 30, '12.5%'],
        ['688998', '新公司B', '', 2000, 1000, 400, 300, 200, 60, 40, 0.18],
        ['688997', '新公司C', '2024-06-30', 500, 300, 100, 50, 30, 10, 10, 20],
    ]
    p = save_xlsx(tmp_path / 'D_new.xlsx', rows)
    res = si.ingest_file(p)
    assert res['diagnosis']['ready'] is True
    df = res['df']
    assert df.iloc[0]['year'] == '2024H1'
    assert df.iloc[1]['year'] == ''
    assert df.iloc[2]['year'] == '2024'
    # 披露率百分比转小数（20 视为 20%）
    assert df.iloc[0]['disclosed_comp_rate'] == pytest.approx(0.125)
    assert df.iloc[1]['disclosed_comp_rate'] == pytest.approx(0.18)
    assert df.iloc[2]['disclosed_comp_rate'] == pytest.approx(0.20)

    from core import pipeline
    r = pipeline.run_pipeline(p, out_dir=tmp_path / 'out', base=ROOT)
    assert r['n_input'] == 3
    assert r['n_valid'] == 2
    assert len(r['errors']) == 1
    # 空年份行报错并给出 Excel 行号（第 3 行）
    assert r['errors'][0]['row'] == 3
    assert '年份' in r['errors'][0]['error']
    # 2024H1 的年度归属：按 2024 年度计算（迁徙对 t+1 ≤ 2024）
    r_h1 = [x for x in r['results'] if x['year'] == '2024H1'][0]
    assert r_h1['m0_rate'] > 0
    # 新公司不在判分参考样本中，但输入表自带披露率 → C 阶段用表内自带值对比
    assert r_h1['disclosed_rate'] == pytest.approx(0.125)
    assert r_h1['disclosed_source'] == 'input'


# ---------------------------------------------------------------------------
# CSV 编码 / 分隔符 / 数值解析
# ---------------------------------------------------------------------------
def test_csv_encodings_and_delimiter(tmp_path):
    base = pd.DataFrame([
        ['000157', '中联重科', '2024', '100000', '60000', '20000', '10000', '5000', '3000', '2000'],
        ['002685', '华东重机', '2023', '200000', '120000', '40000', '20000', '10000', '6000', '4000'],
    ], columns=['股票代码', '公司简称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'])

    variants = [
        ('utf8.csv', base.to_csv(index=False).encode('utf-8'), ','),
        ('utf8bom.csv', base.to_csv(index=False).encode('utf-8-sig'), ','),
        ('gbk.csv', base.to_csv(index=False).encode('gbk'), ','),
        ('tab.csv', base.to_csv(index=False, sep='\t').encode('utf-8'), '\t'),
        ('semi.csv', base.to_csv(index=False, sep=';').encode('utf-8-sig'), ';'),
    ]
    for name, data, sep in variants:
        p = tmp_path / name
        p.write_bytes(data)
        res = si.ingest_file(p)
        assert res['diagnosis']['ready'] is True, name
        assert res['info']['n_rows'] == 2, name
        assert res['df'].iloc[0]['ar_total'] == 100000, name
        assert res['df'].iloc[0]['year'] == '2024', name


def test_utf16_csv(tmp_path):
    df = pd.DataFrame([
        ['000157', '中联重科', '2024', '100000', '60000', '20000', '10000', '5000', '3000', '2000'],
    ], columns=['股票代码', '公司简称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'])
    p = tmp_path / 'utf16.csv'
    p.write_bytes(df.to_csv(index=False).encode('utf-16'))
    res = si.ingest_file(p)
    assert res['diagnosis']['ready'] is True
    assert res['info']['n_rows'] == 1


def test_unit_parsing_and_amount_conversion():
    assert si._parse_unit('单位：百万元') == '百万元'
    assert si._parse_unit('金额单位: 人民币元') == '元'
    assert si._parse_unit('Unit: RMB thousand') == '千元'
    assert si._parse_unit('xlsx') is None  # 不能误中“元”
    assert si._amount_to_qianyuan('1,234.50万元', '千元') == pytest.approx(12345.0)
    assert si._amount_to_qianyuan('(200)', '千元') == pytest.approx(-200.0)
    assert si._amount_to_qianyuan('1.2亿', '千元') == pytest.approx(120000.0)
    assert si._amount_to_qianyuan('RMB 500', '元') == pytest.approx(0.5)
    assert si._amount_to_qianyuan('—', '千元') is None
    assert si._amount_to_qianyuan('abc', '千元') is None


def test_heuristic_skill_multi_sheet_prefers_correct_sheet(tmp_path):
    from openpyxl import Workbook
    wb = Workbook()
    ws1 = wb.active
    ws1.title = '封面'
    ws1.append(['本工作簿包含三个 sheet'])
    ws2 = wb.create_sheet('说明')
    ws2.append(['填表说明', '请勿修改表头'])
    ws3 = wb.create_sheet('账龄数据')
    ws3.append(['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'])
    ws3.append(['000157', '中联重科', 2024, 1000, 600, 200, 100, 50, 30, 20])
    p = tmp_path / 'multi.xlsx'
    wb.save(p)
    res = si.ingest_file(p)
    assert res['info']['sheet'] == '账龄数据'
    assert res['diagnosis']['ready'] is True
    assert res['info']['n_rows'] == 1


def test_unrelated_table_reports_missing_fields(tmp_path):
    rows = [['姓名', '年龄', '城市'], ['张三', 30, '北京'], ['李四', 25, '上海']]
    p = save_xlsx(tmp_path / 'unrelated.xlsx', rows)
    res = si.ingest_file(p)
    assert res['diagnosis']['ready'] is False
    assert res['diagnosis']['missing']
    assert res['mode'] == 'rules'


def test_manual_mapping_override(tmp_path):
    # 表头完全看不出含义的列：A=名称 B=金额 C~H 分档 I=年份
    rows = [
        ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', 'I'],
        ['测试公司', 1000, 600, 200, 100, 50, 30, 20, 2024],
    ]
    p = save_xlsx(tmp_path / 'manual.xlsx', rows)
    res0 = si.ingest_file(p)
    assert res0['diagnosis']['ready'] is False
    mapping = {
        'sheet': '输入数据', 'header_row': 1, 'unit': '千元', 'default_year': '2024',
        'columns': {
            'name': 0, 'ar_total': 1, 'age_1y': 2, 'age_1_2y': 3, 'age_2_3y': 4,
            'age_3_4y': 5, 'age_4_5y': 6, 'age_5py': 7, 'year': 8,
        },
        'skip_row_patterns': ['合计'],
    }
    res = si.ingest_file(p, mapping=mapping)
    assert res['mode'] == 'manual'
    assert res['diagnosis']['ready'] is True
    df = res['df']
    assert df.iloc[0]['ar_total'] == 1000
    assert df.iloc[0]['code'] == '测试公司'
    assert df.iloc[0]['year'] == '2024'
    # 列字母形式的映射也可用
    mapping2 = dict(mapping, columns={k: v for k, v in mapping['columns'].items()})
    mapping2['columns'] = {k: chr(ord('A') + v) for k, v in mapping['columns'].items()}
    res2 = si.ingest_file(p, mapping=mapping2)
    assert res2['diagnosis']['ready'] is True
    assert res2['df'].iloc[0]['ar_total'] == 1000


def test_rate_to_decimal_modes():
    # 带 % 的值永远只除一次：0.85% -> 0.0085
    assert si._rate_to_decimal('0.85%') == pytest.approx(0.0085)
    assert si._rate_to_decimal('12.5%') == pytest.approx(0.125)
    assert si._rate_to_decimal('0.85%', 'percent') == pytest.approx(0.0085)
    assert si._rate_to_decimal('0.85%', 'decimal') == pytest.approx(0.0085)
    # auto：<=1 视为小数，>1 视为百分数
    assert si._rate_to_decimal(0.85) == pytest.approx(0.85)
    assert si._rate_to_decimal('0.85') == pytest.approx(0.85)
    assert si._rate_to_decimal(20) == pytest.approx(0.20)
    # percent：0.85 -> 0.85% = 0.0085；20 -> 20% = 0.20
    assert si._rate_to_decimal(0.85, 'percent') == pytest.approx(0.0085)
    assert si._rate_to_decimal('20', 'percent') == pytest.approx(0.20)
    # decimal：明确按小数；0.85 -> 85%
    assert si._rate_to_decimal(0.85, 'decimal') == pytest.approx(0.85)
    assert si._rate_to_decimal(0.0085, 'decimal') == pytest.approx(0.0085)
    assert si._rate_to_decimal(None, 'percent') is None


def test_ingest_rate_unit_percent_override(tmp_path):
    rows = [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上', '公司披露计提率'],
        ['688999', '测试公司', 2024, 1000, 600, 200, 100, 50, 30, 20, 0.85],
    ]
    p = save_xlsx(tmp_path / 'rate.xlsx', rows)
    base = si.ingest_file(p)
    mapping = dict(base['mapping'])
    mapping['rate_unit'] = 'percent'
    res = si.ingest_file(p, mapping=mapping)
    assert res['info']['rate_unit'] == 'percent'
    assert res['df'].iloc[0]['disclosed_comp_rate'] == pytest.approx(0.0085)
    # 自动模式保留原语义 0.85 = 85%
    res_auto = si.ingest_file(p)
    assert res_auto['info']['rate_unit'] == 'auto'
    assert res_auto['df'].iloc[0]['disclosed_comp_rate'] == pytest.approx(0.85)


def test_rate_unit_decimal_and_percent_string_ingest(tmp_path):
    rows = [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上', '公司披露计提率'],
        ['688998', '测试公司', 2024, 1000, 600, 200, 100, 50, 30, 20, '0.85'],
    ]
    p = save_xlsx(tmp_path / 'rate2.xlsx', rows)
    base = si.ingest_file(p)
    m = dict(base['mapping'])
    m['rate_unit'] = 'decimal'
    r_dec = si.ingest_file(p, mapping=m)
    assert r_dec['df'].iloc[0]['disclosed_comp_rate'] == pytest.approx(0.85)
    m['rate_unit'] = 'percent'
    r_pct = si.ingest_file(p, mapping=m)
    assert r_pct['df'].iloc[0]['disclosed_comp_rate'] == pytest.approx(0.0085)
    # 带 % 的字符串在 percent 模式下也只除一次
    rows[1][10] = '0.85%'
    p2 = save_xlsx(tmp_path / 'rate3.xlsx', rows)
    base2 = si.ingest_file(p2)
    m2 = dict(base2['mapping'])
    m2['rate_unit'] = 'percent'
    r_pct2 = si.ingest_file(p2, mapping=m2)
    assert r_pct2['df'].iloc[0]['disclosed_comp_rate'] == pytest.approx(0.0085)

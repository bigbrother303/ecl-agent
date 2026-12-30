#!/usr/bin/env python3
"""ECL 三 Agent 流水线核心（A 读入校验 → B 盲算 + 基准 → C 判卷 + 交付物）。

设计原则：
- 数值计算全部在本文件（纯 Python / pandas 读取 + ecl_core_std 标准库计算），
  LLM 只负责“读懂任意 Excel 的表头与口径”，不参与任何数值计算；
- Agent A/B 不读取判分参考数据，仅 C 阶段读取；
- 所有函数与原版保持兼容，新增的 progress 回调仅用于界面实时展示，不影响计算结果。
"""
from __future__ import annotations

import math
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Callable

import pandas as pd

HERE = Path(__file__).resolve().parent
BASE = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

try:  # 包内导入（PyInstaller / 作为包使用时）
    from .ecl_core_std import compute_loss_rates, median, ols  # noqa: F401
except ImportError:  # 直接运行脚本时
    from ecl_core_std import compute_loss_rates, median, ols  # type: ignore # noqa: F401

AGE_COLS = ['age_1y', 'age_1_2y', 'age_2_3y', 'age_3_4y', 'age_4_5y', 'age_5py']
AGE_LABELS = ['1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上']
NUMERIC_FIELDS = ['ar_total', 'prov_total', 'disclosed_comp_rate', 'actual_writeoff'] + AGE_COLS + ['age_3py_merged']

COL_ALIASES = {
    '股票代码': 'code', '公司代码': 'code', '代码': 'code', '证券代码': 'code', '股票简称': 'name',
    '公司名称': 'name', '公司': 'name', '名称': 'name', '公司简称': 'name', '客户名称': 'name',
    '年份': 'year', '年度': 'year', '报告期': 'year', '期间': 'year',
    '应收账款合计_千元': 'ar_total', '应收账款合计': 'ar_total', '应收合计': 'ar_total',
    '应收账款期末余额': 'ar_total', '应收账款余额': 'ar_total', '应收账款': 'ar_total',
    '1年以内': 'age_1y', '1年以内_千元': 'age_1y', '1年以内（含1年）': 'age_1y', '1年以下': 'age_1y',
    '1-2年': 'age_1_2y', '1至2年': 'age_1_2y', '1-2年_千元': 'age_1_2y',
    '2-3年': 'age_2_3y', '2至3年': 'age_2_3y', '2-3年_千元': 'age_2_3y',
    '3-4年': 'age_3_4y', '3至4年': 'age_3_4y', '3-4年_千元': 'age_3_4y',
    '4-5年': 'age_4_5y', '4至5年': 'age_4_5y', '4-5年_千元': 'age_4_5y',
    '5年以上': 'age_5py', '5年以上_千元': 'age_5py',
    '3年以上合并': 'age_3py_merged', '3年以上合并_千元': 'age_3py_merged', '3年以上': 'age_3py_merged',
    '报告类型': 'report_kind', '样本组': 'sample_group',
    '坏账准备合计_千元': 'prov_total', '坏账准备合计': 'prov_total', '坏账准备期末余额': 'prov_total', '坏账准备': 'prov_total',
    '公司自披露综合计提率_小数': 'disclosed_comp_rate', '公司自披露综合计提率': 'disclosed_comp_rate',
    '综合计提率': 'disclosed_comp_rate', '实际核销额_千元': 'actual_writeoff', '实际核销额': 'actual_writeoff',
    '坏账准备取值来源': 'prov_source', '坏账准备页码': 'prov_page', '账龄页码': 'ages_page',
    '备注': 'note',
}
MACRO_ALIASES = {
    '期间': 'period',
    '采购经理指数（PMI）口径说明': 'pmi口径说明',
    '采购经理指数（PMI）_期末月': 'pmi_期末月',
    '国内生产总值（GDP）_同比（%）': 'gdp_同比_pct',
    '固定资产投资（累计）_同比（%）': '固投累计同比_pct',
    '规模以上工业增加值_同比（%）': '规上工业增加值同比_pct',
    '挖掘机销量（台）': '挖掘机销量_台',
    '挖掘机销量_同比（%）': '挖掘机销量同比_pct',
    '来源_中国工程机械工业协会（CCMA）': '来源_工程机械协会CCMA',
}
REQUIRED = ['ar_total']


def _norm_code(v) -> str:
    s = str(v).strip()
    if s.endswith('.0'):
        s = s[:-2]
    return s.zfill(6) if s.isdigit() else s


def _norm_year(v) -> str:
    """把 2024 / 2024.0 / 2024年 / 2024-12-31 / 2024H1 / 2026H1 等统一成字符串。"""
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ''
    if hasattr(v, 'year') and hasattr(v, 'month') and not isinstance(v, (int, float, str)):
        return str(v.year)
    s = str(v).strip()
    if not s or s.lower() == 'nan':
        return ''
    if s.endswith('.0') and s[:-2].isdigit():
        s = s[:-2]
    m = re.match(r'^(\d{4})([Hh][12])$', s)
    if m:
        return m.group(1) + m.group(2).upper()
    m = re.match(r'^(\d{4})(?:\s*年)?(?:\s*(?:年报|半年报|中报|年度|半年度|一季报|三季报))?$', s)
    if m:
        return m.group(1)
    m = re.match(r'^(\d{4})\s*[年./\-]\s*\d{1,2}(?:\s*[月./\-]\s*\d{1,2}\s*日?)?(?:[ T].*)?$', s)
    if m:
        return m.group(1)
    return s


def _year_int(y) -> int | None:
    """从年份标识中提取用于计算的年度；无法解析时返回 None。"""
    m = re.search(r'(\d{4})', str(y))
    return int(m.group(1)) if m else None


def _normalize_df(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df.columns = [COL_ALIASES.get(str(c).strip(), str(c).strip()) for c in df.columns]
    if 'code' not in df.columns and 'name' in df.columns:
        df['code'] = df['name']
    if 'code' in df.columns:
        df['code'] = df['code'].map(_norm_code)
    if 'year' in df.columns:
        df['year'] = df['year'].map(_norm_year)
    if 'name' not in df.columns:
        if 'code' in df.columns:
            df['name'] = df['code']
        else:
            df['name'] = ''
    for c in NUMERIC_FIELDS:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors='coerce')
    return df


def load_input(path: str | Path) -> pd.DataFrame:
    """读取拖入的 Excel/CSV：优先走智能识表（支持任意表头/单位/CSV 编码），标准表则直接兼容。"""
    p = Path(path)
    try:
        try:
            from .smart_ingest import ingest_file
        except ImportError:
            from smart_ingest import ingest_file  # type: ignore
        res = ingest_file(p, settings={})
        df = res.get('df')
        if df is not None and (len(df) or 'ar_total' in df.columns):
            return _normalize_df(df)
    except Exception:
        pass
    # 兜底：原始老逻辑（读不到/无关表时保留原始列，由 Agent A 报缺失字段）
    if p.suffix.lower() in ('.xlsx', '.xlsm', '.xls'):
        xl = pd.ExcelFile(p)
        sheet = next((s for s in xl.sheet_names if '说明' not in s and 'readme' not in s.lower()), xl.sheet_names[0])
        df = pd.read_excel(p, sheet_name=sheet)
    else:
        df = pd.read_csv(p)
    return _normalize_df(df)


def load_history(base: Path = BASE) -> pd.DataFrame:
    df = pd.read_csv(base / 'data' / '历史账龄库.csv')
    return _normalize_df(df)


def load_labels(base: Path = BASE) -> pd.DataFrame:
    df = pd.read_csv(base / 'data' / '历史核销标签.csv')
    return _normalize_df(df)


def load_answer_key(base: Path = BASE) -> pd.DataFrame:
    """判分参考数据（公司自披露值）。可用环境变量 ECL_ANSWER_KEY 指向仓库外文件。"""
    override = os.environ.get('ECL_ANSWER_KEY', '').strip()
    path = Path(override) if override else base / 'data' / '判分参考_公司披露值.csv'
    df = pd.read_csv(path, encoding='utf-8-sig')
    return _normalize_df(df)


def load_macro(base: Path = BASE) -> pd.DataFrame:
    df = pd.read_csv(base / 'data' / '宏观时序.csv', dtype={'period': str})
    df.columns = [MACRO_ALIASES.get(str(c).strip(), str(c).strip()) for c in df.columns]
    return df


def _six_complete(row) -> bool:
    return all(pd.notna(row.get(c)) for c in AGE_COLS)


def agent_a_validate(df: pd.DataFrame) -> tuple[pd.DataFrame, list[dict]]:
    """Agent A：结构校验 + 勾稽。返回 (合法行, 错误列表)。"""
    if not len(df):
        return pd.DataFrame(), [{'row': None, 'error': '输入中没有可读取的数据行'}]
    ok_rows, errors = [], []
    missing = [c for c in REQUIRED if c not in df.columns]
    if 'year' not in df.columns:
        missing.append('year')
    has_age = any(c in df.columns for c in AGE_COLS + ['age_3py_merged'])
    if not has_age:
        missing.append('age_1y...age_5py / age_3py_merged')
    if missing:
        return pd.DataFrame(), [{'row': None, 'error': f'缺少必需列：{missing}'}]
    seen_keys = set()
    for idx, row in df.iterrows():
        row = row.copy()
        errs = []
        if pd.isna(row.get('ar_total')) or row['ar_total'] <= 0:
            errs.append('应收账款合计（ar_total）必须为正数')
        if _year_int(row.get('year')) is None:
            errs.append('年份（year）为空或无法解析，无法参与年度迁徙/前瞻（可在映射面板填写默认年份）')
        six_all = all(pd.notna(row.get(c)) for c in AGE_COLS)
        merged_v = row.get('age_3py_merged')
        if six_all and pd.notna(merged_v):
            try:
                merged_f = float(merged_v)
                detail_sum = float(row['age_3_4y']) + float(row['age_4_5y']) + float(row['age_5py'])
                if abs(detail_sum - merged_f) <= 2.0:
                    # 年报常同时列示“3年以上”小计与明细：一致时优先六档，清空合并档
                    row['age_3py_merged'] = float('nan')
                else:
                    errs.append(f'六档账龄与 3年以上小计不一致（明细合计 {detail_sum:,.2f} vs 小计 {merged_f:,.2f} 千元），请核对')
            except Exception:  # noqa: BLE001
                errs.append('3年以上合并档不是有效数字，请核对')
        key = (str(row.get('code') or row.get('name') or '').strip(), str(row.get('year') or '').strip())
        if key[0] and key[1]:
            if key in seen_keys:
                errs.append(f'重复的公司-年份记录：{key[0]} / {key[1]}，请去重后再计量')
            else:
                seen_keys.add(key)
        if _six_complete(row):
            s = sum(row[c] for c in AGE_COLS)
            if abs(s - row['ar_total']) > 2.0:
                errs.append(f'账龄六档之和 {s:,.2f} 与应收合计 {row["ar_total"]:,.2f} 相差 {s-row["ar_total"]:,.2f} 千元（容差 ±2）')
        elif pd.notna(row.get('age_3py_merged')):
            vals = [row.get(c) for c in AGE_COLS[:3]] + [row['age_3py_merged']]
            if all(pd.notna(v) for v in vals):
                s = sum(vals)
                if abs(s - row['ar_total']) > 2.0:
                    errs.append(f'四档之和 {s:,.2f} 与应收合计相差 {s-row["ar_total"]:,.2f} 千元')
            else:
                errs.append('四档合并口径不完整（需 1年以内、1-2年、2-3年、3年以上合并）')
        else:
            errs.append('账龄分档不完整（既非六档齐全，也无 3年以上合并档）')
        if errs:
            src_row = row.get('_src_row')
            row_no = int(src_row) if pd.notna(src_row) else int(idx) + 2
            errors.append({'row': row_no, 'code': row.get('code'), 'name': row.get('name'), 'year': row.get('year'), 'error': '；'.join(errs)})
        else:
            ok_rows.append(row)
    return pd.DataFrame(ok_rows), errors


def _pair_roll_rates(r1, r2) -> list[float | None] | None:
    """一对相邻年度账龄行的五档迁徙率；任一行非六档齐全时返回 None。"""
    if not (_six_complete(r1) and _six_complete(r2)):
        return None
    v1 = [r1[c] for c in AGE_COLS]
    v2 = [r2[c] for c in AGE_COLS]
    out = []
    for j in range(5):
        out.append(min(1.0, max(0.0, v2[j + 1] / v1[j])) if v1[j] > 0 else None)
    return out


def _hist_pair_index(hist: pd.DataFrame):
    """一次性建立按代码/年份索引和相邻年度迁徙率对，避免逐行重建全量历史。"""
    by_key = {}
    for _, r in hist.iterrows():
        by_key[(str(r['code']), str(r['year']))] = r
    ind_pairs = []  # (年度 yi, 5 档迁徙率)，原口径：yi+1 <= T 可用
    firm_pairs: dict[str, list[tuple[int, list[float | None]]]] = {}
    for (code, year), r1 in by_key.items():
        yi = _year_int(year)
        if yi is None:
            continue
        r2 = by_key.get((code, str(yi + 1)))
        if r2 is None:
            continue
        rates = _pair_roll_rates(r1, r2)
        if rates is None:
            continue
        ind_pairs.append((yi, rates))
        # 公司自身迁徙率原口径：y ∈ [2021, T-1]，且只看整数年份键
        if year == str(yi) and yi >= 2021:
            firm_pairs.setdefault(code, []).append((yi, rates))
    return by_key, ind_pairs, firm_pairs


def _industry_roll_rates_from(ind_pairs, T: int) -> list[float]:
    per_j = [[] for _ in range(5)]
    for yi, rates in ind_pairs:
        if yi + 1 > T:
            continue
        for j, v in enumerate(rates):
            if v is not None:
                per_j[j].append(v)
    return [median(x) if x else 0.0 for x in per_j]


def _firm_roll_rates_from(firm_pairs: dict, code: str, T: int) -> list[float | None]:
    per_j = [[] for _ in range(5)]
    for y, rates in firm_pairs.get(str(code), []):
        if y >= T:
            continue
        for j, v in enumerate(rates):
            if v is not None:
                per_j[j].append(v)
    return [median(x) if x else None for x in per_j]


def _industry_roll_rates(hist: pd.DataFrame, T: int) -> list[float]:
    """全样本 t→t+1（t+1 ≤ T）六档迁徙率的行业各档中位数（严格不使用 T 之后的未来数据）。"""
    _, ind_pairs, _ = _hist_pair_index(hist)
    return _industry_roll_rates_from(ind_pairs, T)


def _firm_roll_rates(hist: pd.DataFrame, code: str, T: int) -> list[float | None]:
    _, _, firm_pairs = _hist_pair_index(hist)
    return _firm_roll_rates_from(firm_pairs, code, T)


def _macro_Z(macro: pd.DataFrame, period: str) -> float | None:
    r = macro[macro['period'].astype(str) == str(period)]
    if len(r) == 0:
        return None
    r = r.iloc[0]
    exc = r.get('挖掘机销量同比_pct')
    pmi = r.get('pmi_期末月')
    if pd.isna(exc) or pd.isna(pmi):
        return None
    return float(exc) / 100.0 + (float(pmi) - 50.0) / 10.0


_T_CRIT_95 = {
    1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306,
    9: 2.262, 10: 2.228, 11: 2.201, 12: 2.179, 13: 2.160, 14: 2.145, 15: 2.131,
    16: 2.120, 17: 2.110, 18: 2.101, 19: 2.093, 20: 2.086, 21: 2.080, 22: 2.074,
    23: 2.069, 24: 2.064, 25: 2.060, 26: 2.056, 27: 2.052, 28: 2.048, 29: 2.045, 30: 2.042,
    31: 2.040, 32: 2.037, 33: 2.035, 34: 2.032, 35: 2.030, 36: 2.028, 37: 2.026, 38: 2.024,
    39: 2.023, 40: 2.021, 45: 2.014, 50: 2.009, 60: 2.000, 80: 1.990, 100: 1.984, 120: 1.980,
}


def _t_critical_95(df: int) -> float:
    """双侧 5% t 临界值；超出表范围时取不低于真实临界值的保守值。"""
    if df in _T_CRIT_95:
        return _T_CRIT_95[df]
    for k in sorted(_T_CRIT_95):
        if k > df:
            return _T_CRIT_95[k]
    return 1.980


def _aligned_year_totals(labels: pd.DataFrame, year: str) -> tuple[dict[str, float], dict[str, float]]:
    """返回某年按公司代码聚合的应收总额与核销额（仅保留有效数值）。"""
    ar_by: dict[str, float] = {}
    wo_by: dict[str, float] = {}
    sub = labels[labels['year'].astype(str) == str(year)]
    for _, r in sub.iterrows():
        code = str(r.get('code') or '').strip()
        if not code:
            continue
        ar = r.get('ar_total')
        wo = r.get('actual_writeoff')
        try:
            if pd.notna(ar) and float(ar) > 0:
                ar_by[code] = ar_by.get(code, 0.0) + float(ar)
        except Exception:  # noqa: BLE001
            pass
        try:
            if pd.notna(wo):
                wo_by[code] = wo_by.get(code, 0.0) + float(wo)
        except Exception:  # noqa: BLE001
            pass
    return ar_by, wo_by


def _forward_factor(labels: pd.DataFrame, macro: pd.DataFrame, T: int) -> dict:
    """OLS 前瞻因子（严格先验：训练对与归一化基准均不使用评估年度 T 的标签）。

    - 只用已实现年度对 (Z_s, w_{s+1})，且 s+1 <= T-1（不把评估年度 T 的核销标签放入训练）；
    - 归一化基准均值 ybar 只使用 s <= T-1 的已实现年度，排除评估年度 T 的核销/应收标签；
    - 分子/分母按公司代码取交集后聚合，避免新上市公司只进入分子或分母样本不一致；
    - 有效年度对不足 3 个、缺当期宏观或斜率 |t| 未超过双侧 5% 临界值时回退 1.0；
      仍保留 beta/t/r2/n_years 供诊断展示。
    """
    zs, ys = [], []
    for s in range(2021, T - 1):
        Z = _macro_Z(macro, str(s))
        if Z is None:
            continue
        ar_by, _ = _aligned_year_totals(labels, str(s))
        _, wo_by = _aligned_year_totals(labels, str(s + 1))
        common = set(ar_by) & set(wo_by)
        if not common:
            continue
        ar = sum(ar_by[c] for c in common)
        wn = sum(wo_by[c] for c in common)
        if ar > 0 and pd.notna(wn):
            zs.append(Z)
            ys.append(float(wn) / float(ar))
    # 严格先验：归一化基准只用 s <= T-1 的已实现年度，绝不读取评估年度 T 的核销标签
    past = []
    for s in range(2021, T):
        ar_by, wo_by = _aligned_year_totals(labels, str(s))
        common = set(ar_by) & set(wo_by)
        ar = sum(ar_by[c] for c in common)
        wn = sum(wo_by[c] for c in common)
        if ar > 0 and common:
            past.append(wn / ar)
    ybar = sum(past) / len(past) if past else 1.0
    def _fallback(reason: str, **extra):
        out = {'beta': None, 't': None, 'r2': None, 'n_years': len(ys),
               'forward_factor': 1.0, 'reg_done': False, 'significant': False,
               'fallback_reason': reason}
        out.update(extra)
        return out

    if len(ys) < 3 or T not in {_year_int(k) for k in macro['period']}:
        return _fallback('insufficient_years')
    Z_T = _macro_Z(macro, str(T))
    if Z_T is None:
        return _fallback('missing_macro_current')
    fit = ols(ys, [[1.0, z] for z in zs], ['截距', '行业景气指数Z'])
    t_val = float(fit['t'][1]) if fit['t'][1] is not None else None
    beta = float(fit['beta'][1])
    r2 = float(fit['r2']) if fit['r2'] is not None else None
    n = int(fit['n'])
    df = n - 2
    if t_val is None or not math.isfinite(t_val) or not math.isfinite(beta) or df < 1:
        return _fallback('invalid_fit')
    t_crit = _t_critical_95(df)
    significant = abs(t_val) >= t_crit
    base = {'beta': beta, 't': t_val, 'r2': r2, 'n_years': n, 'reg_done': True,
            'significant': bool(significant), 't_critical': t_crit,
            'fallback_reason': None if significant else 'not_significant'}
    if not significant:
        return {**base, 'forward_factor': 1.0}
    yhat = fit['beta'][0] + fit['beta'][1] * Z_T
    factor = min(2.0, max(0.5, yhat / ybar)) if ybar > 0 else 1.0
    if not math.isfinite(factor):
        factor = 1.0
        base['fallback_reason'] = 'invalid_factor'
        base['significant'] = False
    return {**base, 'forward_factor': float(factor)}


def _compact_b(r: dict) -> dict:
    keys = ['code', 'name', 'year', 'mode', 'ar_total', 'm', 'h', 'm0_rate', 'm1_rate',
            'forward_factor', 'forward_significant', 'forward_fallback', 'beta', 't', 'r2', 'n_years', 'hist_mean_rate']
    return {k: r.get(k) for k in keys}


def agent_b_compute(rows: pd.DataFrame, hist: pd.DataFrame, labels: pd.DataFrame, macro: pd.DataFrame) -> list[dict]:
    """Agent B：盲算 M0/M1（不读 answer_key）。

    历史迁徙率、前瞻因子与历史均值均按公司/年份/年度缓存，避免每行重算全量历史。
    """
    _, ind_pairs, firm_pairs = _hist_pair_index(hist)
    labels_by_key = {}
    for _, lr in labels.iterrows():
        labels_by_key.setdefault((str(lr['code']), str(lr['year'])), lr)
    ind_cache: dict[int, list[float]] = {}
    firm_cache: dict[tuple[str, int], list[float | None]] = {}
    ff_cache: dict[int, dict] = {}
    hist_mean_cache: dict[tuple[str, int], float | None] = {}

    def get_ind(T: int):
        if T not in ind_cache:
            ind_cache[T] = _industry_roll_rates_from(ind_pairs, T)
        return ind_cache[T]

    def get_firm(code: str, T: int):
        key = (str(code), T)
        if key not in firm_cache:
            firm_cache[key] = _firm_roll_rates_from(firm_pairs, code, T)
        return firm_cache[key]

    def get_ff(T: int):
        if T not in ff_cache:
            ff_cache[T] = _forward_factor(labels, macro, T)
        return ff_cache[T]

    def get_hist_mean(code: str, T: int):
        key = (str(code), T)
        if key not in hist_mean_cache:
            hs = []
            for y in range(2021, T + 1):
                lr = labels_by_key.get((str(code), str(y)))
                if lr is not None and pd.notna(lr['ar_total']) and lr['ar_total'] > 0 and pd.notna(lr['actual_writeoff']):
                    hs.append(float(lr['actual_writeoff']) / float(lr['ar_total']))
            hist_mean_cache[key] = sum(hs) / len(hs) if hs else None
        return hist_mean_cache[key]

    out = []
    for _, row in rows.iterrows():
        code = row['code']
        T = _year_int(row['year'])
        if T is None:
            continue
        ar = float(row['ar_total'])
        firm = get_firm(code, T)
        ind = get_ind(T)
        if _six_complete(row):
            m = [firm[j] if firm[j] is not None else ind[j] for j in range(5)]
            h = compute_loss_rates(m, 1.0)
            bals = [float(row[c]) for c in AGE_COLS]
            m0 = sum(b * x for b, x in zip(bals, h)) / ar
            mode = '六档迁徙'
        elif pd.notna(row.get('age_3py_merged')):
            # 四档简化：1年以内→1-2→2-3→3年以上（吸收档 100%）
            m = [firm[j] if firm[j] is not None else ind[j] for j in range(3)]
            h3 = 1.0
            h = [m[0] * m[1] * m[2], m[1] * m[2], m[2], h3]
            bals = [float(row['age_1y']), float(row['age_1_2y']), float(row['age_2_3y']), float(row['age_3py_merged'])]
            m0 = sum(b * x for b, x in zip(bals, h)) / ar
            mode = '四档简化迁徙'
        else:
            continue
        ff = get_ff(T)
        m1 = m0 * ff['forward_factor']
        hist_mean = get_hist_mean(code, T)
        out.append({
            'code': code, 'name': row.get('name', code), 'year': str(row['year']), 'mode': mode,
            'ar_total': ar,
            'm': [round(x, 6) for x in m], 'h': [round(x, 6) for x in h],
            'm0_rate': m0, 'm1_rate': m1, 'forward_factor': ff['forward_factor'],
            'forward_significant': bool(ff.get('significant', False)),
            'forward_fallback': ff.get('fallback_reason'),
            'beta': ff['beta'], 't': ff['t'], 'r2': ff['r2'], 'n_years': ff['n_years'],
            'hist_mean_rate': hist_mean,
        })
    return out


def _input_disclosures(rows: pd.DataFrame) -> dict:
    """C 阶段可用的兜底披露值：来自用户输入表自带的披露率/核销额列（A/B 阶段不读）。"""
    out = {}
    if rows is None or not len(rows):
        return out
    for key in ('disclosed_comp_rate', 'actual_writeoff'):
        if key in rows.columns:
            rows[key] = pd.to_numeric(rows[key], errors='coerce')
    for _, row in rows.iterrows():
        d = {}
        if 'disclosed_comp_rate' in rows.columns and pd.notna(row['disclosed_comp_rate']):
            d['disc'] = float(row['disclosed_comp_rate'])
        if 'actual_writeoff' in rows.columns and pd.notna(row['actual_writeoff']):
            d['wo'] = float(row['actual_writeoff'])
        if d:
            out[(str(row.get('code')), str(row.get('year')))] = d
    return out


def agent_c_judge(results: list[dict], answer_key: pd.DataFrame, fallback: dict | None = None,
                 prefer_input: bool = False) -> list[dict]:
    """Agent C：此时才读判分参考数据，逐条判卷 + 行业均值基准（留一法，剔除本公司自身披露值）。

    默认优先使用判分参考数据（35 家预置样本），未收录时用输入表自带披露值；
    prefer_input=True（证据工作区）时优先使用用户确认/输入提供的披露值，
    disclosed_source 仍为 'input'，其余字段与默认口径一致。
    """
    ak_by_key = {}
    year_vals: dict[str, list[tuple[str, float]]] = {}
    for _, ak_row in answer_key.iterrows():
        key = (str(ak_row.get('code')), str(ak_row.get('year')))
        ak_by_key.setdefault(key, ak_row)
        if pd.notna(ak_row.get('disclosed_comp_rate')):
            year_vals.setdefault(str(ak_row.get('year')), []).append(
                (str(ak_row.get('code')), float(ak_row['disclosed_comp_rate'])))

    def industry_avg_loo(year: str, code: str) -> float | None:
        """同年行业披露均值（留一法：剔除被预测公司自身披露值，避免答案进基准）。"""
        vals = [v for c, v in year_vals.get(year, []) if c != code]
        return sum(vals) / len(vals) if vals else None

    out = []
    for r in results:
        ak = ak_by_key.get((str(r['code']), str(r['year'])))
        disc = None
        wo = None
        page = None
        if ak is not None:
            if pd.notna(ak.get('disclosed_comp_rate')):
                disc = float(ak['disclosed_comp_rate'])
            if pd.notna(ak.get('actual_writeoff')):
                wo = float(ak['actual_writeoff'])
            if pd.notna(ak.get('prov_page')):
                try:
                    page = int(float(ak['prov_page']))
                except Exception:
                    page = None
        src = 'answer_key' if disc is not None else None
        fb = (fallback or {}).get((r['code'], str(r['year']))) or {}
        if prefer_input and fb.get('disc') is not None:
            disc = fb['disc']
            src = 'input'
        elif disc is None and fb.get('disc') is not None:
            disc = fb['disc']
            src = 'input'
        if fb.get('wo') is not None and (prefer_input or wo is None):
            wo = fb['wo']
        ind_avg = industry_avg_loo(str(r['year']), str(r['code']))
        r2 = dict(r)
        r2.update({
            'disclosed_rate': disc,
            'disclosed_source': src,
            'disclosed_page': page,
            'actual_writeoff': wo,
            'industry_avg_rate': ind_avg,
            'diff_m0_vs_disclosed_pp': (r['m0_rate'] - disc) * 100 if disc is not None else None,
            'diff_m1_vs_disclosed_pp': (r['m1_rate'] - disc) * 100 if disc is not None else None,
            'diff_histmean_vs_disclosed_pp': (r['hist_mean_rate'] - disc) * 100 if (disc is not None and r['hist_mean_rate'] is not None) else None,
            'diff_m0_vs_histmean_pp': (r['m0_rate'] - r['hist_mean_rate']) * 100 if r['hist_mean_rate'] is not None else None,
            'diff_m0_vs_industry_pp': (r['m0_rate'] - ind_avg) * 100 if ind_avg is not None else None,
        })
        out.append(r2)
    return out


def run_pipeline(input_path, out_dir: str | Path | None = None, base: Path = BASE,
                 progress: Callable[[dict], None] | None = None,
                 prepared_df: pd.DataFrame | None = None, meta: dict | None = None,
                 prefer_input: bool = False) -> dict:
    """完整 A→B→C 流程。返回 dict（含 results、errors、outputs 路径）。

    input_path 可以是文件路径，也可以是已经过智能识表/字段映射的 DataFrame。
    progress 是可选回调（事件 dict），用于前端实时展示节点状态；任何回调异常不会影响计算。
    """
    base = Path(base)
    out_dir = Path(out_dir) if out_dir else base / 'outputs'
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')

    def emit(stage: str, status: str, **payload):
        if progress is None:
            return
        try:
            progress({'stage': stage, 'status': status, **payload})
        except Exception:
            pass

    df = _normalize_df(prepared_df) if prepared_df is not None else load_input(input_path)
    emit('A', 'running', message=f'读取到 {len(df)} 行输入，开始结构校验与账龄勾稽')
    rows, errors = agent_a_validate(df)
    emit('A', 'done', n_input=len(df), n_valid=len(rows), errors=errors,
         columns=[str(c) for c in df.columns if str(c) != '_src_row'],
         message=f'校验通过 {len(rows)} / {len(df)} 行，拦截 {len(errors)} 行')

    hist = load_history(base)
    # 合并用户拖入的账龄到历史库（同公司同年以用户输入为准）
    if len(rows):
        h2 = hist.copy()
        hist_keys = list(zip(h2['code'].astype(str), h2['year'].astype(str)))
        key_to_idxs: dict[tuple[str, str], list[int]] = {}
        for i, key in enumerate(hist_keys):
            key_to_idxs.setdefault(key, []).append(i)
        upd_cols = [c for c in ['ar_total'] + AGE_COLS + ['age_3py_merged'] if c in h2.columns]
        new_records: list[dict] = []
        new_idx: dict[tuple[str, str], int] = {}
        for _, r in rows.iterrows():
            key = (str(r['code']), str(r['year']))
            if key in key_to_idxs:
                for idx in key_to_idxs[key]:
                    for c in upd_cols:
                        if c in r.index:
                            h2.loc[idx, c] = r[c]
            elif key in new_idx:
                rec = new_records[new_idx[key]]
                for c in ['name'] + upd_cols:
                    if c in r.index:
                        rec[c] = r.get(c)
            else:
                rec = {c: r.get(c) for c in ['code', 'name', 'year', 'ar_total'] + AGE_COLS + ['age_3py_merged']}
                rec['year'] = str(r['year'])
                new_idx[key] = len(new_records)
                new_records.append(rec)
        if new_records:
            h2 = pd.concat([h2, pd.DataFrame(new_records)], ignore_index=True)
        hist_use = h2
    else:
        hist_use = hist

    labels = load_labels(base)
    macro = load_macro(base)
    emit('B', 'running', message=f'载入历史账龄库 {len(hist)} 条、核销标签 {len(labels)} 条、宏观时序 {len(macro)} 期')
    b = agent_b_compute(rows, hist_use, labels, macro) if len(rows) else []
    emit('B', 'done', results=[_compact_b(r) for r in b],
         message=f'完成 {len(b)} 家公司-期的迁徙率盲算与前瞻因子回归')

    emit('C', 'running', message='盲算结果已锁定，开始读取判分参考数据并逐条复核')
    c = agent_c_judge(b, load_answer_key(base), _input_disclosures(rows), prefer_input=prefer_input)
    emit('C', 'done', results=c,
         message=f'判卷完成：匹配披露值 {sum(1 for r in c if r.get("disclosed_rate") is not None)} / {len(c)} 条')

    emit('reports', 'running', message='正在生成 Excel / Word / PPT / Markdown 交付物与复核工单')
    try:
        from .report_gen import generate_reports
    except ImportError:
        from report_gen import generate_reports  # type: ignore
    outputs = generate_reports(c, errors, out_dir, ts, evidence=(meta or {}).get('evidence'))
    emit('reports', 'done', outputs={k: str(v) if v else None for k, v in outputs.items()},
         message='交付物已生成')

    result = {'timestamp': ts, 'n_input': len(df), 'n_valid': len(rows), 'errors': errors,
              'results': c, 'outputs': outputs}
    if meta:
        result['meta'] = meta
    return result


if __name__ == '__main__':
    import argparse
    import json
    ap = argparse.ArgumentParser()
    ap.add_argument('input', help='Excel/CSV 输入文件')
    ap.add_argument('--out', default=None)
    a = ap.parse_args()
    res = run_pipeline(a.input, a.out)
    print(json.dumps({'n_input': res['n_input'], 'n_valid': res['n_valid'], 'errors': res['errors'],
                      'outputs': res['outputs']}, ensure_ascii=False, indent=2, default=str))
    for r in res['results']:
        print(f"{r['name']} {r['year']}: M0={r['m0_rate']*100:.2f}% M1={r['m1_rate']*100:.2f}% 公司披露={r['disclosed_rate']*100 if r['disclosed_rate'] is not None else float('nan'):.2f}% 差={r['diff_m0_vs_disclosed_pp']:+.2f}pp 历史均值={r['hist_mean_rate']*100 if r['hist_mean_rate'] is not None else float('nan'):.2f}%")

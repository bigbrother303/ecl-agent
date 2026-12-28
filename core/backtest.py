"""盲算回测实验室：用项目自带 35 家公司历史样本做滚动年度对比。

注意：这里计算的是当前实现（含前瞻因子显著性门槛）的回测，不与旧研究里未加门槛的
历史回测数字混用；结果会明确标注口径与回退情况。
"""
from __future__ import annotations

import math
from datetime import datetime
from pathlib import Path

import pandas as pd

from . import pipeline

DEFAULT_START = 2022
DEFAULT_END = 2025


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 1e-18 or vy <= 1e-18:
        return None
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return cov / math.sqrt(vx * vy)


def _mean(vals: list[float]) -> float | None:
    return sum(vals) / len(vals) if vals else None


def _round(v, n=4):
    if v is None:
        return None
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return round(float(v), n)


def run_backtest(base: Path = pipeline.BASE, start_year: int = DEFAULT_START,
                 end_year: int = DEFAULT_END) -> dict:
    base = Path(base)
    hist = pipeline.load_history(base)
    labels = pipeline.load_labels(base)
    macro = pipeline.load_macro(base)
    answer = pipeline.load_answer_key(base)

    numeric = hist[hist['year'].astype(str).str.fullmatch(r'\d{4}')].copy()
    numeric['year'] = numeric['year'].astype(str)
    rows = numeric[numeric['year'].astype(int).between(int(start_year), int(end_year))].copy()
    # 只保留有账龄字段的行；agent_b_compute 会再校验口径
    b = pipeline.agent_b_compute(rows, hist, labels, macro)
    c = pipeline.agent_c_judge(b, answer, None)

    cases = []
    for r in c:
        cases.append({
            'code': r.get('code'), 'name': r.get('name'), 'year': r.get('year'), 'mode': r.get('mode'),
            'ar_total': _round(r.get('ar_total'), 2),
            'm0_rate': _round(r.get('m0_rate'), 6), 'm1_rate': _round(r.get('m1_rate'), 6),
            'disclosed_rate': _round(r.get('disclosed_rate'), 6),
            'hist_mean_rate': _round(r.get('hist_mean_rate'), 6),
            'industry_avg_rate': _round(r.get('industry_avg_rate'), 6),
            'diff_m0_vs_disclosed_pp': _round(r.get('diff_m0_vs_disclosed_pp'), 4),
            'diff_m1_vs_disclosed_pp': _round(r.get('diff_m1_vs_disclosed_pp'), 4),
            'diff_histmean_vs_disclosed_pp': _round(r.get('diff_histmean_vs_disclosed_pp'), 4),
            'diff_m0_vs_industry_pp': _round(r.get('diff_m0_vs_industry_pp'), 4),
            'forward_factor': _round(r.get('forward_factor'), 6),
            'forward_significant': bool(r.get('forward_significant', False)),
            'forward_fallback': r.get('forward_fallback'),
            'beta': _round(r.get('beta'), 6), 't': _round(r.get('t'), 4), 'r2': _round(r.get('r2'), 4),
            'n_years': r.get('n_years'),
            'disclosed_source': r.get('disclosed_source'),
        })

    matched = [x for x in cases if x['disclosed_rate'] is not None]
    m0_mae = _mean([abs(x['diff_m0_vs_disclosed_pp']) for x in matched if x['diff_m0_vs_disclosed_pp'] is not None])
    m1_mae = _mean([abs(x['diff_m1_vs_disclosed_pp']) for x in matched if x['diff_m1_vs_disclosed_pp'] is not None])
    hist_mae = _mean([abs(x['diff_histmean_vs_disclosed_pp']) for x in matched if x['diff_histmean_vs_disclosed_pp'] is not None])
    ind_mae = _mean([abs(x['diff_m0_vs_industry_pp']) for x in matched if x['diff_m0_vs_industry_pp'] is not None])
    corr_m0 = _pearson([x['m0_rate'] for x in matched if x['m0_rate'] is not None and x['disclosed_rate'] is not None],
                       [x['disclosed_rate'] for x in matched if x['m0_rate'] is not None and x['disclosed_rate'] is not None])
    corr_m1 = _pearson([x['m1_rate'] for x in matched if x['m1_rate'] is not None and x['disclosed_rate'] is not None],
                       [x['disclosed_rate'] for x in matched if x['m1_rate'] is not None and x['disclosed_rate'] is not None])
    corr_hist = _pearson([x['hist_mean_rate'] for x in matched if x['hist_mean_rate'] is not None and x['disclosed_rate'] is not None],
                         [x['disclosed_rate'] for x in matched if x['hist_mean_rate'] is not None and x['disclosed_rate'] is not None])

    by_year = []
    for y in sorted({x['year'] for x in cases}):
        ys = [x for x in cases if x['year'] == y]
        ys_m = [x for x in ys if x['disclosed_rate'] is not None]
        by_year.append({
            'year': y, 'n': len(ys), 'matched': len(ys_m),
            'mae_m0': _round(_mean([abs(x['diff_m0_vs_disclosed_pp']) for x in ys_m if x['diff_m0_vs_disclosed_pp'] is not None]), 4),
            'mae_m1': _round(_mean([abs(x['diff_m1_vs_disclosed_pp']) for x in ys_m if x['diff_m1_vs_disclosed_pp'] is not None]), 4),
            'mae_hist': _round(_mean([abs(x['diff_histmean_vs_disclosed_pp']) for x in ys_m if x['diff_histmean_vs_disclosed_pp'] is not None]), 4),
            'mae_industry': _round(_mean([abs(x['diff_m0_vs_industry_pp']) for x in ys_m if x['diff_m0_vs_industry_pp'] is not None]), 4),
            'corr_m0_disclosed': _round(_pearson(
                [x['m0_rate'] for x in ys_m if x['m0_rate'] is not None],
                [x['disclosed_rate'] for x in ys_m if x['m0_rate'] is not None]), 4),
        })

    sig = [x for x in cases if x['forward_significant']]
    fallback_counts: dict[str, int] = {}
    for x in cases:
        if not x['forward_significant']:
            key = x.get('forward_fallback') or 'unknown'
            fallback_counts[key] = fallback_counts.get(key, 0) + 1
    improvement = ((hist_mae - m0_mae) / hist_mae * 100.0) if (hist_mae and hist_mae > 0 and m0_mae is not None) else None

    return {
        'timestamp': datetime.now().strftime('%Y%m%d_%H%M%S'),
        'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'config': {
            'start_year': int(start_year), 'end_year': int(end_year),
            'input_rows': int(len(rows)), 'result_rows': int(len(cases)), 'matched_disclosed': int(len(matched)),
            'forward_factor': '年度样本<3、缺当期宏观或 |t| 未过双侧5%临界值时回退1.0',
        },
        'summary': {
            'n': len(cases), 'matched': len(matched),
            'mae_m0_pp': _round(m0_mae, 4), 'mae_m1_pp': _round(m1_mae, 4),
            'mae_hist_pp': _round(hist_mae, 4), 'mae_industry_pp': _round(ind_mae, 4),
            'mae_improvement_vs_hist_pct': _round(improvement, 2),
            'corr_m0_disclosed': _round(corr_m0, 4), 'corr_m1_disclosed': _round(corr_m1, 4),
            'corr_hist_disclosed': _round(corr_hist, 4),
            'n_significant_years': len(sig), 'n_fallback_years': len(cases) - len(sig),
            'fallback_counts': fallback_counts,
        },
        'by_year': by_year,
        'cases': cases,
        'methodology': [
            '样本来自 data/历史账龄库.csv 的 35 家公司数字年份行（2022–2025），滚动使用 <=T 的历史数据计算迁徙率与前瞻因子。',
            '对照值来自 data/判分参考_公司披露值.csv（公开年报自披露综合计提率）；MAE 单位为百分点(pp)。',
            '前瞻因子已启用显著性门槛：年度样本<3、缺少当期宏观数据或斜率 |t| 未超过双侧 5% 临界值时回退 1.0（M1=M0）。',
            '行业均值列衡量 M0 与同年披露均值的差异，是基准不是预测模型；历史均值与 M0 的对比才是增量信息对照。',
            '这是当前产品口径的回测；历史研究文档里的 MAE −21.7% 来自未加显著性门槛的旧前瞻因子口径，不应混用。',
        ],
    }

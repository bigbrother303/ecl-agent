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


SHRINK_K = 2.0
HUBER_DELTA = 1.345


def _shrunk_predictions(rows: pd.DataFrame, hist: pd.DataFrame) -> dict[tuple[str, str], float]:
    """公司迁徙率向行业档位中位数收缩（权重 n/(n+2)）后的 M0。"""
    _, ind_pairs, firm_pairs = pipeline._hist_pair_index(hist)
    ind_cache: dict[int, list[float]] = {}

    def get_ind(T):
        if T not in ind_cache:
            ind_cache[T] = pipeline._industry_roll_rates_from(ind_pairs, T)
        return ind_cache[T]

    out = {}
    for _, row in rows.iterrows():
        code = str(row.get('code'))
        T = pipeline._year_int(row.get('year'))
        if T is None:
            continue
        ar = float(row.get('ar_total') or 0)
        if ar <= 0:
            continue
        ind = get_ind(T)
        per_j = [[] for _ in range(5)]
        for y, rates in firm_pairs.get(code, []):
            if y >= T:
                continue
            for j, v in enumerate(rates):
                if v is not None:
                    per_j[j].append(v)
        m = []
        for j in range(5):
            firm_v = pipeline.median(per_j[j]) if per_j[j] else None
            if firm_v is None:
                m.append(ind[j])
            else:
                cnt = len(per_j[j])
                w = cnt / (cnt + SHRINK_K)
                m.append(w * firm_v + (1.0 - w) * ind[j])
        if pipeline._six_complete(row):
            h = pipeline.compute_loss_rates(m, 1.0)
            bals = [float(row[c]) for c in pipeline.AGE_COLS]
            m0 = sum(b * x for b, x in zip(bals, h)) / ar
        elif pd.notna(row.get('age_3py_merged')):
            m3 = m[:3]
            h = [m3[0] * m3[1] * m3[2], m3[1] * m3[2], m3[2], 1.0]
            bals = [float(row['age_1y']), float(row['age_1_2y']), float(row['age_2_3y']), float(row['age_3py_merged'])]
            m0 = sum(b * x for b, x in zip(bals, h)) / ar
        else:
            continue
        out[(code, str(row['year']))] = m0
    return out


def _huber_forward_factor(labels: pd.DataFrame, macro: pd.DataFrame, T: int) -> dict:
    """稳健回归（Huber IRLS, delta=1.345）估计的前瞻因子（实验对照，不设显著性门槛）。

    与 `pipeline._forward_factor` 保持一致：训练对 s+1 <= T-1，归一化基准 ybar 只用 s <= T-1。
    """
    zs, ys = [], []
    for s in range(2021, T - 1):
        Z = pipeline._macro_Z(macro, str(s))
        if Z is None:
            continue
        ar_by, _ = pipeline._aligned_year_totals(labels, str(s))
        _, wo_by = pipeline._aligned_year_totals(labels, str(s + 1))
        common = set(ar_by) & set(wo_by)
        if not common:
            continue
        ar = sum(ar_by[c] for c in common)
        wn = sum(wo_by[c] for c in common)
        if ar > 0 and pd.notna(wn):
            zs.append(Z)
            ys.append(float(wn) / float(ar))
    # 严格先验：归一化基准只用 s <= T-1 已实现年度，不读评估年度 T 的核销标签
    past = []
    for s in range(2021, T):
        ar_by, wo_by = pipeline._aligned_year_totals(labels, str(s))
        common = set(ar_by) & set(wo_by)
        ar = sum(ar_by[c] for c in common)
        wn = sum(wo_by[c] for c in common)
        if ar > 0 and common:
            past.append(wn / ar)
    ybar = sum(past) / len(past) if past else 1.0
    Z_T = pipeline._macro_Z(macro, str(T))
    if len(ys) < 3 or Z_T is None:
        return {'robust_beta': None, 'robust_factor': 1.0}
    fit = pipeline.ols(ys, [[1.0, z] for z in zs], ['截距', 'Z'])
    beta = [float(x) for x in fit['beta']]
    for _ in range(30):
        res = [ys[i] - (beta[0] + beta[1] * zs[i]) for i in range(len(ys))]
        abs_res = [abs(x) for x in res]
        scale = pipeline.median(abs_res)
        if not scale or scale <= 1e-12:
            break
        scale = scale / 0.6745
        ws = []
        for r in abs_res:
            if r <= HUBER_DELTA * scale:
                ws.append(1.0)
            else:
                ws.append(HUBER_DELTA * scale / r)
        S0 = sum(ws)
        S1 = sum(w * z for w, z in zip(ws, zs))
        S2 = sum(w * z * z for w, z in zip(ws, zs))
        T0 = sum(w * y for w, y in zip(ws, ys))
        T1 = sum(w * z * y for w, z, y in zip(ws, zs, ys))
        det = S0 * S2 - S1 * S1
        if abs(det) < 1e-18:
            break
        nb0 = (T0 * S2 - S1 * T1) / det
        nb1 = (S0 * T1 - S1 * T0) / det
        if abs(nb0 - beta[0]) < 1e-12 and abs(nb1 - beta[1]) < 1e-12:
            beta = [nb0, nb1]
            break
        beta = [nb0, nb1]
    yhat = beta[0] + beta[1] * Z_T
    factor = min(2.0, max(0.5, yhat / ybar)) if ybar > 0 else 1.0
    if not math.isfinite(factor):
        factor = 1.0
    return {'robust_beta': beta[1], 'robust_factor': float(factor)}


def export_backtest(result: dict, out_dir: Path) -> dict:
    """导出回测为 Excel 与 Markdown，返回文件路径。"""
    out = Path(out_dir) / 'backtests'
    out.mkdir(parents=True, exist_ok=True)
    ts = result.get('timestamp') or 'latest'
    summary = result.get('summary') or {}
    by_year = pd.DataFrame(result.get('by_year') or [])
    cases = pd.DataFrame(result.get('cases') or [])
    summary_df = pd.DataFrame([{'指标': k, '值': v} for k, v in summary.items()])
    method_df = pd.DataFrame({'口径说明': result.get('methodology') or []})
    xlsx = out / f'ECL盲算回测_{ts}.xlsx'
    with pd.ExcelWriter(xlsx, engine='openpyxl') as xw:
        pd.DataFrame([result.get('config') or {}]).to_excel(xw, sheet_name='配置', index=False)
        summary_df.to_excel(xw, sheet_name='摘要', index=False)
        by_year.to_excel(xw, sheet_name='分年度', index=False)
        cases.to_excel(xw, sheet_name='个股明细', index=False)
        method_df.to_excel(xw, sheet_name='口径', index=False)
    md = out / f'ECL盲算回测_{ts}.md'
    lines = ['# ECL 盲算回测实验室结果', '',
             f"生成时间：{result.get('generated_at', '')}　范围：{result.get('config', {}).get('start_year')}–{result.get('config', {}).get('end_year')}",
             '', '## 摘要', '', '| 指标 | 值 |', '|---|---:|']
    for k, v in summary.items():
        lines.append(f'| {k} | {v} |')
    lines += ['', '## 分年度', '', '| 年份 | 样本 | 匹配 | M0 MAE | M1 MAE | 历史流量差(不可比) | 行业均值基准 MAE | 收缩M0 MAE | 稳健M1 MAE | 相关系数 |', '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    for _, r in by_year.iterrows():
        lines.append('| ' + ' | '.join(str(r.get(k, '—')) for k in [
            'year', 'n', 'matched', 'mae_m0', 'mae_m1', 'mae_hist', 'mae_industry',
            'mae_m0_shrunk', 'mae_robust_m1', 'corr_m0_disclosed']) + ' |')
    lines += ['', '## 口径说明', '']
    for m in result.get('methodology') or []:
        lines.append('- ' + str(m))
    md.write_text('\n'.join(lines), encoding='utf-8')
    return {'xlsx': str(xlsx), 'markdown': str(md)}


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
    shrunk_map = _shrunk_predictions(rows, hist)
    robust_cache = {}
    for r in c:
        T = pipeline._year_int(r.get('year'))
        if T not in robust_cache:
            robust_cache[T] = _huber_forward_factor(labels, macro, T)
        rf = robust_cache[T].get('robust_factor', 1.0)
        r['m0_shrunk_rate'] = shrunk_map.get((str(r.get('code')), str(r.get('year'))))
        r['diff_shrunk_vs_disclosed_pp'] = ((r['m0_shrunk_rate'] - r['disclosed_rate']) * 100
                                            if r.get('disclosed_rate') is not None and r.get('m0_shrunk_rate') is not None else None)
        r['robust_factor'] = rf
        r['robust_beta'] = robust_cache[T].get('robust_beta')
        r['robust_m1_rate'] = r['m0_rate'] * rf
        r['diff_robust_m1_vs_disclosed_pp'] = ((r['robust_m1_rate'] - r['disclosed_rate']) * 100
                                               if r.get('disclosed_rate') is not None else None)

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
            'diff_industry_avg_vs_disclosed_pp': (
                _round((r.get('industry_avg_rate') - r['disclosed_rate']) * 100, 4)
                if r.get('industry_avg_rate') is not None and r.get('disclosed_rate') is not None else None),
            'forward_factor': _round(r.get('forward_factor'), 6),
            'forward_significant': bool(r.get('forward_significant', False)),
            'forward_fallback': r.get('forward_fallback'),
            'beta': _round(r.get('beta'), 6), 't': _round(r.get('t'), 4), 'r2': _round(r.get('r2'), 4),
            'n_years': r.get('n_years'),
            'disclosed_source': r.get('disclosed_source'),
            'm0_shrunk_rate': _round(r.get('m0_shrunk_rate'), 6),
            'diff_shrunk_vs_disclosed_pp': _round(r.get('diff_shrunk_vs_disclosed_pp'), 4),
            'robust_factor': _round(r.get('robust_factor'), 6),
            'robust_beta': _round(r.get('robust_beta'), 6),
            'robust_m1_rate': _round(r.get('robust_m1_rate'), 6),
            'diff_robust_m1_vs_disclosed_pp': _round(r.get('diff_robust_m1_vs_disclosed_pp'), 4),
        })

    matched = [x for x in cases if x['disclosed_rate'] is not None]
    m0_mae = _mean([abs(x['diff_m0_vs_disclosed_pp']) for x in matched if x['diff_m0_vs_disclosed_pp'] is not None])
    m1_mae = _mean([abs(x['diff_m1_vs_disclosed_pp']) for x in matched if x['diff_m1_vs_disclosed_pp'] is not None])
    # 历史核销率（流量）与披露综合计提率（存量）口径不同，不计算可比较的 MAE
    hist_mae = None
    ind_mae = _mean([abs(x['diff_industry_avg_vs_disclosed_pp']) for x in matched
                     if x['diff_industry_avg_vs_disclosed_pp'] is not None])
    corr_m0 = _pearson([x['m0_rate'] for x in matched if x['m0_rate'] is not None and x['disclosed_rate'] is not None],
                       [x['disclosed_rate'] for x in matched if x['m0_rate'] is not None and x['disclosed_rate'] is not None])
    corr_m1 = _pearson([x['m1_rate'] for x in matched if x['m1_rate'] is not None and x['disclosed_rate'] is not None],
                       [x['disclosed_rate'] for x in matched if x['m1_rate'] is not None and x['disclosed_rate'] is not None])
    corr_hist = _pearson([x['hist_mean_rate'] for x in matched if x['hist_mean_rate'] is not None and x['disclosed_rate'] is not None],
                         [x['disclosed_rate'] for x in matched if x['hist_mean_rate'] is not None and x['disclosed_rate'] is not None])
    sh_mae = _mean([abs(x['diff_shrunk_vs_disclosed_pp']) for x in matched if x['diff_shrunk_vs_disclosed_pp'] is not None])
    rob_mae = _mean([abs(x['diff_robust_m1_vs_disclosed_pp']) for x in matched if x['diff_robust_m1_vs_disclosed_pp'] is not None])
    corr_sh = _pearson([x['m0_shrunk_rate'] for x in matched if x['m0_shrunk_rate'] is not None],
                       [x['disclosed_rate'] for x in matched if x['m0_shrunk_rate'] is not None])
    corr_rob = _pearson([x['robust_m1_rate'] for x in matched if x['robust_m1_rate'] is not None],
                        [x['disclosed_rate'] for x in matched if x['robust_m1_rate'] is not None])

    by_year = []
    for y in sorted({x['year'] for x in cases}):
        ys = [x for x in cases if x['year'] == y]
        ys_m = [x for x in ys if x['disclosed_rate'] is not None]
        by_year.append({
            'year': y, 'n': len(ys), 'matched': len(ys_m),
            'mae_m0': _round(_mean([abs(x['diff_m0_vs_disclosed_pp']) for x in ys_m if x['diff_m0_vs_disclosed_pp'] is not None]), 4),
            'mae_m1': _round(_mean([abs(x['diff_m1_vs_disclosed_pp']) for x in ys_m if x['diff_m1_vs_disclosed_pp'] is not None]), 4),
            'mae_hist': None,
            'mae_industry': _round(_mean([abs(x['diff_industry_avg_vs_disclosed_pp']) for x in ys_m
                                          if x['diff_industry_avg_vs_disclosed_pp'] is not None]), 4),
            'mae_m0_shrunk': _round(_mean([abs(x['diff_shrunk_vs_disclosed_pp']) for x in ys_m if x['diff_shrunk_vs_disclosed_pp'] is not None]), 4),
            'mae_robust_m1': _round(_mean([abs(x['diff_robust_m1_vs_disclosed_pp']) for x in ys_m if x['diff_robust_m1_vs_disclosed_pp'] is not None]), 4),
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
    improvement = None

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
            'mae_m0_shrunk_pp': _round(sh_mae, 4), 'corr_m0_shrunk_disclosed': _round(corr_sh, 4),
            'mae_robust_m1_pp': _round(rob_mae, 4), 'corr_robust_m1_disclosed': _round(corr_rob, 4),
            'shrink_k': SHRINK_K, 'huber_delta': HUBER_DELTA,
            'n_significant_years': len(sig), 'n_fallback_years': len(cases) - len(sig),
            'fallback_counts': fallback_counts,
        },
        'by_year': by_year,
        'cases': cases,
        'methodology': [
            '样本来自 data/历史账龄库.csv 的 35 家公司数字年份行（2022–2025），滚动使用 <=T 的历史数据计算迁徙率与前瞻因子。',
            '对照值来自 data/判分参考_公司披露值.csv（公开年报自披露综合计提率）；MAE 单位为百分点(pp)。',
            '前瞻因子已启用显著性门槛：仅用先验训练对（s+1 ≤ T-1，排除评估年度 T 核销标签），归一化基准均值 ybar 也仅用 s ≤ T-1 已实现年度，并按公司代码对齐分子分母；有效年度对<3、缺少当期宏观数据或斜率 |t| 未超过双侧 5% 临界值时回退 1.0（M1=M0）。',
            '行业均值基准 MAE = |同年行业披露均值 - 公司披露率|，行业均值采用留一法（剔除被预测公司自身披露值），避免答案进入基准；M0 vs 行业均值列为 |M0 - 行业均值|，含义不同。',
            '历史均值/历史核销率为当年实际核销/应收（流量口径），与公司披露综合计提率（存量口径）不可直接相减，故不输出历史均值基准 MAE 或“优于历史基准”结论，仅保留原始参考字段。',
            '这是当前代码口径的可复现实测结果；未随仓库附脚本的旧研究数字不引用、不混用。',
            '替代模型一：公司迁徙率向行业档位中位数收缩，权重 w=n/(n+2)（n 为公司可用相邻年度对数）；M0_shrunk 再按原损失率公式计算。',
            '替代模型二：前瞻因子用 Huber IRLS 稳健回归（delta=1.345）估计，实验性地应用到 M0 得稳健 M1；稳健因子不设显著性门槛，仅用于方法对比，不替代默认生产口径。',
        ],
    }

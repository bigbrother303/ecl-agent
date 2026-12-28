#!/usr/bin/env python3
"""生成交付物：Excel 对比底稿、Word 报告、PPT 汇报、Markdown 摘要、复核工单。"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import pandas as pd

THRESHOLD_PP = 3.0  # 盲算与公司披露差异超过 3 个百分点触发复核工单


def _fmt_row(r: dict) -> dict:
    pct = lambda v: round(v * 100, 2) if isinstance(v, (int, float)) else None
    return {
        '股票代码': r['code'], '公司': r['name'], '年份': r['year'], '口径': r['mode'],
        '应收账款(千元)': round(r['ar_total'], 2),
        '盲算M0(%)': pct(r['m0_rate']),
        '盲算M1前瞻(%)': pct(r['m1_rate']),
        '前瞻因子': round(r['forward_factor'], 3),
        '公司自披露(%)': pct(r['disclosed_rate']),
        'M0与披露差(pp)': round(r['diff_m0_vs_disclosed_pp'], 2) if r['diff_m0_vs_disclosed_pp'] is not None else None,
        '历史均值基准(%)': pct(r['hist_mean_rate']),
        '历史均值与披露差(pp)': round(r['diff_histmean_vs_disclosed_pp'], 2) if r['diff_histmean_vs_disclosed_pp'] is not None else None,
        '行业平均(%)': pct(r['industry_avg_rate']),
        'M0与行业平均差(pp)': round(r['diff_m0_vs_industry_pp'], 2) if r['diff_m0_vs_industry_pp'] is not None else None,
        '次年实际核销(千元)': r['actual_writeoff'],
        '披露出处页码': r['disclosed_page'],
    }


def generate_reports(results: list[dict], errors: list[dict], out_dir: Path, ts: str) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame([_fmt_row(r) for r in results]) if results else pd.DataFrame()

    # 复核工单
    orders = []
    for r in results:
        d = r.get('diff_m0_vs_disclosed_pp')
        if d is not None and abs(d) > THRESHOLD_PP:
            orders.append({
                '股票代码': r['code'], '公司': r['name'], '年份': r['year'],
                '问题': f"盲算M0 {r['m0_rate']*100:.2f}% 与公司披露 {r['disclosed_rate']*100:.2f}% 相差 {d:+.2f}pp（超过 {THRESHOLD_PP}pp 阈值）",
                '建议': '核对年报坏账准备附注、单项计提与账龄重分类；由财务复核人确认后回写',
                '状态': '待复核（模拟工单）',
            })
    for e in errors:
        orders.append({'股票代码': e.get('code'), '公司': e.get('name') or '', '年份': e.get('year'),
                       '问题': f"输入校验失败：{e.get('error')}", '建议': '修正输入 Excel 后重跑', '状态': '待复核（模拟工单）'})
    orders_df = pd.DataFrame(orders) if orders else pd.DataFrame(columns=['股票代码', '公司', '年份', '问题', '建议', '状态'])

    xlsx_path = out_dir / f'ECL对比结果_{ts}.xlsx'
    with pd.ExcelWriter(xlsx_path, engine='openpyxl') as xw:
        df.to_excel(xw, sheet_name='对比结果', index=False)
        orders_df.to_excel(xw, sheet_name='复核工单(模拟)', index=False)
        info = pd.DataFrame([
            ['生成时间', datetime.now().strftime('%Y-%m-%d %H:%M:%S')],
            ['输入公司-期数', len(results)],
            ['输入校验失败', len(errors)],
            ['M0口径', '账龄迁徙率法（不看公司披露）'],
            ['M1口径', 'M0 × OLS前瞻因子（样本不足3年自动回退1.0）'],
            ['历史均值基准', '公司截至当年末的历史平均实际核销率'],
            ['行业平均基准', '同年全样本公司自披露综合计提率均值（仅C阶段使用）'],
            ['真实答案', '公司年报自披露坏账准备/综合计提率'],
        ], columns=['项目', '说明'])
        info.to_excel(xw, sheet_name='说明', index=False)
    # 列宽美化
    try:
        from openpyxl import load_workbook
        wb = load_workbook(xlsx_path)
        for ws in wb.worksheets:
            for col in ws.columns:
                maxlen = max(len(str(c.value)) for c in col if c.value is not None) if col else 10
                ws.column_dimensions[col[0].column_letter].width = min(40, max(10, maxlen + 2))
        wb.save(xlsx_path)
    except Exception:
        pass

    # Markdown
    md_path = out_dir / f'ECL对比摘要_{ts}.md'
    lines = ['# 工程机械行业应收账款 ECL 自动化计量 · 对比结果', '',
             f'生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}　|　有效样本：{len(results)} 个公司-期　|　校验失败：{len(errors)}', '']
    if len(df):
        lines.append('## 一、模型 vs 平均值 vs 真实答案')
        lines.append('')
        lines.append('| 公司 | 年份 | 盲算M0 | 盲算M1前瞻 | 公司自披露 | M0−披露(pp) | 历史均值基准 | 行业平均 | 次年实际核销(千元) |')
        lines.append('|---|---|---:|---:|---:|---:|---:|---:|---:|')
        for r in results:
            p = lambda v: f'{v*100:.2f}%' if isinstance(v, (int, float)) else '—'
            diff = r.get('diff_m0_vs_disclosed_pp')
            diff_txt = f'{diff:+.2f}' if isinstance(diff, (int, float)) else '—'
            lines.append(f"| {r['name']} | {r['year']} | {p(r['m0_rate'])} | {p(r['m1_rate'])} | {p(r['disclosed_rate'])} | "
                         f"{diff_txt} | {p(r['hist_mean_rate'])} | {p(r['industry_avg_rate'])} | "
                         f"{r['actual_writeoff'] if r['actual_writeoff'] is not None else '—'} |")
        lines.append('')
        lines.append('> 说明：盲算 M0 只看账龄迁徙率（不看公司披露）；M1 为叠加 OLS 前瞻因子的版本；'
                     '「历史均值基准」= 公司过去几年平均实际核销率；「行业平均」= 同年全样本公司披露计提率均值。')
    if len(orders_df):
        lines += ['', '## 二、复核工单（模拟）', '']
        for _, o in orders_df.iterrows():
            lines.append(f"- {o['公司']} {o['年份']}：{o['问题']} → {o['建议']}（{o['状态']}）")
    if errors:
        lines += ['', '## 三、输入校验错误', '']
        for e in errors:
            lines.append(f"- 第 {e.get('row')} 行 {e.get('code')} {e.get('year')}：{e.get('error')}")
    lines += ['', '## 口径提醒', '',
              '1. 综合计提率是「整批欠条全周期预计损失」的存量口径，次年实际核销是「单年真销掉」的流量口径，二者不可直接相减判胜负。',
              '2. 本流程 Agent A/B 不读取公司披露答案；仅 Agent C 判卷阶段读取答案。',
              '3. 前瞻 OLS 样本年度点少时统计不显著，自动回退为因子 1.0。']
    md_path.write_text('\n'.join(lines), encoding='utf-8')

    # Word
    docx_path = out_dir / f'ECL对比报告_{ts}.docx'
    try:
        from docx import Document
        doc = Document()
        doc.add_heading('工程机械行业应收账款 ECL 自动化计量报告', level=0)
        doc.add_paragraph(f'生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}　有效样本：{len(results)} 个公司-期')
        doc.add_heading('一、模型 vs 平均值 vs 真实答案', level=1)
        if len(df):
            t = doc.add_table(rows=1, cols=6)
            t.style = 'Table Grid'
            hdr = ['公司', '年份', '盲算M0', '公司自披露', 'M0−披露(pp)', '历史均值基准']
            for i, h in enumerate(hdr):
                t.rows[0].cells[i].text = h
            for r in results:
                cells = t.add_row().cells
                p = lambda v: f'{v*100:.2f}%' if isinstance(v, (int, float)) else '—'
                cells[0].text = str(r['name']); cells[1].text = str(r['year'])
                cells[2].text = p(r['m0_rate']); cells[3].text = p(r['disclosed_rate'])
                cells[4].text = f"{r['diff_m0_vs_disclosed_pp']:+.2f}" if r['diff_m0_vs_disclosed_pp'] is not None else '—'
                cells[5].text = p(r['hist_mean_rate'])
        doc.add_heading('二、复核工单（模拟）', level=1)
        if len(orders_df):
            for _, o in orders_df.iterrows():
                doc.add_paragraph(f"{o['公司']} {o['年份']}：{o['问题']} → {o['建议']}（{o['状态']}）", style='List Bullet')
        else:
            doc.add_paragraph('无超过阈值的异常项。')
        doc.add_heading('三、口径与方法说明', level=1)
        for s in ['盲算 M0：账龄迁徙率法，仅使用账龄余额与历史迁徙，不读取公司披露。',
                  '盲算 M1：M0 × OLS 前瞻因子；样本年度不足 3 个时自动回退为 1.0。',
                  '历史均值基准：公司截至评估年末的历史平均实际核销率。',
                  '行业平均基准：同年全样本公司自披露综合计提率的均值（仅判卷阶段使用）。',
                  '综合计提率（存量、全周期）与次年实际核销率（流量、单年）口径不同，不可直接相减。']:
            doc.add_paragraph(s, style='List Bullet')
        doc.save(docx_path)
    except Exception as e:
        docx_path = None

    # PPT
    pptx_path = out_dir / f'ECL汇报_{ts}.pptx'
    try:
        from pptx import Presentation
        from pptx.util import Inches, Pt
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[0])
        slide.shapes.title.text = '工程机械行业应收账款\nECL 自动化计量 Agent'
        slide.placeholders[1].text = f'三 Agent 盲算回测 · {datetime.now():%Y-%m-%d}'
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = '方法：三 Agent 分工'
        tf = slide.placeholders[1].text_frame
        for s in ['Agent A 信息读入：读取账龄表、校验单位与勾稽',
                  'Agent B 计量计算：迁徙率法算历史损失率 + OLS 前瞻系数（统计不显著自动回退）',
                  'Agent C 复核交付：盲算锁定后才读公司答案，对比自披露与历史均值，生成报告与复核工单']:
            tf.add_paragraph().text = s
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = '本次输入结果'
        tf = slide.placeholders[1].text_frame
        if len(df):
            for r in results[:6]:
                p = lambda v: f'{v*100:.2f}%' if isinstance(v, (int, float)) else '—'
                diff = r.get('diff_m0_vs_disclosed_pp')
                diff_txt = f"{diff:+.2f}pp" if isinstance(diff, (int, float)) else '—（未收录披露值）'
                tf.add_paragraph().text = f"{r['name']} {r['year']}：盲算 {p(r['m0_rate'])} / 公司 {p(r['disclosed_rate'])} / 差 {diff_txt}"
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = '局限与诚实结论'
        tf = slide.placeholders[1].text_frame
        for s in ['不宣称 AI 比公司财务更准；公开数据缺内部逐笔客户信息',
                  '前瞻 OLS 年度样本少，统计不显著时自动回退',
                  '综合计提率（存量）与次年核销（流量）口径不同，不可直接相减']:
            tf.add_paragraph().text = s
        prs.save(pptx_path)
    except Exception:
        pptx_path = None

    return {'excel': str(xlsx_path), 'markdown': str(md_path),
            'docx': str(docx_path) if docx_path else None,
            'pptx': str(pptx_path) if pptx_path else None}

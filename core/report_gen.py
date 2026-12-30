#!/usr/bin/env python3
"""生成交付物：Excel 对比底稿、Word 报告、PPT 汇报、Markdown 摘要、复核工单。"""
from __future__ import annotations

import os
import traceback
import zipfile
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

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
        '当年实际核销(千元)': r['actual_writeoff'],
        '披露值来源': ('判分参考' if r.get('disclosed_source') == 'answer_key' else '输入/证据提供' if r.get('disclosed_source') == 'input' else None),
        '披露出处页码': r['disclosed_page'],
    }


def _log_report_failure(out_dir: Path, kind: str, detail: str) -> None:
    """把报告生成异常写入与 server.log 同位置的日志，供界面警告引用。"""
    try:
        log_dir = Path(out_dir).resolve().parent / 'logs'
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / 'server.log', 'a', encoding='utf-8') as f:
            f.write(f'[{datetime.now():%Y-%m-%d %H:%M:%S}] {kind} 报告生成失败：\n{detail}\n')
    except Exception:
        pass


def _docx_text(text) -> str:
    s = str(text if text is not None else '')
    # 去掉 XML 1.0 不允许的控制字符
    s = ''.join(ch for ch in s if ch in '\t\n\r' or ord(ch) >= 0x20)
    return xml_escape(s)


def _docx_para(text, *, bold=False, size=None, before=0, after=80, indent=None) -> str:
    rpr = ''
    if bold or size:
        rpr = '<w:rPr>' + ('<w:b/>' if bold else '') + (f'<w:sz w:val="{size}"/>' if size else '') + '</w:rPr>'
    ppr = f'<w:pPr><w:spacing w:before="{before}" w:after="{after}"/>' + (f'<w:ind w:left="{indent}"/>' if indent else '') + '</w:pPr>'
    parts = []
    for i, line in enumerate(str(text if text is not None else '').split('\n')):
        if i:
            parts.append('<w:r><w:br/></w:r>')
        parts.append(f'<w:r>{rpr}<w:t xml:space="preserve">{_docx_text(line)}</w:t></w:r>')
    return f'<w:p>{ppr}{"".join(parts)}</w:p>'


def _docx_table(headers: list[str], rows: list[list], *, widths: list[int] | None = None) -> str:
    border = ('<w:tblBorders>' + ''.join(
        f'<w:{edge} w:val="single" w:sz="4" w:space="0" w:color="A6A6A6"/>'
        for edge in ('top', 'left', 'bottom', 'right', 'insideH', 'insideV')) + '</w:tblBorders>')
    grid = ''
    if widths:
        grid = '<w:tblGrid>' + ''.join(f'<w:gridCol w:w="{w}"/>' for w in widths) + '</w:tblGrid>'
    out = [f'<w:tbl><w:tblPr><w:tblW w:w="0" w:type="auto"/>{border}</w:tblPr>{grid}']
    def cell(text, bold=False, shade=None, width=None):
        tcpr = '<w:tcPr>' + (f'<w:tcW w:w="{width}" w:type="dxa"/>' if width else '') + (
            f'<w:shd w:val="clear" w:color="auto" w:fill="{shade}"/>' if shade else '') + '</w:tcPr>'
        return f'<w:tc>{tcpr}{_docx_para(text, bold=bold, size=18, after=20)}</w:tc>'
    out.append('<w:tr>' + ''.join(cell(h, bold=True, shade='D9EAF7', width=(widths[i] if widths else None))
                                 for i, h in enumerate(headers)) + '</w:tr>')
    for row in rows:
        out.append('<w:tr>' + ''.join(cell(v, width=(widths[i] if widths else None))
                                     for i, v in enumerate(row)) + '</w:tr>')
    out.append('</w:tbl>')
    return ''.join(out)


def _evidence_flat(evidence: list[dict] | None) -> list[dict]:
    rows = []
    for rec in evidence or []:
        srcs = rec.get('sources') or []
        if not srcs:
            srcs = [{}]
        for src in srcs:
            rows.append({
                '股票代码': rec.get('code') or '', '公司': rec.get('name') or '',
                '年份': rec.get('year') or '',
                '确认披露值(%)': round(rec['disclosed_comp_rate'] * 100, 2) if isinstance(rec.get('disclosed_comp_rate'), (int, float)) else None,
                '确认核销(千元)': rec.get('actual_writeoff'),
                '来源文件': src.get('file') or '', '定位': src.get('locator') or '',
                '证据摘录': src.get('quote') or '',
                '置信度': rec.get('confidence'), '备注': rec.get('notes') or '',
            })
    return rows


def _write_docx_stdlib(results: list[dict], orders: list[dict], docx_path: Path, evidence: list[dict] | None = None) -> None:
    """不依赖 python-docx 的最小 OOXML 生成器（本机无 python-docx 或安装失败时兜底）。

    用 zipfile + XML 手写 WordprocessingML，Word / WPS / LibreOffice 均可打开。
    """
    pct = lambda v: f'{v*100:.2f}%' if isinstance(v, (int, float)) else '—'
    body = [_docx_para('工程机械行业应收账款 ECL 自动化计量报告', bold=True, size=32, after=160),
            _docx_para(f'生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}　有效样本：{len(results)} 个公司-期', size=20, after=120),
            _docx_para('一、盲算与披露值对比', bold=True, size=26, before=120, after=100)]
    if results:
        rows = []
        for r in results:
            diff = r['diff_m0_vs_disclosed_pp']
            src = '判分参考' if r.get('disclosed_source') == 'answer_key' else '输入/证据提供' if r.get('disclosed_source') == 'input' else '—'
            rows.append([r['name'], str(r['year']), pct(r['m0_rate']), pct(r['disclosed_rate']), src,
                         f'{diff:+.2f}' if diff is not None else '—', pct(r['hist_mean_rate'])])
        body.append(_docx_table(['公司', '年份', '盲算M0', '公司自披露', '披露值来源', 'M0−披露(pp)', '历史均值基准'], rows,
                                widths=[1600, 800, 1100, 1200, 1300, 1200, 1200]))
    else:
        body.append(_docx_para('本次没有有效结果。', size=20))
    body.append(_docx_para('二、复核工单（模拟）', bold=True, size=26, before=160, after=100))
    if orders:
        for o in orders:
            body.append(_docx_para(f"• {o.get('公司', '')} {o.get('年份', '')}：{o.get('问题', '')} → {o.get('建议', '')}（{o.get('状态', '')}）", size=20, after=60))
    else:
        body.append(_docx_para('无超过阈值的异常项。', size=20))
    body.append(_docx_para('三、口径与方法说明', bold=True, size=26, before=160, after=100))
    for s in ['盲算 M0：账龄迁徙率法，仅使用账龄余额与历史迁徙，不读取公司披露。',
              '盲算 M1：M0 × OLS 前瞻因子；年度样本不足 3 个、缺当期宏观数据或斜率 |t| 未过双侧 5% 临界值时回退为 1.0。',
              '历史均值基准：公司截至评估年末的历史平均实际核销率。',
              '行业平均基准：同年行业公司自披露综合计提率的均值，采用留一法剔除本公司自身披露值（仅判卷阶段使用）。',
              '综合计提率（存量、全周期）与当年实际核销（流量、单年）口径不同，不宜直接相减比较。']:
        body.append(_docx_para('• ' + s, size=20, after=60))
    ev_rows = _evidence_flat(evidence)
    if ev_rows:
        body.append(_docx_para('四、证据来源附录', bold=True, size=26, before=160, after=100))
        rows = []
        for e in ev_rows:
            rows.append([e['公司'], str(e['年份']), e['来源文件'],
                         (str(e['定位']) + (' / ' + str(e['证据摘录'])[:120] if e['证据摘录'] else ''))])
        body.append(_docx_table(['公司', '年份', '来源文件', '定位 / 证据摘录'], rows,
                                widths=[1500, 800, 1900, 3800]))
    sect = ('<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
            '<w:pgMar w:top="1440" w:right="1200" w:bottom="1440" w:left="1200" '
            'w:header="720" w:footer="720" w:gutter="0"/></w:sectPr>')
    document = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:body>' + ''.join(body) + sect + '</w:body></w:document>')
    content_types = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                     '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                     '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                     '<Default Extension="xml" ContentType="application/xml"/>'
                     '<Override PartName="/word/document.xml" '
                     'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                     '</Types>')
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/></Relationships>')
    with zipfile.ZipFile(docx_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('[Content_Types].xml', content_types)
        zf.writestr('_rels/.rels', rels)
        zf.writestr('word/document.xml', document)


def generate_reports(results: list[dict], errors: list[dict], out_dir: Path, ts: str, evidence: list[dict] | None = None) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame([_fmt_row(r) for r in results]) if results else pd.DataFrame()
    ev_df = pd.DataFrame(_evidence_flat(evidence)) if evidence else pd.DataFrame()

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
            ['M1口径', 'M0 × OLS前瞻因子（样本不足3年、缺当期宏观或斜率不显著时回退1.0）'],
            ['历史均值基准', '公司截至当年末的历史平均实际核销率'],
            ['行业平均基准', '同年行业公司自披露综合计提率均值（留一法，剔除本公司自身，仅C阶段使用）'],
            ['公司披露值', '公司年报自披露坏账准备/综合计提率'],
        ], columns=['项目', '说明'])
        info.to_excel(xw, sheet_name='说明', index=False)
        if len(ev_df):
            ev_df.to_excel(xw, sheet_name='证据来源', index=False)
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
        lines.append('## 一、盲算与披露值对比')
        lines.append('')
        lines.append('| 公司 | 年份 | 盲算M0 | 盲算M1前瞻 | 公司自披露 | 披露值来源 | M0−披露(pp) | 历史均值基准 | 行业平均 | 当年实际核销(千元) |')
        lines.append('|---|---|---:|---:|---:|---|---:|---:|---:|---:|')
        for r in results:
            p = lambda v: f'{v*100:.2f}%' if isinstance(v, (int, float)) else '—'
            diff = r.get('diff_m0_vs_disclosed_pp')
            diff_txt = f'{diff:+.2f}' if isinstance(diff, (int, float)) else '—'
            src = '判分参考' if r.get('disclosed_source') == 'answer_key' else '输入/证据提供' if r.get('disclosed_source') == 'input' else '—'
            lines.append(f"| {r['name']} | {r['year']} | {p(r['m0_rate'])} | {p(r['m1_rate'])} | {p(r['disclosed_rate'])} | {src} | "
                         f"{diff_txt} | {p(r['hist_mean_rate'])} | {p(r['industry_avg_rate'])} | "
                         f"{r['actual_writeoff'] if r['actual_writeoff'] is not None else '—'} |")
        lines.append('')
        lines.append('> 说明：盲算 M0 只看账龄迁徙率（不看公司披露）；M1 为叠加 OLS 前瞻因子的版本；'
                     '「历史均值基准」= 公司过去几年平均实际核销率；「行业平均」= 同年行业公司披露计提率均值（留一法，剔除本公司自身）。')
    if len(orders_df):
        lines += ['', '## 二、复核工单（模拟）', '']
        for _, o in orders_df.iterrows():
            lines.append(f"- {o['公司']} {o['年份']}：{o['问题']} → {o['建议']}（{o['状态']}）")
    if errors:
        lines += ['', '## 三、输入校验错误', '']
        for e in errors:
            lines.append(f"- 第 {e.get('row')} 行 {e.get('code')} {e.get('year')}：{e.get('error')}")
    if len(ev_df):
        lines += ['', '## 证据来源附录', '']
        lines.append('| 公司 | 代码 | 年份 | 确认披露值 | 来源文件 | 定位 | 证据摘录 | 置信度 |')
        lines.append('|---|---|---|---:|---|---|---|---:|')
        for _, e in ev_df.iterrows():
            q = str(e['证据摘录'] or '').replace('|', '\\|').replace('\n', ' ')
            lines.append(f"| {e['公司']} | {e['股票代码']} | {e['年份']} | "
                         f"{str(e['确认披露值(%)']) + '%' if e['确认披露值(%)'] is not None else '—'} | "
                         f"{e['来源文件']} | {e['定位']} | {q} | "
                         f"{str(e['置信度']) if e['置信度'] is not None else '—'} |")
    lines += ['', '## 口径提醒', '',
              '1. 综合计提率为存量、全周期口径；实际核销为该评估年度同年披露值，是单年流量口径，二者不宜直接相减作为优劣判断。',
              '2. 本流程 Agent A/B 不读取公司披露值；仅 Agent C 判卷阶段读取判分参考数据。',
              '3. 前瞻 OLS 年度样本少于 3 个、缺当期宏观数据，或斜率 |t| 未超过双侧 5% 临界值时，前瞻因子回退为 1.0。']
    md_path.write_text('\n'.join(lines), encoding='utf-8')

    # Word：优先用 python-docx（样式更丰富）；本机没有时用内置 OOXML 生成器兜底，保证 Word 报告始终产出
    docx_path = out_dir / f'ECL对比报告_{ts}.docx'
    try:
        from docx import Document
        doc = Document()
        doc.add_heading('工程机械行业应收账款 ECL 自动化计量报告', level=0)
        doc.add_paragraph(f'生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}　有效样本：{len(results)} 个公司-期')
        doc.add_heading('一、盲算与披露值对比', level=1)
        if len(df):
            t = doc.add_table(rows=1, cols=7)
            t.style = 'Table Grid'
            hdr = ['公司', '年份', '盲算M0', '公司自披露', '披露值来源', 'M0−披露(pp)', '历史均值基准']
            for i, h in enumerate(hdr):
                t.rows[0].cells[i].text = h
            for r in results:
                cells = t.add_row().cells
                p = lambda v: f'{v*100:.2f}%' if isinstance(v, (int, float)) else '—'
                src = '判分参考' if r.get('disclosed_source') == 'answer_key' else '输入/证据提供' if r.get('disclosed_source') == 'input' else '—'
                cells[0].text = str(r['name']); cells[1].text = str(r['year'])
                cells[2].text = p(r['m0_rate']); cells[3].text = p(r['disclosed_rate'])
                cells[4].text = src
                cells[5].text = f"{r['diff_m0_vs_disclosed_pp']:+.2f}" if r['diff_m0_vs_disclosed_pp'] is not None else '—'
                cells[6].text = p(r['hist_mean_rate'])
        doc.add_heading('二、复核工单（模拟）', level=1)
        if len(orders_df):
            for _, o in orders_df.iterrows():
                doc.add_paragraph(f"{o['公司']} {o['年份']}：{o['问题']} → {o['建议']}（{o['状态']}）", style='List Bullet')
        else:
            doc.add_paragraph('无超过阈值的异常项。')
        doc.add_heading('三、口径与方法说明', level=1)
        for s in ['盲算 M0：账龄迁徙率法，仅使用账龄余额与历史迁徙，不读取公司披露。',
                  '盲算 M1：M0 × OLS 前瞻因子；年度样本不足 3 个、缺当期宏观数据或斜率 |t| 未过双侧 5% 临界值时回退为 1.0。',
                  '历史均值基准：公司截至评估年末的历史平均实际核销率。',
                  '行业平均基准：同年行业公司自披露综合计提率的均值，采用留一法剔除本公司自身披露值（仅判卷阶段使用）。',
                  '综合计提率（存量、全周期）与当年实际核销（流量、单年）口径不同，不宜直接相减比较。']:
            doc.add_paragraph(s, style='List Bullet')
        ev_rows = _evidence_flat(evidence)
        if ev_rows:
            doc.add_heading('四、证据来源附录', level=1)
            t2 = doc.add_table(rows=1, cols=4)
            t2.style = 'Table Grid'
            for i, h in enumerate(['公司', '年份', '来源文件', '定位 / 证据摘录']):
                t2.rows[0].cells[i].text = h
            for e in ev_rows:
                cells = t2.add_row().cells
                cells[0].text = str(e['公司']); cells[1].text = str(e['年份'])
                cells[2].text = str(e['来源文件'])
                cells[3].text = str(e['定位']) + ((' / ' + str(e['证据摘录'])[:160]) if e['证据摘录'] else '')
        doc.save(docx_path)
    except Exception:
        try:
            _write_docx_stdlib(results, orders, docx_path, evidence)
        except Exception:
            _log_report_failure(out_dir, 'Word', traceback.format_exc())
            docx_path = None

    # PPT
    pptx_path = out_dir / f'ECL汇报_{ts}.pptx'
    try:
        from pptx import Presentation
        from pptx.util import Inches, Pt
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[0])
        slide.shapes.title.text = '工程机械行业应收账款\nECL 自动化计量 Agent'
        slide.placeholders[1].text = f'三阶段盲算回测 · {datetime.now():%Y-%m-%d}'
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = '方法：三阶段分工'
        tf = slide.placeholders[1].text_frame
        for s in ['Agent A 信息读入：读取账龄表、校验单位与勾稽',
                  'Agent B 计量计算：迁徙率法算历史损失率 + OLS 前瞻系数（不足3年、缺当期宏观或不显著自动回退1.0）',
                  'Agent C 复核交付：盲算锁定后才读披露参考，对比自披露与历史均值，生成报告与复核工单']:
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
        ev_rows = _evidence_flat(evidence)
        if ev_rows:
            slide = prs.slides.add_slide(prs.slide_layouts[1])
            slide.shapes.title.text = '证据来源附录'
            tf = slide.placeholders[1].text_frame
            for e in ev_rows[:6]:
                tf.add_paragraph().text = f"{e['公司']} {e['年份']}：{e['来源文件']} / {e['定位']}"
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = '局限与诚实结论'
        tf = slide.placeholders[1].text_frame
        for s in ['本工具用于辅助复核，不替代公司财务判断；公开数据不含内部逐笔客户信息',
                  '前瞻 OLS 年度样本较少、缺当期宏观或斜率不显著时自动回退为 1.0',
                  '综合计提率（存量）与当年实际核销（流量）口径不同，不宜直接相减比较']:
            tf.add_paragraph().text = s
        prs.save(pptx_path)
    except Exception:
        _log_report_failure(out_dir, 'PPT', traceback.format_exc())
        pptx_path = None

    return {'excel': str(xlsx_path), 'markdown': str(md_path),
            'docx': str(docx_path) if docx_path else None,
            'pptx': str(pptx_path) if pptx_path else None}

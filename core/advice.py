"""AI 复核意见层：基于已锁定的计算结果、校验信息和证据底稿生成辅助复核建议。

边界：
- 只读取本次结果与已确认证据；不重新计算、不修改任何数字；
- AI 读取输入 JSON（数字与证据摘录），输出结构化 JSON 意见；失败时回退确定性规则意见；
- 不发送 API Key、本地路径或未上传的判分参考文件；
- 意见是辅助复核材料，不替代财务判断。
"""
from __future__ import annotations

import json
import math
from datetime import datetime
from pathlib import Path

from . import smart_ingest as si

DISCLAIMER = '本意见由程序/AI 基于本次输入与计算结果生成，仅作辅助复核参考，不改变任何计量数字，也不替代财务复核判断。'

SYSTEM_PROMPT = """你是应收账款 ECL 复核分析助手。你会收到本次计量已锁定的结果 JSON（含每家公司-年份的 M0/M1、披露值、差异、前瞻因子回退状态、校验错误）和已确认的证据来源摘录。
请基于这些输入写一份简洁的复核意见，严格输出 JSON，不要 markdown 代码块：
{
  "summary": "2-4 句总体结论（说明样本量、主要差异、是否使用披露值来源、前瞻因子回退情况）",
  "findings": [
    {"company": "公司名", "year": "年份", "severity": "high|medium|low", "title": "简短标题", "detail": "具体说明，只引用输入中出现的数字与事实", "evidence_refs": ["来源文件 / 定位"]}
  ],
  "review_questions": ["建议向财务复核人确认的问题"],
  "suggested_actions": ["下一步可执行的复核/数据补充动作"],
  "limitations": ["本次意见的局限（如公开数据缺失、样本不足、未核对原始凭证等）"]
}
硬规则：
1. 只能使用输入 JSON 里出现的数字和事实，不得编造或改动任何数值，不得重新计算或给出新的预测数字。
2. 每一条 finding 的 evidence_refs 必须引用输入 evidence 中的来源文件/定位；没有证据引用的推断要明确写成假设。
3. 综合计提率（存量口径）与当年实际核销（流量口径）不可直接相减判断优劣；前瞻因子若回退 1.0 要说明原因类别（样本不足/缺当期宏观/斜率不显著）。
4. findings 最多 8 条，focus 在差异绝对值大、来源/校验异常、回退样本；用克制、审计可接受的措辞。
5. 输出必须是单个 JSON 对象，不要额外解释。"""

MAX_FINDINGS = 8
MAX_CONTEXT_CHARS = 60000


def _num(v):
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


def _compact_results(result: dict) -> list[dict]:
    rows = []
    for r in result.get('results') or []:
        row = {k: _num(r.get(k)) for k in [
            'code', 'name', 'year', 'mode', 'ar_total', 'm0_rate', 'm1_rate', 'disclosed_rate',
            'diff_m0_vs_disclosed_pp', 'diff_m1_vs_disclosed_pp', 'diff_histmean_vs_disclosed_pp',
            'diff_m0_vs_industry_pp', 'hist_mean_rate', 'industry_avg_rate', 'actual_writeoff',
            'forward_factor', 'forward_significant', 'forward_fallback', 'disclosed_source']}
        rows.append(row)
    return rows


def _compact_evidence(evidence: list[dict] | None) -> list[dict]:
    out = []
    for rec in evidence or []:
        srcs = []
        for s in rec.get('sources') or []:
            srcs.append({'file': s.get('file'), 'locator': s.get('locator'), 'quote': str(s.get('quote') or '')[:240]})
        out.append({
            'code': rec.get('code'), 'name': rec.get('name'), 'year': rec.get('year'),
            'disclosed_comp_rate': rec.get('disclosed_comp_rate'),
            'actual_writeoff': rec.get('actual_writeoff'),
            'confidence': rec.get('confidence'),
            'sources': srcs[:4],
            'notes': str(rec.get('notes') or '')[:200],
        })
    return out


def build_context(result: dict) -> dict:
    rows = _compact_results(result)
    matched = [r for r in rows if r.get('disclosed_rate') is not None]
    diffs = [abs(r['diff_m0_vs_disclosed_pp']) for r in matched if r.get('diff_m0_vs_disclosed_pp') is not None]
    fallback_counts: dict[str, int] = {}
    for r in rows:
        if not r.get('forward_significant'):
            key = r.get('forward_fallback') or 'unknown'
            fallback_counts[key] = fallback_counts.get(key, 0) + 1
    evidence = _compact_evidence((result.get('meta') or {}).get('evidence') or [])
    rows_sorted = sorted(rows, key=lambda r: abs(r.get('diff_m0_vs_disclosed_pp') or 0), reverse=True)
    ctx = {
        'stats': {
            'n_results': len(rows), 'n_with_disclosure': len(matched),
            'n_errors': len(result.get('errors') or []),
            'mae_m0_pp': round(sum(diffs) / len(diffs), 4) if diffs else None,
            'n_forward_significant': sum(1 for r in rows if r.get('forward_significant')),
            'n_forward_fallback': sum(1 for r in rows if not r.get('forward_significant')),
            'forward_fallback_counts': fallback_counts,
            'disclosed_sources': sorted({str(r.get('disclosed_source') or 'unknown') for r in rows}),
        },
        'results_top': rows_sorted[:40],
        'errors': [{k: e.get(k) for k in ('row', 'code', 'name', 'year', 'error')} for e in (result.get('errors') or [])[:20]],
        'evidence': evidence[:20],
        'method_notes': [
            'M0 为账龄迁徙率法盲算；M1 为 M0 × OLS 前瞻因子。',
            '前瞻因子在年度样本不足 3、缺当期宏观或斜率不显著时回退 1.0（M1=M0）。',
            '综合计提率与当年实际核销口径不同，不宜直接相减判优劣。',
        ],
    }
    return ctx


def _find_evidence(ctx: dict, row: dict) -> dict | None:
    """只返回与当前公司-年份匹配的证据记录，避免规则兜底把其他公司的引用挂到本行。"""
    code = str(row.get('code') or '').strip()
    year = str(row.get('year') or '').strip()
    name = str(row.get('name') or '').strip()
    evs = ctx.get('evidence') or []
    for ev in evs:
        if not isinstance(ev, dict):
            continue
        ev_code = str(ev.get('code') or '').strip()
        ev_year = str(ev.get('year') or '').strip()
        if code and ev_code and code == ev_code and (not year or not ev_year or year == ev_year):
            return ev
    for ev in evs:
        if not isinstance(ev, dict):
            continue
        ev_name = str(ev.get('name') or '').strip()
        ev_year = str(ev.get('year') or '').strip()
        if name and ev_name and name == ev_name and (not year or not ev_year or year == ev_year):
            return ev
    return None


def _rules_advice(ctx: dict) -> dict:
    stats = ctx['stats']
    rows = ctx['results_top']
    findings = []
    questions = []
    actions = []
    matched = [r for r in rows if r.get('disclosed_rate') is not None]
    if matched:
        top = matched[0]
        d = top.get('diff_m0_vs_disclosed_pp')
        severity = 'high' if d is not None and abs(d) > 3.0 else 'medium'
        title = '盲算与披露值差异最大样本' if d is None or abs(d) <= 3.0 else '盲算与披露值差异超过 3pp'
        ev = _find_evidence(ctx, top)
        srcs = (ev or {}).get('sources') or []
        refs = [f"{s.get('file')} / {s.get('locator')}" for s in srcs[:2]]
        quote = f"；来源：{refs[0]}" if refs else ''
        findings.append({
            'company': top.get('name') or top.get('code'), 'year': str(top.get('year')),
            'severity': severity, 'title': title,
            'detail': f"盲算 M0 为 {_pct(top.get('m0_rate'))}，披露值为 {_pct(top.get('disclosed_rate'))}，差异 {_pp(d)}；"
                      f"披露值来源标记为 {top.get('disclosed_source') or '未知'}{quote}。",
            'evidence_refs': refs,
        })
        high = [r for r in matched if r.get('diff_m0_vs_disclosed_pp') is not None and abs(r['diff_m0_vs_disclosed_pp']) > 3.0]
        if high:
            actions.append(f'对差异超过 3pp 的 {len(high)} 条公司-年记录，核对年报附注中的坏账准备、单项计提与账龄重分类。')
            questions.append('披露值与盲算差异超过 3pp 的样本，是否存在单项计提、合并范围变化或账龄重分类？')
    if stats.get('n_forward_fallback'):
        reasons = '、'.join(f'{k}:{v}' for k, v in stats.get('forward_fallback_counts', {}).items())
        findings.append({
            'company': '—', 'year': '—', 'severity': 'low', 'title': '前瞻因子回退 1.0',
            'detail': f"{stats['n_forward_fallback']} 条样本的前瞻因子回退为 1.0（{reasons}）；M1 与 M0 相同，不应把 M1 解释为前瞻改善。",
            'evidence_refs': [],
        })
        actions.append('在复核报告中明确标注前瞻因子回退原因；不要把 M1 与 M0 的相同解释为模型预测一致。')
    if stats.get('n_errors'):
        findings.append({
            'company': '—', 'year': '—', 'severity': 'medium', 'title': '存在输入校验拦截',
            'detail': f"本次有 {stats['n_errors']} 条输入记录未通过 Agent A 校验，详见错误列表。",
            'evidence_refs': [],
        })
        actions.append('修正输入校验错误（账龄完整性/勾稽/年份）后重跑。')
    if stats.get('n_with_disclosure', 0) < stats.get('n_results', 0):
        questions.append('未匹配披露值的样本是否需要补充公司披露率或确认其不在判分参考样本中？')
    if not matched:
        findings.append({
            'company': '—', 'year': '—', 'severity': 'medium', 'title': '缺少公司披露值对比',
            'detail': '本次结果没有可对比的公司披露值，仅能输出盲算 M0/M1 与历史/行业基准。',
            'evidence_refs': [],
        })
        actions.append('补充公司自披露计提率或使用证据工作区导入披露标注。')
    summary = (f"本次共 {stats['n_results']} 条结果，其中 {stats['n_with_disclosure']} 条有披露值对比；"
               f"M0 平均绝对差异 {stats['mae_m0_pp'] if stats['mae_m0_pp'] is not None else '—'} pp；"
               f"前瞻因子显著 {stats['n_forward_significant']} 条、回退 {stats['n_forward_fallback']} 条；"
               f"输入校验拦截 {stats['n_errors']} 条。")
    return {
        'summary': summary,
        'findings': findings[:MAX_FINDINGS],
        'review_questions': questions or ['请复核人确认披露值口径与账龄数据来源文件。'],
        'suggested_actions': actions or ['抽查证据来源文件与计算结果一致性，再归档底稿。'],
        'limitations': [
            '规则兜底意见只基于数值差异与来源状态生成；未配置 AI 或 AI 调用失败时无自然语言深入分析。',
            '公开年报样本不含企业内部逐笔客户信息；前瞻因子年度样本较少，统计显著性有限。',
            '意见不构成对公司财务判断的替代，最终结论以人工复核为准。',
        ],
        'mode': 'rules',
        'ai_error': None,
        'disclaimer': DISCLAIMER,
    }


def _pct(v):
    return f'{v * 100:.2f}%' if isinstance(v, (int, float)) else '—'


def _pp(v):
    return f'{v:+.2f}pp' if isinstance(v, (int, float)) else '—'


def _clean_str(v, limit=600) -> str:
    return str(v if v is not None else '').strip()[:limit]


def _normalize_ai_advice(obj: dict, model: str, ctx: dict | None = None) -> dict:
    if isinstance(obj.get('advice'), dict):
        obj = obj['advice']
    allowed_refs = set()
    for ev in (ctx or {}).get('evidence') or []:
        for src in ev.get('sources') or []:
            if src.get('file') or src.get('locator'):
                allowed_refs.add(f"{src.get('file') or ''} / {src.get('locator') or ''}")
    findings = []
    dropped_refs = 0
    raw_f = obj.get('findings')
    if isinstance(raw_f, list):
        for f in raw_f[:MAX_FINDINGS]:
            if not isinstance(f, dict):
                continue
            refs = f.get('evidence_refs')
            raw_refs = [str(x)[:200] for x in refs[:5]] if isinstance(refs, list) else []
            if allowed_refs:
                kept = []
                for r in raw_refs:
                    if r in allowed_refs or any(r in a or a in r for a in allowed_refs):
                        kept.append(r)
                    else:
                        dropped_refs += 1
                refs = kept
            else:
                dropped_refs += len(raw_refs)
                refs = []
            sev = str(f.get('severity') or 'medium').lower()
            if sev not in ('high', 'medium', 'low'):
                sev = 'medium'
            findings.append({
                'company': _clean_str(f.get('company'), 80) or '—',
                'year': _clean_str(f.get('year'), 20) or '—',
                'severity': sev,
                'title': _clean_str(f.get('title'), 120) or '复核提示',
                'detail': _clean_str(f.get('detail'), 600),
                'evidence_refs': refs,
            })
    def str_list(x, limit=8, maxlen=300):
        if isinstance(x, str):
            x = [x]
        if not isinstance(x, list):
            return []
        return [_clean_str(i, maxlen) for i in x[:limit] if i not in (None, '')]
    limitations = str_list(obj.get('limitations'))
    if dropped_refs:
        limitations.append(f'AI 返回的 {dropped_refs} 条未见于已确认证据的来源引用已移除，请人工核对。')
    return {
        'summary': _clean_str(obj.get('summary'), 800) or 'AI 未返回摘要。',
        'findings': findings,
        'review_questions': str_list(obj.get('review_questions')),
        'suggested_actions': str_list(obj.get('suggested_actions')),
        'limitations': limitations,
        'mode': 'ai',
        'model': model,
        'ai_error': None,
        'disclaimer': DISCLAIMER,
    }


def _compact_context_text(ctx: dict) -> str:
    """把上下文压缩到 MAX_CONTEXT_CHARS 内且保持为合法 JSON（不截断字符串）。"""
    def dumps(obj):
        return json.dumps(obj, ensure_ascii=False, separators=(',', ':'))
    text = dumps(ctx)
    if len(text) <= MAX_CONTEXT_CHARS:
        return text
    for n_res in (40, 20, 10, 5, 3, 0):
        for n_ev in (20, 10, 5, 2, 0):
            small = dict(ctx)
            small['results_top'] = list(ctx.get('results_top', []))[:n_res]
            small['evidence'] = list(ctx.get('evidence', []))[:n_ev]
            small['errors'] = list(ctx.get('errors', []))[:10]
            text = dumps(small)
            if len(text) <= MAX_CONTEXT_CHARS:
                return text
    small = dict(ctx)
    small['results_top'] = []
    small['evidence'] = []
    small['errors'] = []
    small['method_notes'] = list(ctx.get('method_notes', []))[:3]
    return dumps(small)


def _ai_advice(ctx: dict, settings: dict) -> dict:
    base_url = (settings.get('ai_base_url') or '').strip()
    api_key = (settings.get('ai_api_key') or '').strip()
    model = (settings.get('ai_model') or '').strip()
    if not (base_url and api_key and model):
        raise si.AIError('未配置 AI 接口（Base URL / API Key / 模型名）')
    ctx_text = _compact_context_text(ctx)
    payload = {
        'model': model, 'temperature': 0,
        'messages': [{'role': 'system', 'content': SYSTEM_PROMPT},
                     {'role': 'user', 'content': '本次已锁定的结果与证据如下（JSON）：\n' + ctx_text}],
    }
    data = si._post_json(si._chat_url(base_url), api_key, payload, timeout=120, with_json_format=True)
    try:
        content = data['choices'][0]['message']['content'] or ''
    except Exception as e:  # noqa: BLE001
        raise si.AIError(f'AI 返回格式异常：{e}') from e
    obj = si._extract_json(content)
    if not isinstance(obj, dict):
        raise si.AIError('AI 未能返回合法 JSON 复核意见')
    return _normalize_ai_advice(obj, model, ctx)


def advice_to_markdown(advice: dict, result: dict) -> str:
    lines = ['# ECL AI 复核意见', '',
             f"生成时间：{advice.get('generated_at', '')}　|　生成方式：{advice.get('mode', '')}"
             + (f"（{advice.get('model')}）" if advice.get('model') else ''), '',
             '> ' + (advice.get('disclaimer') or DISCLAIMER), '',
             '## 摘要', '', advice.get('summary', ''), '']
    fs = advice.get('findings') or []
    if fs:
        lines += ['## 复核发现', '']
        for f in fs:
            refs = '；'.join(f.get('evidence_refs') or [])
            lines.append(f"- **[{f.get('severity', 'medium')}] {f.get('company', '—')} {f.get('year', '—')} · {f.get('title', '')}**")
            lines.append(f"  - {f.get('detail', '')}")
            if refs:
                lines.append(f"  - 证据引用：{refs}")
        lines.append('')
    if advice.get('review_questions'):
        lines += ['## 需向复核人确认', ''] + [f'- {x}' for x in advice['review_questions']] + ['']
    if advice.get('suggested_actions'):
        lines += ['## 建议动作', ''] + [f'- {x}' for x in advice['suggested_actions']] + ['']
    if advice.get('limitations'):
        lines += ['## 局限', ''] + [f'- {x}' for x in advice['limitations']] + ['']
    if advice.get('ai_error'):
        lines += ['## AI 调用提示', '', advice['ai_error'], '']
    return '\n'.join(lines)


def generate_advice(result: dict, settings: dict | None = None, out_dir: str | Path | None = None) -> dict:
    settings = settings or {}
    ctx = build_context(result)
    ai_ready = all((settings.get(k) or '').strip() for k in ('ai_base_url', 'ai_api_key', 'ai_model'))
    advice = None
    ai_error = None
    if ai_ready:
        try:
            advice = _ai_advice(ctx, settings)
        except Exception as e:  # noqa: BLE001
            ai_error = str(e)
    if advice is None:
        advice = _rules_advice(ctx)
        advice['ai_error'] = ai_error
    advice['generated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    advice['stats'] = ctx['stats']
    if out_dir is not None:
        d = Path(out_dir)
        d.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime('%Y%m%d_%H%M%S')
        path = d / f'AI复核意见_{ts}.md'
        path.write_text(advice_to_markdown(advice, result), encoding='utf-8')
        advice['file'] = path.name
    return advice

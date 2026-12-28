"""证据工作区：把散落的表格片段、文字标注和 PDF 片段变成可审计的候选底稿记录。

设计边界：
- AI 可以读取工作区里的全部已上传文档、跨文件归并公司-年份、抽取带来源的证据；
- AI 只输出候选记录（confirmed=False），不直接进入计算；用户确认后才可用于 Agent A/B/C；
- AI 不接触工作区之外的路径，不接收系统文件列表，不能执行代码或写任意文件；
- 数值验证、单位换算、账龄勾稽由本地确定性代码完成，AI 不能改算结果。
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

import pandas as pd

from . import smart_ingest as si
from .pipeline import _norm_code, _norm_year, _year_int

ALLOWED_SUFFIXES = ('.xlsx', '.xlsm', '.xls', '.csv', '.txt', '.md', '.json', '.pdf',
                    '.png', '.jpg', '.jpeg', '.webp')
IMAGE_SUFFIXES = ('.png', '.jpg', '.jpeg', '.webp')
IMAGE_MIME = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp'}
MAX_IMAGES = 8
MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_IMAGE_DIM = 1600
MAX_TOTAL_IMAGE_BYTES = 16 * 1024 * 1024
MAX_PDF_VISION_PAGES = 4
AMOUNT_FIELDS = ['ar_total', 'age_1y', 'age_1_2y', 'age_2_3y', 'age_3_4y', 'age_4_5y', 'age_5py',
                 'age_3py_merged', 'actual_writeoff']
FIELD_KEYS = ['code', 'name', 'year', 'ar_total', 'age_1y', 'age_1_2y', 'age_2_3y', 'age_3_4y',
              'age_4_5y', 'age_5py', 'age_3py_merged', 'disclosed_comp_rate', 'actual_writeoff']
MAX_TEXT_CHARS = 14000
MAX_TABLE_ROWS = 45
MAX_TABLE_COLS = 18
MAX_TOTAL_CHARS = 60000


# ---------------------------------------------------------------------------
# 文档读取
# ---------------------------------------------------------------------------
def _decode_bytes(data: bytes) -> str:
    for enc in ('utf-8-sig', 'utf-8', 'gb18030', 'gbk', 'utf-16'):
        try:
            return data.decode(enc)
        except Exception:
            continue
    return data.decode('utf-8', 'replace')


def _table_payload(path: Path) -> dict:
    sheets = si.read_workbook(path)
    out_sheets = []
    total_rows = 0
    for name, df in list(sheets.items())[:6]:
        total_rows += len(df)
        rows = []
        for r in range(min(len(df), MAX_TABLE_ROWS)):
            row = []
            for c in range(min(df.shape[1], MAX_TABLE_COLS)):
                row.append(si._truncate(df.iat[r, c], 40))
            rows.append(row)
        out_sheets.append({'sheet': name, 'n_rows': int(len(df)), 'n_cols': int(df.shape[1]),
                           'rows': rows})
    return {'kind': 'table', 'sheets': out_sheets, 'total_rows': total_rows}


def _pdf_tool(name: str) -> str | None:
    """查找 pdftotext/pdftoppm：优先环境变量、内置 poppler 目录，再回退系统 PATH。"""
    exe = name + ('.exe' if os.name == 'nt' else '')
    dirs = []
    env_dir = os.environ.get('ECL_POPPLER_DIR', '').strip()
    if env_dir:
        dirs.append(Path(env_dir))
    if getattr(sys, 'frozen', False):
        meipass = getattr(sys, '_MEIPASS', None)
        if meipass:
            dirs.append(Path(meipass) / 'poppler')
            dirs.append(Path(meipass) / 'poppler' / 'Library' / 'bin')
        exe_dir = Path(sys.executable).resolve().parent
        dirs.extend([exe_dir / 'poppler', exe_dir / '_internal' / 'poppler',
                     exe_dir / 'poppler' / 'Library' / 'bin'])
    root = Path(__file__).resolve().parent.parent
    dirs.extend([root / 'poppler', root / 'poppler' / 'Library' / 'bin'])
    for d in dirs:
        for fname in (exe, name):
            p = d / fname
            if p.is_file():
                return str(p)
    found = shutil.which(name)
    if found:
        return found
    if os.name == 'nt':
        return shutil.which(exe)
    return None


def _pdf_payload(path: Path) -> dict:
    exe = _pdf_tool('pdftotext')
    if not exe:
        raise ValueError('当前环境没有 pdftotext（需安装 Poppler 或使用内置 Poppler 的 Windows 包），暂不能直接解析 PDF；请上传 .txt/.md/.csv/.xlsx 片段')
    proc = subprocess.run([exe, '-layout', str(path), '-'], capture_output=True, timeout=40)
    if proc.returncode != 0:
        raise ValueError('PDF 文本提取失败：' + proc.stderr.decode('utf-8', 'replace')[:200])
    raw = _decode_bytes(proc.stdout or b'')
    pages = raw.split('\f')
    parts = []
    used = 0
    for i, page in enumerate(pages[:80], 1):
        text = page.strip()
        if not text:
            continue
        chunk = f'[第 {i} 页]\n{text}\n'
        if used + len(chunk) > MAX_TEXT_CHARS:
            break
        parts.append(chunk)
        used += len(chunk)
    text_out = ''.join(parts)
    return {'kind': 'pdf', 'text': text_out, 'pages': len(pages), 'truncated': used >= MAX_TEXT_CHARS,
            'scanned': len(text_out.strip()) < 40}


def read_document(path: str | Path, display_name: str | None = None) -> dict:
    """读取一个工作区文档为 AI/规则可用的紧凑结构。"""
    p = Path(path)
    name = display_name or p.name
    suffix = p.suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise ValueError('不支持的文件类型：' + suffix)
    data = p.read_bytes()
    base = {
        'file_id': uuid.uuid4().hex[:10],
        'display_name': name,
        'suffix': suffix,
        'size': len(data),
        'sha256': hashlib.sha256(data).hexdigest(),
        'uploaded_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }
    if suffix in ('.xlsx', '.xlsm', '.xls', '.csv'):
        payload = _table_payload(p)
        base.update(payload)
    elif suffix == '.pdf':
        payload = _pdf_payload(p)
        base.update(payload)
    elif suffix in IMAGE_SUFFIXES:
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError('图片过大（上限 12MB）：' + name)
        base.update({'kind': 'image', 'suffix': suffix})
    else:
        text = _decode_bytes(data).strip()
        if len(text) > MAX_TEXT_CHARS:
            text = text[:MAX_TEXT_CHARS]
            base['truncated'] = True
        base.update({'kind': 'text', 'text': text})
    return base


def doc_for_prompt(doc: dict, path: Path) -> dict:
    """给模型的紧凑文档表示（绝不包含本地绝对路径）。"""
    item = {'filename': doc['display_name'], 'kind': doc.get('kind')}
    if doc.get('kind') == 'image':
        return {'filename': doc['display_name'], 'kind': 'image', 'note': '图片内容见多模态图像输入，请引用该文件名'}
    if doc.get('kind') == 'pdf' and doc.get('scanned'):
        return {'filename': doc['display_name'], 'kind': 'pdf', 'note': '扫描/无文本层 PDF，页面图像见多模态输入，请用“文件名 第N页”引用'}
    if doc.get('kind') == 'table':
        sheets = doc.get('sheets') or []
        if not sheets:
            fresh = read_document(path, doc.get('display_name', path.name))
            sheets = fresh.get('sheets', [])
        out = []
        for sh in sheets:
            out.append({'sheet': sh['sheet'], 'n_rows': sh['n_rows'], 'rows': sh['rows']})
        item['sheets'] = out
    else:
        text = doc.get('text', '')
        if not text:
            # 元数据文件可能未保留文本，重新读取一次（仅工作区内的存储文件）
            fresh = read_document(path, doc.get('display_name', path.name))
            text = fresh.get('text', '')
        item['text'] = text[:MAX_TEXT_CHARS]
    return item


# ---------------------------------------------------------------------------
# AI 抽取（OpenAI 兼容接口）
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """你是应收账款 ECL 证据抽取 Agent。用户会给你工作区中的多个文件片段（Excel/CSV 表格片段、文字标注、PDF 提取文本）。
你的任务是把散落的信息整理成"候选底稿记录"，每条记录对应一个公司-年份的应收账款账龄与披露信息，并给出可追溯的来源。

规则：
1. 可以跨文件归并同一公司-年份的信息（例如账龄表在 CSV、披露计提率在文字标注里）。
2. 每个数字必须能在原文中找到；不得编造、不得用外部记忆补数。找不到的字段填 null。
3. 金额字段（ar_total、各账龄档、actual_writeoff）保持原文数值，同时给出 unit（"元"/"千元"/"万元"/"百万元"/"亿元"）；同一记录内金额单位统一。
4. 计提率给出原文数值，可用 rate_unit（"percent" 表示 0.85 即 0.85%；"decimal" 表示 0.85 即 85%；不确定填 "auto"）。
5. 必须给出 source_file（必须是输入文件里的 filename）、source_locator（sheet/行号/页码等）和 evidence_quote（短原文摘录）。
6. 表格中的"合计/小计/总计"行不要当成公司数据。
7. 只输出 JSON，不要 markdown 代码块和解释。不确定能否构成完整账龄记录的，放到 unresolved 并说明原因。

【输出 JSON 结构】
{
  "records": [
    {
      "code": "000157", "name": "中联重科", "year": "2024",
      "ar_total": 28874158.02, "age_1y": 16876251.98, "age_1_2y": 3786900.3,
      "age_2_3y": 1220828.09, "age_3_4y": 1547338.94, "age_4_5y": 444755.29,
      "age_5py": 4998083.42, "age_3py_merged": null, "unit": "千元",
      "disclosed_comp_rate": 15.12, "rate_unit": "percent", "actual_writeoff": 252288.37,
      "source_file": "片段1.csv", "source_locator": "账龄表!第2行 + 标注.txt 第1段",
      "sources": [{"file": "片段1.csv", "locator": "账龄表!第2行", "quote": "..."}],
      "evidence_quote": "...", "confidence": 0.9, "notes": ""
    }
  ],
  "unresolved": [{"source_file": "某文件", "reason": "缺少账龄分档"}],
  "summary": "一句话说明本次抽取覆盖了哪些公司和缺失"
}"""


def _prepare_image(raw: bytes, suffix: str) -> tuple[bytes, str]:
    """视觉通道发送前降采样：最长边不超过 MAX_IMAGE_DIM，照片重编码为 JPEG。"""
    mime = IMAGE_MIME.get(suffix, 'image/png')
    try:
        from PIL import Image, ImageOps
        im = Image.open(io.BytesIO(raw))
        im.load()
        im = ImageOps.exif_transpose(im)
        w, h = im.size
        if w <= MAX_IMAGE_DIM and h <= MAX_IMAGE_DIM and len(raw) <= 2 * 1024 * 1024:
            return raw, mime
        im.thumbnail((MAX_IMAGE_DIM, MAX_IMAGE_DIM), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        if im.mode in ('RGBA', 'LA') or (im.mode == 'P' and 'transparency' in im.info):
            im.save(out, 'PNG', optimize=True)
            return out.getvalue(), 'image/png'
        if im.mode != 'RGB':
            im = im.convert('RGB')
        im.save(out, 'JPEG', quality=85, optimize=True)
        return out.getvalue(), 'image/jpeg'
    except Exception:  # noqa: BLE001
        return raw, mime


def _render_pdf_images(path: Path, max_pages: int = MAX_PDF_VISION_PAGES) -> list[tuple[int, bytes]]:
    """用 pdftoppm 把 PDF 前若干页渲染成 PNG（仅用于扫描件/无文本层 PDF 的视觉通道）。"""
    exe = _pdf_tool('pdftoppm')
    if not exe:
        raise ValueError('当前环境没有 pdftoppm（需安装 Poppler 或使用内置 Poppler 的 Windows 包），无法渲染扫描 PDF；请上传图片或文本片段')
    pages = []
    with tempfile.TemporaryDirectory(prefix='ecl_pdfimg_') as td:
        prefix = str(Path(td) / 'page')
        cmd = [exe, '-png', '-r', '110', '-scale-to', '1600', '-f', '1', '-l', str(max_pages), str(path), prefix]
        proc = subprocess.run(cmd, capture_output=True, timeout=60)
        if proc.returncode != 0:
            raise ValueError('PDF 页面渲染失败：' + (proc.stderr or b'').decode('utf-8', 'replace')[:160])
        files = sorted(Path(td).glob('page*.png'))
        for i, f in enumerate(files, 1):
            data = f.read_bytes()
            if len(data) > MAX_IMAGE_BYTES:
                continue
            pages.append((i, data))
    return pages


def _chat(settings: dict, docs_payload: list[dict], images: list[dict] | None = None) -> dict:
    base_url = (settings.get('ai_base_url') or '').strip()
    api_key = (settings.get('ai_api_key') or '').strip()
    model = (settings.get('ai_model') or '').strip()
    if not (base_url and api_key and model):
        raise si.AIError('未配置 AI 接口（Base URL / API Key / 模型名）')
    # 控制总长度：按文件顺序截断
    used = 0
    trimmed = []
    omitted = []
    for d in docs_payload:
        s = json.dumps(d, ensure_ascii=False)
        if used + len(s) > MAX_TOTAL_CHARS and trimmed:
            omitted.append(str(d.get('filename') or ''))
            continue
        trimmed.append(d)
        used += len(s)
    user_msg = ('工作区文档如下（JSON，按文件给出）：\n' + json.dumps(trimmed, ensure_ascii=False)
                + '\n\n请按要求输出 JSON。')
    if omitted:
        user_msg += ('\n\n注意：以下文档因总长度超过限制未发送，请仅依据已发送内容并在 unresolved 中标注：'
                     + '、'.join(omitted))
    if images:
        labels = '\n'.join('- ' + str(im.get('label') or im.get('filename')) for im in images)
        user_msg += ('\n\n以下多模态图像属于上述文件（请用其中的文件名/页码作为 source_file 与 source_locator）：\n' + labels)
        content = [{'type': 'text', 'text': user_msg}]
        for im in images:
            content.append({'type': 'image_url', 'image_url': {
                'url': f"data:{im['mime']};base64,{im['b64']}"}})
        user_content = content
    else:
        user_content = user_msg
    payload = {
        'model': model, 'temperature': 0,
        'messages': [{'role': 'system', 'content': SYSTEM_PROMPT},
                     {'role': 'user', 'content': user_content}],
    }
    data = si._post_json(si._chat_url(base_url), api_key, payload, timeout=120, with_json_format=True)
    try:
        content = data['choices'][0]['message']['content'] or ''
    except Exception as e:  # noqa: BLE001
        raise si.AIError(f'AI 返回格式异常：{e}') from e
    obj = si._extract_json(content)
    if not isinstance(obj, dict):
        raise si.AIError('AI 未能返回合法 JSON 证据抽取结果')
    if omitted:
        obj['_omitted_files'] = omitted
    return obj


# ---------------------------------------------------------------------------
# 规则兜底抽取（无 AI 时也能处理结构化表格片段）
# ---------------------------------------------------------------------------
def _heuristic_text_records(text: str, filename: str) -> list[dict]:
    """尽力解析“字段: 值”式的文字标注片段；复杂文本交给 AI。"""
    out = []
    blocks = [b.strip() for b in re.split(r'\n\s*\n|\n(?=公司[:：]|【|$)', text) if b.strip()]
    for block in blocks:
        if not re.search(r'应收|账龄|计提率', block):
            continue
        code_m = re.search(r'(?:代码|股票代码|证券代码)\s*[:：]?\s*(\d{6})', block)
        if not code_m:
            code_m = re.search(r'\b(\d{6})\b', block)
        year_m = re.search(r'(?:年份|报告期|年度)?\s*[:：]?\s*((?:19|20)\d{2}(?:H[12])?)', block)
        name_m = re.search(r'(?:公司名称|公司简称|证券简称|简称|名称|客户名称)\s*[:：]?\s*([\u4e00-\u9fffA-Za-z0-9*（）()]{2,20})', block)
        if not name_m:
            name_m = re.search(r'(?:^|[\s【】\[\]])公司\s*[:：]\s*([\u4e00-\u9fffA-Za-z0-9*（）()]{2,20})', block)
        if not name_m:
            name_m = re.search(r'([\u4e00-\u9fffA-Za-z0-9*]{2,12})\s*[（(]?\s*(?:00|30|60|68)\d{4}', block)
        if not (code_m or name_m) or not year_m:
            continue
        rec = {'code': code_m.group(1) if code_m else '', 'name': name_m.group(1) if name_m else '',
               'year': year_m.group(1), 'unit': '千元', 'rate_unit': 'auto',
               'source_file': filename, 'source_locator': '文字片段',
               'evidence_quote': block.replace('\n', ' ')[:180], 'confidence': 0.55}
        unit_m = re.search(r'单位\s*[:：]\s*(亿元|百万元|万元|千元|元)', block)
        if unit_m:
            rec['unit'] = unit_m.group(1)
        else:
            suffix_m = re.search(r'\d[\d,]*(?:\.\d+)?\s*(亿元|百万元|万元|千元|元)', block)
            if suffix_m:
                rec['unit'] = suffix_m.group(1)
            else:
                rec['unit'] = '千元'
                rec['_unit_unknown'] = True
        patterns = {
            'ar_total': r'(?:应收账款(?:合计|余额|账面余额)?|应收余额)\s*[:：]?\s*([\d,]+(?:\.\d+)?)\s*(?:亿元|百万元|万元|千元|元)?',
            'age_1y': r'1\s*年以内\s*[:：]?\s*([\d,]+(?:\.\d+)?)',
            'age_1_2y': r'1\s*[-~至]\s*2\s*年\s*[:：]?\s*([\d,]+(?:\.\d+)?)',
            'age_2_3y': r'2\s*[-~至]\s*3\s*年\s*[:：]?\s*([\d,]+(?:\.\d+)?)',
            'age_3_4y': r'3\s*[-~至]\s*4\s*年\s*[:：]?\s*([\d,]+(?:\.\d+)?)',
            'age_4_5y': r'4\s*[-~至]\s*5\s*年\s*[:：]?\s*([\d,]+(?:\.\d+)?)',
            'age_5py': r'5\s*年以上\s*[:：]?\s*([\d,]+(?:\.\d+)?)',
            'age_3py_merged': r'3\s*年以上(?:合并)?\s*[:：]?\s*([\d,]+(?:\.\d+)?)',
            'actual_writeoff': r'(?:实际核销(?:额)?|核销额|核销金额)\s*[:：]?\s*([\d,]+(?:\.\d+)?)',
        }
        found = 0
        for k, pat in patterns.items():
            m = re.search(pat, block)
            if m:
                rec[k] = si.parse_number(m.group(1))
                found += 1
        rate_m = re.search(r'(?:公司条?自?披露)?(?:综合)?(?:坏账准备)?计提(?:比[例率]|率)\s*[:：]?\s*([\d.]+)\s*(%|％)?', block)
        if rate_m:
            rec['disclosed_comp_rate'] = rate_m.group(1) + ('%' if rate_m.group(2) else '')
            found += 1
        if found >= 2:
            out.append(rec)
    return out


def heuristic_extract(docs: list[dict], doc_paths: dict[str, Path]) -> dict:
    records = []
    unresolved = []
    for doc in docs:
        path = doc_paths.get(doc['display_name'])
        if path is None:
            continue
        if doc.get('kind') == 'table':
            try:
                res = si.ingest_file(path)
                df = res['df']
                info = res['info']
                mapping = res['mapping']
                raw_rows = []
                sheet_preview = doc.get('sheets')
                if not sheet_preview and path is not None and path.exists():
                    try:
                        sheet_preview = read_document(path, doc['display_name']).get('sheets') or []
                    except Exception:  # noqa: BLE001
                        sheet_preview = []
                for sh in sheet_preview or []:
                    for row in sh.get('rows') or []:
                        raw_rows.append([str(c) for c in row])
                for i, (_, r) in enumerate(df.iterrows()):
                    rec = {k: r.get(k) for k in FIELD_KEYS if k in df.columns and pd.notna(r.get(k))}
                    code_s, name_s = str(r.get('code') or ''), str(r.get('name') or '')
                    year_s = str(r.get('year') or '')
                    raw_quote = ''
                    try:
                        src_idx = int(r.get('_src_row') or 0)
                    except Exception:  # noqa: BLE001
                        src_idx = 0
                    if 0 < src_idx <= len(raw_rows):
                        row = raw_rows[src_idx - 1]
                        joined = ' | '.join(x for x in row if x)
                        if joined:
                            raw_quote = '表格行：' + joined
                    if not raw_quote:
                        for row in raw_rows:
                            joined = ' | '.join(x for x in row if x)
                            if code_s and code_s in row and (not name_s or name_s in row):
                                if not year_s or any(year_s[:4] in str(x) for x in row):
                                    raw_quote = '表格行：' + joined
                                    break
                    rec.update({
                        'code': code_s, 'name': name_s,
                        'year': year_s,
                        'unit': '千元', 'rate_unit': info.get('rate_unit') or 'auto',
                        'source_file': doc['display_name'],
                        'source_locator': f"{info.get('sheet')}!第{int(r.get('_src_row') or (info.get('header_row', 1) + 1 + i))}行",
                        'evidence_quote': raw_quote or ('表格行：' + ' | '.join(str(x) for x in list(r.values)[:8])),
                        'confidence': 0.72,
                    })
                    # 表格已经由 smart_ingest 归一化为千元/小数，直接标记 normalized 避免二次换算
                    rec['_already_normalized'] = True
                    records.append(rec)
                if not len(df):
                    unresolved.append({'source_file': doc['display_name'], 'reason': '表格中未识别出有效数据行'})
            except Exception as e:  # noqa: BLE001
                unresolved.append({'source_file': doc['display_name'], 'reason': f'表格解析失败：{e}'})
        elif doc.get('kind') == 'image' or (doc.get('kind') == 'pdf' and doc.get('scanned')):
            unresolved.append({'source_file': doc['display_name'],
                               'reason': '图片/扫描 PDF 需要支持视觉的多模态模型；未配置 AI 或 AI 调用失败时会走规则兜底'})
        elif doc.get('kind') in ('text', 'pdf'):
            text = doc.get('text', '')
            if not text and path.exists():
                text = read_document(path, doc['display_name']).get('text', '')
            recs = _heuristic_text_records(text, doc['display_name'])
            records.extend(recs)
            if not recs:
                unresolved.append({'source_file': doc['display_name'], 'reason': '需要 AI 阅读文字片段（未配置 AI 或规则未识别）'})
    return {'records': records, 'unresolved': unresolved, 'summary': f'规则抽取 {len(records)} 条候选记录'}


# ---------------------------------------------------------------------------
# 归一化、合并与校验
# ---------------------------------------------------------------------------
def _sources_of(raw: dict, doc_names: set[str]) -> list[dict]:
    srcs = []
    def add(file, locator, quote):
        if not file and not locator and not quote:
            return
        srcs.append({'file': str(file or ''), 'locator': str(locator or ''), 'quote': str(quote or '')[:240]})
    for s in (raw.get('sources') or []):
        if isinstance(s, dict):
            add(s.get('file') or s.get('source_file'), s.get('locator') or s.get('source_locator'), s.get('quote') or s.get('evidence_quote'))
    if not srcs:
        add(raw.get('source_file'), raw.get('source_locator'), raw.get('evidence_quote'))
    # 来源文件名必须在本次工作区里（只保留 basename，防 AI 引用系统路径）
    clean = []
    for s in srcs:
        base = Path(str(s['file']).replace('\\', '/')).name
        s['file'] = base
        if not base or base not in doc_names:
            s['missing'] = True
        clean.append(s)
    return clean


def _norm_for_match(text: str) -> str:
    s = re.sub(r'[\s,，、|｜;；:：()（）\[\]【】"\'“”‘’]+', '', str(text or '').lower())
    return s


def _quote_numbers(text: str) -> list[str]:
    """从原始摘录/原文提取完整数字（含千分位与小数），避免去空格后与中文标签数字粘连。"""
    out = []
    for m in re.findall(r'\d[\d,]*(?:\.\d+)?', str(text or '')):
        n = m.replace(',', '').rstrip('.')
        if len(n) >= 2:
            out.append(n)
    return out


def _quote_supported(quote: str, doc_text: str) -> bool:
    q = _norm_for_match(quote)
    if len(q) < 4:
        return False
    d = _norm_for_match(doc_text)
    if q in d:
        return True
    nums = _quote_numbers(quote)
    if nums:
        dnums = set(_quote_numbers(doc_text))
        return all(n in dnums for n in nums)
    toks = re.findall(r'[\u4e00-\u9fff]{2,}|[a-z0-9]{2,}', q)
    if toks:
        hit = sum(1 for t in toks if t in d)
        if hit / len(toks) >= 0.75:
            return True
    return False


def _source_entity_ok(rec: dict, src: dict, corpus: str) -> bool:
    """粗校验：来源文件文本/定位/摘录中应出现记录的公司代码或名称，以及年份。"""
    hay = _norm_for_match(' '.join(str(x or '') for x in (
        corpus, src.get('file'), src.get('locator'), src.get('quote'))))
    code = _norm_for_match(rec.get('code') or '')
    name = _norm_for_match(rec.get('name') or '')
    if code and name:
        entity_ok = code in hay or name in hay
    elif code:
        entity_ok = code in hay
    elif name:
        entity_ok = name in hay
    else:
        entity_ok = False
    if not entity_ok:
        return False
    year = str(rec.get('year') or '').strip()
    if year:
        m = re.search(r'\d{4}(?:H[12])?', year, re.I)
        if m:
            ypat = _norm_for_match(m.group(0))
            y4 = ypat[:4]
            if ypat not in hay and y4 not in hay:
                return False
    return True


def normalize_candidate(raw: dict, doc_names: set[str], doc_texts: dict[str, str | None] | None = None) -> dict:
    normalized = bool(raw.get('_already_normalized'))
    raw_unit_text = str(raw.get('unit') or '').strip()
    parsed_unit = si._parse_unit(raw_unit_text) if raw_unit_text else None
    unit_ok = bool(parsed_unit in si.UNIT_FACTOR)
    unit = parsed_unit if unit_ok else '千元'
    rate_mode = si._norm_rate_mode(raw.get('rate_unit'))
    rec = {
        'id': raw.get('id') or uuid.uuid4().hex[:10],
        'code': _norm_code(raw.get('code') or raw.get('name') or ''),
        'name': str(raw.get('name') or raw.get('code') or ''),
        'year': _norm_year(raw.get('year')),
        'mode': 'evidence',
        'unit': unit,
        'rate_unit': rate_mode,
    }
    issues = []
    for k in AMOUNT_FIELDS:
        v = raw.get(k)
        if v is None or (isinstance(v, str) and not v.strip()):
            rec[k] = None
        elif normalized:
            try:
                rec[k] = float(v)
            except Exception:
                rec[k] = None
        else:
            val = si.parse_number(v)
            rec[k] = (val * si.UNIT_FACTOR[unit]) if val is not None else None
    if normalized:
        # heuristic table path 已经用 smart_ingest 解析过披露率
        try:
            rec['disclosed_comp_rate'] = float(raw['disclosed_comp_rate']) if raw.get('disclosed_comp_rate') is not None else None
        except Exception:
            rec['disclosed_comp_rate'] = None
    else:
        rv = raw.get('disclosed_comp_rate')
        rec['disclosed_comp_rate'] = si._rate_to_decimal(rv, rate_mode) if rv not in (None, '') else None
    # 校验
    unit_missing = bool(raw.get('_unit_unknown') or raw.get('unit_missing')) or (not normalized and not unit_ok)
    if unit_missing:
        if raw_unit_text and not unit_ok:
            issues.append(f'金额单位“{raw_unit_text}”无法识别或非人民币单位，已按千元解析，请核对')
        else:
            issues.append('未标明金额单位，已按千元解析，请核对（可在编辑中按需调整数值/单位）')
    if rec.get('disclosed_comp_rate') is not None:
        try:
            rv_check = float(rec['disclosed_comp_rate'])
            if not (0.0 <= rv_check <= 1.0):
                issues.append('公司披露计提率超出 0–100% 合理范围（应按小数 0–1 解析），请核对')
        except Exception:  # noqa: BLE001
            issues.append('公司披露计提率不是有效数字，请核对')
    if not rec['year'] or _year_int(rec['year']) is None:
        issues.append('年份缺失或无法解析')
    if rec['ar_total'] is None or rec['ar_total'] <= 0:
        issues.append('应收账款合计缺失或非正数')
    six_all = all(rec.get(c) is not None for c in ['age_1y', 'age_1_2y', 'age_2_3y', 'age_3_4y', 'age_4_5y', 'age_5py'])
    has_merged = rec.get('age_3py_merged') is not None
    if six_all and has_merged:
        # 年报常同时列示“3年以上”小计与 3-4/4-5/5年以上明细：小计一致时保留六档并清空合并档
        merged_sum = sum(rec[c] for c in ['age_3_4y', 'age_4_5y', 'age_5py'])
        if abs(merged_sum - rec['age_3py_merged']) <= 2.0:
            rec['age_3py_merged'] = None
            has_merged = False
        else:
            issues.append(f'六档账龄与3年以上合并档同时存在且不一致（明细合计 {merged_sum:,.2f} vs 合并档 {rec["age_3py_merged"]:,.2f} 千元）')
    has_six = six_all and not has_merged
    has_four = all(rec.get(c) is not None for c in ['age_1y', 'age_1_2y', 'age_2_3y', 'age_3py_merged'])
    if has_six and rec['ar_total']:
        s = sum(rec[c] for c in ['age_1y', 'age_1_2y', 'age_2_3y', 'age_3_4y', 'age_4_5y', 'age_5py'])
        if abs(s - rec['ar_total']) > 2.0:
            issues.append(f'六档之和与应收合计相差 {s - rec["ar_total"]:,.2f} 千元（容差 ±2）')
    elif has_four and rec['ar_total']:
        s = sum(rec[c] for c in ['age_1y', 'age_1_2y', 'age_2_3y', 'age_3py_merged'])
        if abs(s - rec['ar_total']) > 2.0:
            issues.append(f'四档之和与应收合计相差 {s - rec["ar_total"]:,.2f} 千元（容差 ±2）')
    elif not (six_all and has_merged):
        issues.append('账龄分档不完整（需六档或 1年以内/1-2/2-3/3年以上合并 四档）')
    if not rec['code']:
        issues.append('缺少公司代码/名称')
    name_total = str(rec.get('name') or '').strip().lower()
    if name_total in ('合计', '小计', '总计', 'total', 'sum', '总计：', '合计：'):
        issues.append('合计/小计行不是公司记录，请删除或拆分公司行')
    sources = _sources_of(raw, doc_names)
    if not sources or all(s.get('missing') for s in sources):
        issues.append('缺少有效来源文件引用')
    else:
        if any(s.get('missing') for s in sources):
            issues.append('存在缺失或不在工作区的来源文件引用，请人工核对')
        if all(not str(s.get('quote') or '').strip() for s in sources):
            issues.append('缺少证据摘录，请人工核对来源')
        elif doc_texts:
            meaningful = [s for s in sources if len(_norm_for_match(s.get('quote') or '')) >= 4]
            if not meaningful:
                issues.append('缺少足够证据摘录，请人工核对来源')
            else:
                for src in meaningful:
                    if src.get('missing'):
                        continue
                    corpus = doc_texts.get(src.get('file'))
                    if corpus is None:
                        continue
                    if not _quote_supported(src['quote'], corpus):
                        issues.append(f'证据摘录未能与来源文档直接匹配（{src.get("file")}），请人工核对')
                        break
                    if not _source_entity_ok(rec, src, corpus):
                        issues.append(f'来源文件未出现该公司/年份（{src.get("file")}），请核对是否错配来源')
                        break
    try:
        conf = float(raw.get('confidence'))
        conf = max(0.0, min(1.0, conf))
    except Exception:
        conf = 0.0
    rec.update({
        'sources': sources,
        'source_file': sources[0]['file'] if sources else '',
        'source_locator': sources[0]['locator'] if sources else '',
        'evidence_quote': sources[0]['quote'] if sources else '',
        'confidence': conf,
        'notes': str(raw.get('notes') or ''),
        'issues': issues,
        'status': 'ready' if not issues else 'needs_review',
        'unit_missing': unit_missing,
        'confirmed': False,
    })
    return rec


def update_candidate(rec: dict, patch: dict, doc_names: set[str], doc_texts: dict[str, str | None] | None = None) -> dict:
    """用户在线编辑单条候选记录：保持标准化单位（千元/小数）重算校验，确认状态重置为未确认。"""
    editable = ['code', 'name', 'year', 'ar_total', 'age_1y', 'age_1_2y', 'age_2_3y', 'age_3_4y',
                'age_4_5y', 'age_5py', 'age_3py_merged', 'disclosed_comp_rate', 'actual_writeoff']
    merged = {k: rec.get(k) for k in editable + ['unit', 'rate_unit', 'confidence', 'notes']}
    for k in editable:
        if k in patch:
            v = patch[k]
            if k in AMOUNT_FIELDS or k == 'disclosed_comp_rate':
                if v is None or (isinstance(v, str) and not v.strip()):
                    merged[k] = None
                else:
                    try:
                        merged[k] = float(str(v).replace(',', '').strip())
                    except Exception:
                        merged[k] = None
            elif k == 'year':
                merged[k] = str(v or '').strip()
            else:
                merged[k] = str(v or '').strip()
    merged.update({
        'sources': rec.get('sources') or [],
        'source_file': rec.get('source_file') or '',
        'source_locator': rec.get('source_locator') or '',
        'evidence_quote': rec.get('evidence_quote') or '',
        '_already_normalized': True,
    })
    new = normalize_candidate(merged, doc_names, doc_texts)
    new['id'] = rec.get('id')
    new['notes'] = str(patch.get('notes', rec.get('notes') or ''))
    new['edited'] = True
    new['confirmed'] = False
    return new


def merge_candidates(raw_records: list[dict], doc_names: set[str], doc_texts: dict[str, str] | None = None) -> list[dict]:
    """同一公司-年份的多条候选合并字段与来源；再统一做本地校验。"""
    merged: dict[tuple[str, str], dict] = {}
    order: list[tuple[str, str]] = []
    for raw in raw_records:
        if not isinstance(raw, dict):
            continue
        rec = normalize_candidate({**raw, '_already_normalized': raw.get('_already_normalized', False)}, doc_names, doc_texts)
        key = (rec['code'], rec['year'])
        if key in merged:
            cur = merged[key]
            for k in FIELD_KEYS + ['unit', 'rate_unit']:
                if (cur.get(k) is None or cur.get(k) == '') and rec.get(k) not in (None, ''):
                    cur[k] = rec[k]
            for src in rec['sources']:
                if src not in cur['sources']:
                    cur['sources'].append(src)
            cur['confidence'] = max(cur.get('confidence', 0), rec.get('confidence', 0))
            cur['notes'] = '；'.join(x for x in [cur.get('notes'), rec.get('notes')] if x)
        else:
            merged[key] = rec
            order.append(key)
    out = []
    for key in order:
        cur = merged[key]
        # 合并后再校验一次
        recheck = normalize_candidate({
            **{k: cur.get(k) for k in FIELD_KEYS + ['unit', 'rate_unit', 'confidence', 'notes']},
            'sources': cur['sources'], 'source_file': cur['source_file'],
            'source_locator': cur['source_locator'], 'evidence_quote': cur['evidence_quote'],
            'unit_missing': cur.get('unit_missing'),
            '_already_normalized': True,
        }, doc_names, doc_texts)
        recheck['id'] = cur['id']
        out.append(recheck)
    return out


def build_doc_texts(docs: list[dict], doc_paths: dict[str, Path]) -> dict[str, str | None]:
    """供证据摘录校验用的文档文本；图片/扫描 PDF 无文本层返回 None（跳过文本比对）。"""
    out: dict[str, str | None] = {}
    for d in docs:
        name = d['display_name']
        if d.get('kind') == 'image' or (d.get('kind') == 'pdf' and d.get('scanned')):
            out[name] = None
            continue
        pth = doc_paths.get(name)
        if pth is None:
            continue
        try:
            payload = doc_for_prompt(d, pth)
            if payload.get('kind') == 'table':
                parts = []
                for sh in payload.get('sheets', []):
                    for row in sh.get('rows', []):
                        parts.append(' '.join(str(c) for c in row if str(c) != ''))
                out[name] = '\n'.join(parts)
            else:
                out[name] = str(payload.get('text') or '')
        except Exception:  # noqa: BLE001
            out[name] = ''
    return out


def extract_workspace(docs: list[dict], doc_paths: dict[str, Path], settings: dict,
                      progress=None) -> dict:
    """优先 AI 抽取；未配置或失败时回退规则抽取。返回记录、未解决项和元信息。

    progress(event_dict) 可选：用于 SSE 推送读取/调用模型/校验阶段进度。
    """
    def emit(stage: str, **data):
        if progress is not None:
            try:
                progress({'stage': stage, **data})
            except Exception:  # noqa: BLE001
                pass

    ai_ready = all((settings.get(k) or '').strip() for k in ('ai_base_url', 'ai_api_key', 'ai_model'))
    ai_error = None
    mode = 'rules'
    raw_records = []
    unresolved = []
    summary = ''
    emit('read_docs', total=len(docs), message=f'正在读取工作区 {len(docs)} 个文档…')
    if ai_ready:
        try:
            payload_docs = []
            images = []
            total_image_bytes = 0

            def add_image(filename, label, raw, suffix):
                nonlocal total_image_bytes
                if len(images) >= MAX_IMAGES:
                    return f'图像数量超过 {MAX_IMAGES} 张上限，未发送给模型'
                prepared, mime = _prepare_image(raw, suffix)
                if len(prepared) > MAX_IMAGE_BYTES:
                    return f'单图超过 {MAX_IMAGE_BYTES // 1024 // 1024}MB 上限，未发送给模型'
                if total_image_bytes + len(prepared) > MAX_TOTAL_IMAGE_BYTES:
                    return f'图像总大小超过 {MAX_TOTAL_IMAGE_BYTES // 1024 // 1024}MB 上限，未发送给模型'
                total_image_bytes += len(prepared)
                images.append({'filename': filename, 'label': label, 'mime': mime,
                               'b64': base64.b64encode(prepared).decode('ascii')})
                return None

            for i, d in enumerate(docs, 1):
                if d['display_name'] not in doc_paths:
                    continue
                pth = doc_paths[d['display_name']]
                emit('read_doc', current=i, total=len(docs),
                     message=f'读取文档 {i}/{len(docs)}：{d["display_name"]}')
                if d.get('kind') == 'image':
                    err = add_image(d['display_name'], d['display_name'], pth.read_bytes(), d.get('suffix', ''))
                    if err:
                        unresolved.append({'source_file': d['display_name'], 'reason': err})
                    else:
                        payload_docs.append(doc_for_prompt(d, pth))
                    continue
                if d.get('kind') == 'pdf' and d.get('scanned'):
                    emit('render_pdf', current=i, total=len(docs),
                         message=f'扫描 PDF 第 {i}/{len(docs)} 个：渲染页面图像…')
                    pages = _render_pdf_images(pth)
                    if not pages:
                        unresolved.append({'source_file': d['display_name'], 'reason': '扫描 PDF 未能渲染出页面图像'})
                        continue
                    added_any = False
                    for page_no, raw in pages:
                        err = add_image(d['display_name'], f'{d["display_name"]} 第 {page_no} 页', raw, '.png')
                        if err:
                            unresolved.append({'source_file': d['display_name'], 'reason': err})
                            break
                        added_any = True
                    if int(d.get('pages') or 0) > MAX_PDF_VISION_PAGES:
                        unresolved.append({'source_file': d['display_name'],
                                           'reason': f'扫描 PDF 共 {d.get("pages")} 页，仅前 {MAX_PDF_VISION_PAGES} 页送入视觉模型'})
                    if added_any:
                        payload_docs.append(doc_for_prompt(d, pth))
                    continue
                payload_docs.append(doc_for_prompt(d, pth))
            model = settings.get('ai_model') or ''
            emit('ai_request', message=f'AI（{model}）正在阅读 {len(payload_docs)} 个文档'
                                       + (f' + {len(images)} 张图像' if images else '') + ' 并抽取证据…')
            if images:
                obj = _chat(settings, payload_docs, images=images)
            else:
                obj = _chat(settings, payload_docs)
            emit('ai_parse', message='AI 已返回候选结果，开始本地校验与合并…')
            raw_list = obj.get('records') if isinstance(obj.get('records'), list) else []
            raw_records = [x for x in raw_list if isinstance(x, dict)]
            bad_n = len(raw_list) - len(raw_records)
            ai_unresolved = obj.get('unresolved') if isinstance(obj.get('unresolved'), list) else []
            unresolved = unresolved + [u for u in ai_unresolved if isinstance(u, dict)]
            if bad_n:
                unresolved.append({'source_file': 'AI输出', 'reason': f'AI 返回了 {bad_n} 条非对象记录，已忽略'})
            for fname in obj.get('_omitted_files') or []:
                unresolved.append({'source_file': str(fname), 'reason': '文档总长度超过模型输入上限，未发送给模型'})
            summary = str(obj.get('summary') or '')
            mode = 'ai'
        except Exception as e:  # noqa: BLE001
            ai_error = str(e)
            emit('ai_error', message=f'AI 抽取失败，将回退规则抽取：{ai_error}')
    if mode != 'ai':
        emit('rules', message='正在使用规则读取表格片段…')
        res = heuristic_extract(docs, doc_paths)
        raw_records = res['records']
        unresolved = res['unresolved']
        summary = res['summary']
    emit('validate', message=f'正在合并 {len(raw_records)} 条原始记录并校验账龄勾稽…')
    doc_names = {d['display_name'] for d in docs}
    doc_texts = build_doc_texts(docs, doc_paths)
    records = merge_candidates(raw_records, doc_names, doc_texts)
    ready = sum(1 for r in records if r.get('status') == 'ready')
    emit('done', message=f'完成：{len(records)} 条候选记录（通过校验 {ready} 条）',
         total_records=len(records), ready_records=ready)
    return {'mode': mode, 'ai_error': ai_error, 'records': records,
            'unresolved': unresolved, 'summary': summary}


def evidence_appendix(records: list[dict]) -> list[dict]:
    """给报告附录用的已确认证据记录（含来源列表）。"""
    out = []
    for rec in records:
        if not rec.get('confirmed'):
            continue
        out.append({
            'code': rec.get('code'), 'name': rec.get('name'), 'year': rec.get('year'),
            'disclosed_comp_rate': rec.get('disclosed_comp_rate'),
            'actual_writeoff': rec.get('actual_writeoff'),
            'confidence': rec.get('confidence'),
            'sources': rec.get('sources') or [],
            'notes': rec.get('notes') or '',
        })
    return out


def records_to_df(records: list[dict]) -> pd.DataFrame:
    """把已确认的候选记录转成 pipeline 的标准 DataFrame（金额千元、计提率小数）。"""
    rows = []
    for rec in records:
        if not rec.get('confirmed'):
            continue
        row = {k: rec.get(k) for k in ['code', 'name', 'year', 'ar_total', 'age_1y', 'age_1_2y', 'age_2_3y',
                                       'age_3_4y', 'age_4_5y', 'age_5py', 'age_3py_merged',
                                       'disclosed_comp_rate', 'actual_writeoff']}
        row['_src_row'] = len(rows) + 1
        rows.append(row)
    if not rows:
        raise ValueError('没有已确认的有效记录；请先在证据底稿中确认候选记录')
    df = pd.DataFrame(rows)
    df['code'] = df['code'].map(_norm_code)
    df['year'] = df['year'].map(_norm_year)
    return df


def ledger_summary(docs: list[dict], records: list[dict], unresolved: list[dict]) -> dict:
    confirmed = [r for r in records if r.get('confirmed')]
    ready = [r for r in records if r.get('status') == 'ready']
    review = [r for r in records if r.get('status') != 'ready']
    return {
        'doc_count': len(docs),
        'record_count': len(records),
        'ready_count': len(ready),
        'needs_review_count': len(review),
        'confirmed_count': len(confirmed),
        'unresolved_count': len(unresolved),
        'can_run': any(r.get('confirmed') and r.get('status') == 'ready' for r in records),
    }

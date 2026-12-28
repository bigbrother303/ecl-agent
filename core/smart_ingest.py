#!/usr/bin/env python3
"""智能识表：把任意格式的 Excel / CSV 读成 ECL 流水线的标准账龄数据。

两级识别：
1) AI 语义映射（OpenAI 兼容 chat/completions 接口）：把每个 sheet 的紧凑预览交给模型，
   由模型判断表头行、字段语义、金额单位、年份口径、汇总行等，返回结构化 JSON；
2) 内置规则兜底（不需要任何密钥）：启发式定位表头 + 正则/别名匹配 + 单位识别。
识别结果可在界面里手动修改映射（标准字段 → 原表列），然后重新解析。

AI 只负责“读表映射”，所有数值计算仍由 core/pipeline.py 在本地完成。
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pandas as pd

ALL_FIELDS = [
    ('code', '股票代码 / 公司标识', False),
    ('name', '公司名称', False),
    ('year', '年份 / 报告期', False),
    ('ar_total', '应收账款合计', True),
    ('age_1y', '1年以内', True),
    ('age_1_2y', '1-2年', True),
    ('age_2_3y', '2-3年', True),
    ('age_3_4y', '3-4年', True),
    ('age_4_5y', '4-5年', True),
    ('age_5py', '5年以上', True),
    ('age_3py_merged', '3年以上合并', True),
    ('disclosed_comp_rate', '公司自披露综合计提率（可选）', False),
    ('actual_writeoff', '实际核销额（可选）', False),
    ('prov_total', '坏账准备合计（可选）', False),
]
FIELD_KEYS = [f[0] for f in ALL_FIELDS]
FIELD_LABELS = {f[0]: f[1] for f in ALL_FIELDS}
AMOUNT_FIELDS = ['ar_total', 'age_1y', 'age_1_2y', 'age_2_3y', 'age_3_4y', 'age_4_5y', 'age_5py', 'age_3py_merged', 'prov_total', 'actual_writeoff']

UNIT_FACTOR = {'元': 0.001, '千元': 1.0, '万元': 10.0, '百万元': 1000.0, '亿元': 100000.0}
UNIT_ALIASES = {'元': '元', '人民币元': '元', '千元': '千元', '千': '千元', '万元': '万元', '万': '万元',
                '百万元': '百万元', '百万': '百万元', '亿元': '亿元', '亿': '亿元'}
# 注意顺序：长单位在前，避免“万元”被“元”抢先匹配
_UNIT_PATTERNS = [
    ('亿元', '亿元'), ('百万元', '百万元'), ('万元', '万元'), ('千元', '千元'),
    ('人民币元', '元'), ('million', '百万元'), ('thousand', '千元'), ('rmb', '元'), ('cny', '元'),
    ('亿', '亿元'), ('万', '万元'), ('千', '千元'), ('元', '元'),
]


def _parse_unit(text: Any) -> str | None:
    """从“万元”“人民币元”“RMB thousands”等文本里解析出标准单位；外币/无法识别返回 None。"""
    s = str(text or '').strip().lower()
    if not s:
        return None
    if any(k in s for k in ('美元', 'usd', '港币', '港元', 'hkd', '欧元', 'eur', '日元', 'jpy', '英镑', 'gbp')):
        return None
    if 'thousand' in s:
        return '千元'
    if 'million' in s:
        return '百万元'
    for key, unit in _UNIT_PATTERNS:
        if key in s:
            return unit
    return None


class AIError(Exception):
    pass


# ----------------------------------------------------------------------------
# 基础解析
# ----------------------------------------------------------------------------
def cell_str(v) -> str:
    if v is None:
        return ''
    if isinstance(v, float):
        if pd.isna(v):
            return ''
        if v.is_integer():
            return str(int(v))
        return ('%.6f' % v).rstrip('0').rstrip('.')
    s = str(v).strip()
    if s.lower() in ('nan', 'none', 'nat'):
        return ''
    return s


def parse_number(v) -> float | None:
    """把单元格转成 float；支持千分位、括号负数、百分号、单位后缀、占位符。"""
    if v is None:
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if pd.isna(v):
            return None
        return float(v)
    s = str(v).strip()
    if not s or s in ('-', '—', '–', '/', 'N/A', 'n/a', '不适用', '无', 'null', 'None'):
        return None
    s = s.replace(',', '').replace('，', '').replace(' ', '').replace('\u3000', '').replace('¥', '').replace('￥', '')
    pct = False
    if s.endswith('%') or s.endswith('％'):
        pct = True
        s = s[:-1]
    neg = False
    if s.startswith('(') and s.endswith(')'):
        neg = True
        s = s[1:-1]
    m = re.match(r'^[+-]?\d+(?:\.\d+)?', s)
    if not m:
        return None
    val = float(m.group(0))
    if neg:
        val = -val
    if pct:
        val = val / 100.0
    return val


def _amount_to_qianyuan(v, default_unit: str = '千元') -> float | None:
    """金额统一换算为千元。单元格自带单位后缀（万元/元/亿元）时优先按后缀。"""
    if v is None:
        return None
    if not isinstance(v, (int, float, bool)):
        s = str(v).strip()
        suffix_unit = None
        for prefix in ('人民币', 'RMB', 'CNY', 'rmb', 'cny'):
            if s.startswith(prefix):
                s = s[len(prefix):].strip()
        for suffix, u in [('亿元', '亿元'), ('百万元', '百万元'), ('万元', '万元'), ('千元', '千元'),
                          ('亿', '亿元'), ('万', '万元'), ('千', '千元'), ('元', '元')]:
            if s.endswith(suffix):
                suffix_unit = u
                s = s[:-len(suffix)]
                break
        n = parse_number(s)
        if n is None:
            return None
        return n * UNIT_FACTOR[(suffix_unit or default_unit)]
    n = parse_number(v)
    if n is None:
        return None
    return n * UNIT_FACTOR[default_unit]


RATE_MODES = ('auto', 'decimal', 'percent')


def _norm_rate_mode(mode) -> str:
    m = str(mode or 'auto').strip().lower()
    return m if m in RATE_MODES else 'auto'


def _rate_to_decimal(v, mode: str = 'auto') -> float | None:
    """计提率统一为小数（0.1512 表示 15.12%）。

    mode:
    - auto：带 % 一律按百分数；无 % 时 >1 视为百分数（20→0.20），≤1 视为小数（0.85→0.85=85%）
    - decimal：明确按小数写法（0.85→0.85=85%）
    - percent：明确按百分数写法（0.85→0.0085=0.85%，20→0.20=20%）；带 % 仍只除一次
    """
    if v is None:
        return None
    mode = _norm_rate_mode(mode)
    if isinstance(v, str) and ('%' in v or '％' in v):
        # parse_number 已把带百分号的字符串除以 100，这里不能再次除以 100
        return parse_number(v)
    n = parse_number(v)
    if n is None:
        return None
    if mode == 'percent':
        return n / 100.0
    if mode == 'decimal':
        return n
    if n > 1.0:  # 自动判断：>1 视为百分数写法
        n = n / 100.0
    return n


def _sniff_csv_sep(text: str) -> str:
    """从前若干行猜分隔符；按“列数一致性”评分，避免金额千分位逗号干扰。"""
    import csv as _csv
    lines = [ln for ln in text.splitlines() if ln.strip()][:30]
    if not lines:
        return ','
    best_sep, best_score = ',', (0.0, 0, 0)
    for sep in (',', '\t', ';', '|'):
        counts = []
        for ln in lines:
            try:
                n = len(next(_csv.reader([ln], delimiter=sep, quotechar='"')))
            except Exception:  # noqa: BLE001
                n = 0
            if n > 1:
                counts.append(n)
        if not counts:
            continue
        freq_map: dict[int, int] = {}
        for n in counts:
            freq_map[n] = freq_map.get(n, 0) + 1
        mode_n, freq = max(freq_map.items(), key=lambda kv: (kv[1], kv[0]))
        score = (round(freq / len(lines), 4), freq, mode_n)
        if score > best_score:
            best_sep, best_score = sep, score
    return best_sep

def read_workbook(path: str | Path) -> dict[str, pd.DataFrame]:
    """读取工作簿全部 sheet 为无表头的原始网格（自动清理全空行列）。"""
    p = Path(path)
    suffix = p.suffix.lower()
    if suffix == '.csv':
        raw_bytes = p.read_bytes()
        if raw_bytes[:2] in (b'\xff\xfe', b'\xfe\xff'):
            encodings = ('utf-16',)
        elif raw_bytes[:3] == b'\xef\xbb\xbf':
            encodings = ('utf-8-sig', 'gb18030', 'utf-8')
        else:
            encodings = ('utf-8-sig', 'utf-8', 'gb18030', 'gbk')
        df = None
        last_err = None
        for enc in encodings:
            try:
                text = raw_bytes.decode(enc)
                sep = _sniff_csv_sep(text)
                # 用 csv.reader 解析，容忍标题行/脚注行列数不一致，并保留空行以对齐 Excel 行号
                import csv
                from io import StringIO
                rows = []
                for rec_row in csv.reader(StringIO(text), delimiter=sep):
                    rows.append(rec_row)
                max_cols = max((len(r) for r in rows), default=0)
                if max_cols == 0:
                    df = pd.DataFrame()
                else:
                    padded = [r + [''] * (max_cols - len(r)) for r in rows]
                    df = pd.DataFrame(padded, dtype=object)
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                df = None
        if df is None:
            raise ValueError(f'CSV 读取失败：{last_err}')
        sheets = {'CSV': df}
    elif suffix in ('.xlsx', '.xlsm', '.xls'):
        try:
            sheets = pd.read_excel(p, sheet_name=None, header=None, dtype=object)
        except Exception as e:  # noqa: BLE001
            raise ValueError(f'Excel 读取失败：{e}（旧版 .xls 请另存为 .xlsx）')
    else:
        raise ValueError('仅支持 .xlsx / .xlsm / .xls / .csv 文件')
    out: dict[str, pd.DataFrame] = {}
    for name, df in sheets.items():
        # 只去掉全空列，保留空行：行号需与 Excel 实际行号一致（供表头行/错误行回溯）
        df = df.dropna(axis=1, how='all')
        if df.empty or df.dropna(how='all').empty:
            continue
        out[str(name)] = df.reset_index(drop=True)
    if not out:
        raise ValueError('工作簿里没有找到任何非空数据')
    return out


def guess_header_row(raw: pd.DataFrame) -> int:
    """启发式：前 25 行里选出最像表头的一行（返回 1-based 行号）。"""
    best_i, best_score = 1, -1e9
    for i in range(min(25, len(raw))):
        row = raw.iloc[i].tolist()
        texts = [cell_str(c) for c in row if cell_str(c)]
        if not texts:
            continue
        text_like = 0
        num_like = 0
        for c in texts:
            if parse_number(c) is not None and not re.search(r'[\u4e00-\u9fff]', c):
                num_like += 1
            else:
                text_like += 1
        uniq = len(set(texts))
        score = text_like * 2 + uniq - num_like * 1.5 - i * 0.05
        if score > best_score:
            best_i, best_score = i + 1, score
    return best_i


def _truncate(v, n=40) -> str:
    s = cell_str(v).replace('\n', ' ').strip()
    return s[:n] + ('…' if len(s) > n else '')


def profile_sheets(sheets: dict[str, pd.DataFrame]) -> list[dict]:
    """把工作簿变成给 AI 和人看的紧凑预览（限制行列数量，控制 token）。"""
    profiles = []
    for name, raw in list(sheets.items())[:6]:
        hdr = guess_header_row(raw)
        n_rows, n_cols = raw.shape
        n_cols_show = min(n_cols, 20)
        n_rows_show = min(len(raw), 15)
        grid = [[_truncate(raw.iat[r, c], 36) for c in range(n_cols_show)] for r in range(n_rows_show)]
        col_stats = []
        for c in range(min(n_cols, 25)):
            vals = [raw.iat[r, c] for r in range(hdr, len(raw)) if cell_str(raw.iat[r, c])]
            nums = [parse_number(v) for v in vals]
            nums = [x for x in nums if x is not None]
            col_stats.append({
                'index': c,
                'header_guess': _truncate(raw.iat[hdr - 1, c], 30) if hdr - 1 < len(raw) else '',
                'non_empty': len(vals),
                'numeric_ratio': round(len(nums) / len(vals), 2) if vals else 0,
                'sample': [_truncate(v, 24) for v in vals[:3]],
            })
        profiles.append({
            'name': name,
            'n_rows': int(n_rows),
            'n_cols': int(n_cols),
            'header_row_guess': int(hdr),
            'preview_rows': grid,
            'column_stats': col_stats,
        })
    return profiles


# ----------------------------------------------------------------------------
# 规则兜底
# ----------------------------------------------------------------------------
def _match_header(text: str) -> str | None:
    h = re.sub(r'\s+', '', str(text or ''))
    if not h:
        return None
    h = h.replace('（', '(').replace('）', ')').replace('—', '-').replace('–', '-').replace('~', '-').replace('～', '-').replace('至', '-')
    # 账龄分档
    if '3年以上' in h and '合并' in h:
        return 'age_3py_merged'
    if re.search(r'^3年以上(\(合并\))?(.]|$)', h) or h in ('3年以上', '三年以上', '3年以上(含3年)'):
        return 'age_3py_merged'
    if re.search(r'5年以上|五年以上', h):
        return 'age_5py'
    if re.search(r'4-5年|四到五年|4到5年', h):
        return 'age_4_5y'
    if re.search(r'3-4年|三到四年|3到4年', h):
        return 'age_3_4y'
    if re.search(r'2-3年|二到三年|2到3年', h):
        return 'age_2_3y'
    if re.search(r'1-2年|一到二年|1到2年|1-2年', h):
        return 'age_1_2y'
    if re.search(r'1年以内|1年以下|1年内|一年以内|0-1年|1年及以内', h):
        return 'age_1y'
    # 核销 / 披露率 / 坏账准备
    if '实际核销' in h or '本期核销' in h or '核销额' in h or '核销金额' in h or h == '核销':
        return 'actual_writeoff'
    if '自披露' in h or '综合计提率' in h or '综合计提比例' in h or '综合坏账准备计提率' in h:
        return 'disclosed_comp_rate'
    if '披露' in h and any(k in h for k in ('计提率', '计提比例', '坏账准备率', '比例', '率')):
        return 'disclosed_comp_rate'
    if '坏账准备' in h and ('合计' in h or '期末' in h or '余额' in h or h == '坏账准备' or '总计' in h):
        return 'prov_total'
    # 应收账款合计
    if '应收账款' in h and not ('账龄' in h and '合计' not in h):
        if any(k in h for k in ('合计', '期末', '余额', '总额', '净额', '原值', '总计')) or h in ('应收账款', '应收账款账面余额'):
            return 'ar_total'
    if h in ('应收合计', '应收总额', '应收账款合计', '期末余额', '合计', '账面余额', '期末数'):
        return 'ar_total'
    # 代码/名称/年份
    if ('代码' in h and '股票' not in h and '证券' not in h) or '股票代码' in h or '证券代码' in h or h in ('代码', '标的代码', '公司代码'):
        return 'code'
    if any(k in h for k in ('公司名称', '客户名称', '企业名称', '单位名称', '债务人', '公司简称', '证券简称')) or h in ('名称', '公司', '简称', '客户'):
        return 'name'
    if any(k in h for k in ('年份', '年度', '报告期', '会计期间', '所属期')) or h in ('期间', '年', '报告年度'):
        return 'year'
    # ---- 英文表头兜底（不接 AI 也能读常见英文报表）----
    hl = re.sub(r'\s+', ' ', str(text or '').strip().lower())
    hl = hl.replace('_', ' ').replace('–', '-').replace('—', '-')
    if not hl:
        return None
    # 核销 / 披露率 / 坏账准备
    if re.search(r'write\s*-?\s*offs?|written\s*-?\s*off|actual\s+write', hl):
        return 'actual_writeoff'
    if re.search(r'(allowance|provision|ecl|bad\s*debt|credit\s*loss)\s*(rate|ratio|%)|coverage\s*ratio|ecl\s*ratio', hl):
        return 'disclosed_comp_rate'
    if re.search(r'allowance|provision\s*(balance|for)|bad\s*debt\s*provision|provision\b', hl) and not re.search(r'aging|ageing|bucket|maturity', hl):
        return 'prov_total'
    # 应收账款合计
    if re.search(r'accounts?\s+receivable|trade\s+receivables?|receivables?|\bar\b|\bar\s*(total|gross)| receivable', hl):
        return 'ar_total'
    # 代码 / 名称 / 年份
    if re.search(r'ticker|stock\s*code|symbol|company\s*code|sec\s*code|security\s*code', hl):
        return 'code'
    if re.search(r'company\s*name|customer\s*name|debtor|^company$|^customer$|entity\s*name|issuer', hl):
        return 'name'
    if re.search(r'^(fiscal\s*)?year$|report(ing)?\s*(year|period|date)|fiscal\s*year|^period$|^year[/\s(]', hl):
        return 'year'
    # 账龄分档
    if re.search(r'(over|more\s+than|above|>=?)\s*5\s*y|5\s*\+?\s*y(ea)?rs?\b.*(over|more|plus)|^5\s*\+?\s*y', hl):
        return 'age_5py'
    if re.search(r'(over|more\s+than|above|>=?)\s*3\s*y|3\s*\+?\s*y(ea)?rs?\b.*(over|more|plus)|^3\s*\+?\s*y', hl):
        return 'age_3py_merged'
    if re.search(r'4\s*(?:-|to|~|–)\s*5\s*y', hl):
        return 'age_4_5y'
    if re.search(r'3\s*(?:-|to|~|–)\s*4\s*y', hl):
        return 'age_3_4y'
    if re.search(r'2\s*(?:-|to|~|–)\s*3\s*y', hl):
        return 'age_2_3y'
    if re.search(r'1\s*(?:-|to|~|–)\s*2\s*y', hl):
        return 'age_1_2y'
    if re.search(r'(within|less\s+than|up\s*to|below|<=?)\s*(1|one)\s*y|0\s*(?:-|to|~)\s*1\s*y|^1\s*y(ea)?r?\b|1\s*y(ea)?r?\s*(or\s*less|and\s*below)', hl):
        return 'age_1y'
    return None


def _detect_unit(raw: pd.DataFrame, header_row: int, header_labels: list[str]) -> str:
    # 1) 显式 “单位：万元” 字样
    for r in range(min(len(raw), max(header_row + 1, 6))):
        for c in range(raw.shape[1]):
            s = cell_str(raw.iat[r, c])
            m = re.search(r'单位\s*[:：]?\s*(?:人民币)?\s*(亿元|百万元|万元|千元|元)', s)
            if m:
                return UNIT_ALIASES[m.group(1)]
    # 2) 表头里带单位（如 营业收入（万元）、1年以内_千元）
    for h in header_labels:
        hs = str(h or '')
        # 避免“元”命中“单元”“单元测试”等无关词
        if '元' in hs and not re.search(r'(亿元|百万元|万元|千元|人民币元|[（(\[\s_]元\s*[）)\]\s_]?$)', hs):
            continue
        u = _parse_unit(hs)
        if u:
            return u
    # 3) 不猜测金额量级：无法可靠区分元/万元时返回空，由调用方默认千元并提示用户手动确认
    return ''


def _guess_default_year(raw: pd.DataFrame, hdr: int) -> str | None:
    # 标题/表头附近出现“2024年”之类文字时，作为整表默认年份
    for r in range(min(hdr - 1 + 2, len(raw))):
        for c in range(raw.shape[1]):
            s = cell_str(raw.iat[r, c])
            m = re.search(r'((?:19|20)\d{2})\s*年', s)
            if m:
                return m.group(1)
    return None


def heuristic_mapping(sheets: dict[str, pd.DataFrame]) -> dict:
    """规则兜底：在前 25 行里找最像表头的一行（兼容多级表头/前置标题行）。"""
    best = None
    for name, raw in list(sheets.items())[:6]:
        if raw.empty:
            continue
        n_try = min(25, len(raw))
        guess = guess_header_row(raw)
        for hdr in range(1, n_try + 1):
            labels = [cell_str(raw.iat[hdr - 1, c]) for c in range(raw.shape[1])]
            cols: dict[str, int] = {}
            for idx, lab in enumerate(labels):
                key = _match_header(lab)
                if key and key not in cols:
                    cols[key] = idx
            if 'ar_total' not in cols:
                continue
            # 表格字段完整性 + 数据行数 + 靠近猜测表头行
            score = len(cols) * 2
            if any(k in cols for k in ('age_1y', 'age_1_2y', 'age_2_3y', 'age_3py_merged')):
                score += 1.5
            if 'code' in cols or 'name' in cols:
                score += 0.8
            page_rows = sum(1 for r in range(hdr, len(raw)) if any(cell_str(raw.iat[r, c]) for c in cols.values()))
            score += min(page_rows, 50) * 0.1
            if hdr == guess:
                score += 0.4
            score -= (hdr - 1) * 0.01
            if best is None or score > best['_score']:
                unit = _detect_unit(raw, hdr, labels)
                default_year = _guess_default_year(raw, hdr)
                best = {
                    'sheet': name, 'header_row': hdr, 'unit': unit or '千元', 'unit_guessed': not bool(unit),
                    'rate_unit': 'auto',
                    'default_year': default_year, 'columns': cols, '_score': score,
                    'source': 'rules', 'confidence': None,
                    'notes': '使用内置规则识别表头与字段，可在下方手动调整映射',
                }
    if best is None:
        first = next(iter(sheets.items()))
        hdr = guess_header_row(first[1])
        best = {'sheet': first[0], 'header_row': hdr, 'unit': '千元', 'unit_guessed': True,
                'rate_unit': 'auto',
                'default_year': None, 'columns': {}, '_score': 0, 'source': 'rules', 'confidence': None,
                'notes': '未能自动识别应收账款字段，请手动指定列映射'}
    best.pop('_score', None)
    return best


# ----------------------------------------------------------------------------
# AI 语义映射
# ----------------------------------------------------------------------------
AI_SYSTEM_PROMPT = """你是财务报表结构化专家。用户会把一个 Excel/CSV 工作簿的若干 sheet 预览（前几行原始网格 + 每列统计）交给你。
请判断：哪个 sheet 是“应收账款账龄/坏账准备/ECL”数据表，表头在第几行，每一列对应什么标准字段，金额单位是什么，年份怎么取，哪些行要跳过。

标准字段（columns 的 key 只能用这些，没有的字段不要出现）：
- code: 股票代码/公司代码/公司标识列
- name: 公司名称列
- year: 年份/报告期列（如 2024、2024年、2024-12-31、2024H1）
- ar_total: 应收账款合计/账面余额/期末余额（必需）
- age_1y: 1年以内账龄余额
- age_1_2y: 1-2年账龄余额
- age_2_3y: 2-3年账龄余额
- age_3_4y: 3-4年账龄余额
- age_4_5y: 4-5年账龄余额
- age_5py: 5年以上账龄余额
- age_3py_merged: 3年以上合并档（只有“3年以上”而没有拆 3-4/4-5/5年以上 时使用）
- disclosed_comp_rate: 公司自披露综合计提率/坏账准备计提比例（可选）
- actual_writeoff: 实际核销额（可选）
- prov_total: 坏账准备合计/期末余额（可选）

注意：
1) columns 的 value 用 0-based 列号（整数）；表头是“原始网格”里的第 header_row 行（1-based）。
2) 数字单位 unit 只能是 "元" / "千元" / "万元" / "亿元" 之一；表头或标题没写明时按数值量级推断。
3) 若年份不在某一列（例如整张表都是 2024 年），把 year 省略并在 default_year 填 "2024"；若能从标题/前几行看出年份，也填进 default_year。
4) 报表常有“合计/小计/总计”汇总行、脚注行，请在 skip_row_patterns 里给出要跳过的文本模式（如 ["合计","小计","总计","注："]）。
5) 如果预览里完全没有应收账款/账龄相关数据，sheet 填 null，并在 notes 说明原因。
6) 只输出一个 JSON 对象，不要 markdown 代码块，不要解释。"""

AI_OUTPUT_HINT = """请严格输出如下 JSON 结构（不要 markdown 代码块；columns 的 value 是 0-based 列号，不映射的字段设为 null；"sheet" 填预览中的 sheet 原名，找不到合适表时填 null）：
{
  "sheet": "Sheet1",
  "header_row": 1,
  "unit": "千元",
  "default_year": null,
  "columns": {
    "code": 0, "name": 1, "year": 2, "ar_total": 3,
    "age_1y": 4, "age_1_2y": 5, "age_2_3y": 6, "age_3_4y": 7, "age_4_5y": 8, "age_5py": 9,
    "age_3py_merged": null, "disclosed_comp_rate": null, "actual_writeoff": null, "prov_total": null
  },
  "skip_row_patterns": ["合计", "小计", "总计"],
  "confidence": 0.9,
  "notes": "简短中文说明识别依据与不确定点"
}"""


def ai_map(profiles: list[dict], settings: dict) -> dict:
    """调用 OpenAI 兼容接口做语义字段映射；失败抛出 AIError。"""
    base_url = (settings.get('ai_base_url') or '').strip()
    api_key = (settings.get('ai_api_key') or '').strip()
    model = (settings.get('ai_model') or '').strip()
    if not base_url or not api_key or not model:
        raise AIError('AI 接口未配置完整（需要 Base URL、API Key、模型名）')
    # 控制体积
    slim = []
    for p in profiles[:6]:
        slim.append({
            'name': p['name'], 'n_rows': p['n_rows'], 'n_cols': p['n_cols'],
            'header_row_guess': p['header_row_guess'],
            'preview_rows': p['preview_rows'][:12],
            'column_stats': p['column_stats'][:20],
        })
    user_msg = '工作簿 sheet 预览如下（JSON）：\n' + json.dumps(slim, ensure_ascii=False) + '\n\n' + AI_OUTPUT_HINT
    payload = {
        'model': model,
        'temperature': 0,
        'messages': [
            {'role': 'system', 'content': AI_SYSTEM_PROMPT},
            {'role': 'user', 'content': user_msg},
        ],
    }
    url = _chat_url(base_url)
    data = _post_json(url, api_key, payload, timeout=90, with_json_format=True)
    content = ''
    try:
        content = data['choices'][0]['message']['content'] or ''
    except Exception as e:  # noqa: BLE001
        raise AIError(f'AI 返回格式异常：{e}') from e
    obj = _extract_json(content)
    if not isinstance(obj, dict):
        raise AIError('AI 未能返回合法 JSON 映射')
    if not obj.get('sheet'):
        raise AIError(str(obj.get('notes') or '该表未识别到应收账款/账龄数据'))
    raw_cols = obj.get('columns') or {}
    if isinstance(raw_cols, list):  # 少数模型会返回 [{field, index}] 数组
        raw_cols = {str(x.get('field')): x.get('index') for x in raw_cols if isinstance(x, dict)}
    columns: dict = {}
    if isinstance(raw_cols, dict):
        for k, v in raw_cols.items():
            k = str(k).strip()
            if k in FIELD_KEYS and v is not None and str(v).strip() != '' and str(v).strip().lower() != 'null':
                columns[k] = v
    unit = _parse_unit(obj.get('unit'))
    # 缩小 sheet 名与预览的差异（大小写/空格/截断）
    sheet_ret = str(obj['sheet']).strip()
    names = [p['name'] for p in profiles]
    if sheet_ret not in names:
        cand = [n for n in names if n.strip().lower() == sheet_ret.lower()]
        if not cand:
            cand = [n for n in names if sheet_ret.lower() in n.lower() or n.lower() in sheet_ret.lower()]
        sheet_ret = cand[0] if cand else sheet_ret
    # 表头行
    try:
        hdr = int(obj.get('header_row') or 1)
    except Exception:  # noqa: BLE001
        hdr = 1
    hdr = max(1, hdr)
    # 置信度归一化到 0~1
    conf = obj.get('confidence')
    try:
        conf = float(conf)
        conf = max(0.0, min(1.0, conf))
    except Exception:  # noqa: BLE001
        conf = None
    # 跳过行模式
    skips = obj.get('skip_row_patterns')
    if isinstance(skips, str):
        skips = re.split(r'[,，;；、]', skips)
    if not isinstance(skips, list):
        skips = []
    skips = [str(x).strip() for x in skips if str(x).strip()] or ['合计', '小计', '总计']
    dy = obj.get('default_year')
    dy = str(dy).strip() if dy not in (None, '', 'null', 'None') else None
    return {
        'sheet': sheet_ret,
        'header_row': hdr,
        'unit': unit or '千元',
        'unit_guessed': unit is None,
        'rate_unit': _norm_rate_mode(obj.get('rate_unit')),
        'default_year': dy,
        'columns': columns,
        'skip_row_patterns': skips,
        'confidence': conf,
        'notes': str(obj.get('notes') or ''),
        'source': 'ai',
    }


def _chat_url(base_url: str) -> str:
    u = base_url.strip().rstrip('/')
    if u.endswith('/chat/completions'):
        return u
    # 已带版本段（/v1、/v4 等，如 DeepSeek / OpenAI / 智谱 v4 / Ollama / vLLM）
    if re.search(r'/v\d+[a-z0-9]*$', u, re.I):
        return u + '/chat/completions'
    # 大多数 OpenAI 兼容服务都接受 /v1/chat/completions
    return u + '/v1/chat/completions'


def _url_origin(url: str) -> tuple:
    u = urllib.parse.urlsplit(url or '')
    port = u.port
    if port is None:
        port = 443 if u.scheme.lower() == 'https' else 80 if u.scheme.lower() == 'http' else None
    return (u.scheme.lower(), (u.hostname or '').lower(), port)


class _SameHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    """拒绝跨 origin（协议/主机/端口任一变化）重定向，避免 API Key 被转发。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _url_origin(req.full_url) != _url_origin(newurl):
            raise urllib.error.HTTPError(newurl, code, '拒绝跨域重定向以保护 API Key', headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(str(url)).hostname or '').lower()
        return host in ('127.0.0.1', 'localhost', '::1')
    except Exception:  # noqa: BLE001
        return False


def make_opener(url: str, same_host_redirect: bool = False):
    handlers = []
    if _is_loopback_url(url):
        # 本机接口/本地模型不应经过 HTTP_PROXY/HTTPS_PROXY
        handlers.append(urllib.request.ProxyHandler({}))
    if same_host_redirect:
        handlers.append(_SameHostRedirectHandler())
    return urllib.request.build_opener(*handlers)


def _post_json(url: str, api_key: str, payload: dict, timeout: int = 60, with_json_format: bool = False):
    opener = make_opener(url, same_host_redirect=True)

    def do_request(body: dict):
        req = urllib.request.Request(
            url, data=json.dumps(body).encode('utf-8'),
            headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {api_key}'},
            method='POST')
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw_bytes = resp.read(2_000_001)
                if len(raw_bytes) > 2_000_000:
                    raise AIError('AI 接口返回内容过大（上限 2MB）')
                raw = raw_bytes.decode('utf-8', 'replace')
        except urllib.error.HTTPError as e:
            detail = ''
            try:
                detail = e.read(2_000_000).decode('utf-8', 'replace')[:300]
            except Exception:  # noqa: BLE001
                pass
            raise AIError(f'AI 接口返回 HTTP {e.code}：{detail}') from e
        except urllib.error.URLError as e:
            raise AIError(f'无法连接 AI 接口（{url}）：{e.reason}') from e
        except Exception as e:  # noqa: BLE001
            raise AIError(f'调用 AI 接口失败：{e}') from e
        try:
            return json.loads(raw)
        except Exception as e:  # noqa: BLE001
            raise AIError(f'AI 接口返回了非 JSON 内容：{raw[:200]}') from e

    if with_json_format:
        body = dict(payload)
        body['response_format'] = {'type': 'json_object'}
        try:
            return do_request(body)
        except AIError as e:
            # 部分兼容服务不支持 response_format，去掉后重试一次
            if 'HTTP 400' in str(e) or 'HTTP 422' in str(e):
                return do_request(payload)
            raise
    return do_request(payload)


def _extract_json(text: str):
    s = text.strip()
    if s.startswith('```'):
        s = re.sub(r'^```(?:json)?\s*', '', s)
        s = re.sub(r'\s*```$', '', s)
    try:
        return json.loads(s)
    except Exception:  # noqa: BLE001
        pass
    start = s.find('{')
    end = s.rfind('}')
    if start >= 0 and end > start:
        try:
            return json.loads(s[start:end + 1])
        except Exception:  # noqa: BLE001
            pass
    return None


def test_ai(settings: dict) -> tuple[bool, str]:
    base_url = (settings.get('ai_base_url') or '').strip()
    api_key = (settings.get('ai_api_key') or '').strip()
    model = (settings.get('ai_model') or '').strip()
    if not base_url or not api_key or not model:
        return False, '请先填写 Base URL、API Key 和模型名'
    payload = {'model': model, 'temperature': 0, 'max_tokens': 8,
               'messages': [{'role': 'user', 'content': 'ping'}]}
    try:
        data = _post_json(_chat_url(base_url), api_key, payload, timeout=25, with_json_format=False)
        if not isinstance(data, dict):
            return False, f'接口返回的不是 JSON 对象：{str(data)[:200]}'
        if data.get('choices'):
            return True, '连接成功，模型可用'
        return False, f'接口返回异常：{str(data)[:200]}'
    except AIError as e:
        return False, str(e)


# ----------------------------------------------------------------------------
# 应用映射
# ----------------------------------------------------------------------------
def _col_letters_to_idx(s: str) -> int | None:
    """Excel 列字母 → 0-based 索引：A→0、B→1、AA→26。"""
    if not re.fullmatch(r'[A-Za-z]{1,3}', s):
        return None
    n = 0
    for ch in s.upper():
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _resolve_col(val, headers: list[str], ncols: int) -> int | None:
    if val is None:
        return None
    if isinstance(val, int) and not isinstance(val, bool):
        return val if 0 <= val < ncols else None
    if isinstance(val, float) and val.is_integer():
        return _resolve_col(int(val), headers, ncols)
    s = str(val).strip()
    if s.isdigit():
        i = int(s)
        return i if 0 <= i < ncols else None
    for i, h in enumerate(headers):
        if str(h).strip() == s and s:
            return i
    # 允许带 _千元 之类后缀的宽松匹配（要求长度≥2，避免单字母误配）
    if len(s) >= 2:
        for i, h in enumerate(headers):
            hs = str(h).strip()
            if s and hs and (s in hs or hs in s):
                return i
    # AI 偶尔返回 Excel 列字母（如 D）
    idx = _col_letters_to_idx(s)
    if idx is not None and 0 <= idx < ncols:
        return idx
    return None


def _row_is_total(candidates: list[str], patterns: list) -> bool:
    """候选标识文本（公司名/代码/前几列）是否命中合计/小计等跳过模式。"""
    norm_pats = [re.sub(r'\s+', '', str(p)) for p in patterns if str(p).strip()]
    if not norm_pats:
        return False
    for raw in candidates:
        t = re.sub(r'\s+', '', str(raw or ''))
        if not t:
            continue
        for p in norm_pats:
            if t == p or re.match(r'^' + re.escape(p) + r'[:：\-—_（(]', t):
                return True
    return False


def apply_mapping(sheets: dict[str, pd.DataFrame], mapping: dict) -> tuple[pd.DataFrame, dict]:
    """按映射把原始网格解析成标准 DataFrame；返回 (df, info)。"""
    sheet = mapping.get('sheet') or next(iter(sheets.keys()))
    if sheet not in sheets:
        raise ValueError(f'找不到 sheet：{sheet}')
    raw = sheets[sheet]
    try:
        header_row = int(mapping.get('header_row') or 1)
    except Exception:
        header_row = 1
    header_row = max(1, min(header_row, len(raw)))
    headers = [cell_str(raw.iat[header_row - 1, c]) for c in range(raw.shape[1])]
    unit = _parse_unit(mapping.get('unit')) or UNIT_ALIASES.get(str(mapping.get('unit') or '千元'), '千元')
    if unit not in UNIT_FACTOR:
        unit = '千元'
    rate_mode = _norm_rate_mode(mapping.get('rate_unit'))
    raw_default_year = mapping.get('default_year')
    default_year = _norm_year_text(raw_default_year) if raw_default_year not in (None, '', 'None', 'null') else None
    default_year = default_year or None
    col_map: dict[str, int] = {}
    for k, v in (mapping.get('columns') or {}).items():
        if k not in FIELD_KEYS:
            continue
        idx = _resolve_col(v, headers, raw.shape[1])
        if idx is not None:
            col_map[k] = idx
    skip_patterns = mapping.get('skip_row_patterns') or ['合计', '小计', '总计']
    if isinstance(skip_patterns, str):
        skip_patterns = re.split(r'[,，;；、]', skip_patterns)
    warnings: list[str] = []
    if mapping.get('unit_guessed'):
        warnings.append(f'表内未明确标注金额单位，已按「{unit}」解析；如原表单位为元/万元/亿元，请在映射面板切换后重新解析')
    records = []
    skipped = 0
    for r in range(header_row, len(raw)):
        vals_text = [cell_str(raw.iat[r, c]) for c in range(raw.shape[1])]
        non_empty = [x for x in vals_text if x]
        if not non_empty:
            continue
        code_txt = vals_text[col_map['code']] if 'code' in col_map else ''
        name_txt = vals_text[col_map['name']] if 'name' in col_map else ''
        skip_candidates = [code_txt, name_txt] + vals_text[:3]
        if _row_is_total(skip_candidates, skip_patterns):
            skipped += 1
            continue
        rec: dict = {}
        for k, idx in col_map.items():
            v = raw.iat[r, idx]
            if k in AMOUNT_FIELDS:
                rec[k] = _amount_to_qianyuan(v, unit)
            elif k == 'disclosed_comp_rate':
                rec[k] = _rate_to_decimal(v, rate_mode)
            elif k == 'year':
                rec[k] = _norm_year_text(v)
            else:
                rec[k] = cell_str(v)
        # 判断是否是有意义的数据行
        has_amount = any(rec.get(k) is not None for k in AMOUNT_FIELDS if k in rec)
        has_ident = bool(rec.get('code') or rec.get('name'))
        if not has_amount:
            # 说明行/标题行/空行（没有任何金额）跳过
            skipped += 1
            continue
        if not has_amount and not has_ident:
            skipped += 1
            continue
        if not rec.get('year'):
            rec['year'] = default_year or ''
        if not rec.get('code') and rec.get('name'):
            rec['code'] = rec['name']
        if rec.get('code') and not rec.get('name'):
            rec['name'] = rec['code']
        if not rec.get('code') and not rec.get('name'):
            rec['code'] = f'ROW{r + 1}'
            rec['name'] = f'第{r + 1}行'
        rec['_src_row'] = r + 1  # 1-based 原表行号，便于回溯错误位置
        records.append(rec)
    cols_order = [k for k in FIELD_KEYS if any(k in rec for rec in records)]
    if records:
        cols_order = cols_order + ['_src_row']
    elif col_map:
        cols_order = list(col_map.keys())
    df = pd.DataFrame(records, columns=cols_order)
    if not col_map:
        warnings.append('未识别到标准字段，请在映射面板中手动选择对应列')
    if 'ar_total' not in col_map:
        warnings.append('未映射「应收账款合计」列，暂无法计算 ECL')
    if not any(k in col_map for k in ['age_1y', 'age_3py_merged']):
        warnings.append('未映射账龄分档列（1年以内 / 3年以上合并等），暂无法计算迁徙率')
    if any(rec.get('year') == '' for rec in records) and records:
        warnings.append('部分行没有年份，请在映射面板填写「默认年份」或映射年份列')
    info = {
        'sheet': sheet,
        'header_row': header_row,
        'unit': unit,
        'rate_unit': rate_mode,
        'default_year': default_year,
        'header_labels': headers,
        'columns': {k: {'index': idx, 'header': headers[idx] if idx < len(headers) else ''} for k, idx in col_map.items()},
        'n_rows': len(df),
        'skipped_rows': skipped,
        'warnings': warnings,
    }
    return df, info


def _norm_year_text(v) -> str:
    try:
        from .pipeline import _norm_year
    except ImportError:  # 直接脚本运行时的兜底
        from pipeline import _norm_year  # type: ignore
    return _norm_year(v)


def diagnose(df: pd.DataFrame, info: dict) -> dict:
    """判断当前解析结果是否足够跑 ECL 流水线，并列出缺失项。"""
    cols = set(df.columns)
    missing = []
    if 'ar_total' not in cols:
        missing.append('应收账款合计')
    has_six = all(c in cols for c in ['age_1y', 'age_1_2y', 'age_2_3y', 'age_3_4y', 'age_4_5y', 'age_5py'])
    has_merged = all(c in cols for c in ['age_1y', 'age_1_2y', 'age_2_3y', 'age_3py_merged'])
    if not (has_six or has_merged):
        missing.append('账龄分档（六档齐全，或 1年以内/1-2年/2-3年/3年以上合并 四档）')
    if len(df) == 0:
        missing.append('有效数据行')
    ready = not missing
    return {
        'ready': ready,
        'missing': missing,
        'has_six': has_six,
        'has_merged': has_merged,
        'row_count': len(df),
        'fields_found': [k for k in FIELD_KEYS if k in cols],
        'warnings': info.get('warnings', []),
    }


def preview_records(df: pd.DataFrame, n: int = 6) -> list[dict]:
    recs = []
    for _, r in df.head(n).iterrows():
        d = {}
        for k in FIELD_KEYS:
            if k in df.columns:
                v = r.get(k)
                if isinstance(v, float):
                    if pd.isna(v):
                        v = None
                    else:
                        v = round(v, 4)
                elif v is not None and not isinstance(v, (str, int, float, bool)):
                    v = str(v)
                d[k] = v
        recs.append(d)
    return recs


def _jsonable_profile(profiles: list[dict]) -> list[dict]:
    return profiles


def ingest_file(path: str | Path, settings: dict | None = None, mapping: dict | None = None) -> dict:
    """入口：读取任意 Excel/CSV → 结构化标准数据。

    返回 dict: {df, mapping, info, diagnosis, preview, profiles, mode, ai_error, source_file}
    """
    settings = settings or {}
    sheets = read_workbook(path)
    profiles = profile_sheets(sheets)
    ai_error = None
    mode = 'manual' if mapping else None
    if mapping is None:
        ai_ready = bool((settings.get('ai_base_url') or '').strip() and (settings.get('ai_api_key') or '').strip() and (settings.get('ai_model') or '').strip())
        if ai_ready:
            try:
                mapping = ai_map(profiles, settings)
                mode = 'ai'
            except Exception as e:  # noqa: BLE001
                ai_error = str(e)
                mapping = None
        if mapping is None:
            mapping = heuristic_mapping(sheets)
            mode = 'rules'
    mapping = dict(mapping)
    if mode == 'manual':
        mapping['source'] = 'manual'
        mapping['notes'] = '手动字段映射；修改后可再次点击「按当前映射重新解析」'
        mapping['confidence'] = None
        mapping.setdefault('rate_unit', 'auto')
        mapping.setdefault('skip_row_patterns', ['合计', '小计', '总计'])
    # 若 AI 给的 sheet 不在工作簿里，尽量按名称模糊匹配，否则回退第一个 sheet
    if mapping.get('sheet') not in sheets:
        want = str(mapping.get('sheet') or '').strip().lower()
        cand = [n for n in sheets if n.strip().lower() == want] or [n for n in sheets if want and want in n.strip().lower()]
        mapping['sheet'] = cand[0] if cand else next(iter(sheets.keys()))
    df, info = apply_mapping(sheets, mapping)
    diag = diagnose(df, info)
    # AI 结果不可用而规则可用时，自动回退规则
    if mode == 'ai' and not diag['ready']:
        h_mapping = heuristic_mapping(sheets)
        h_df, h_info = apply_mapping(sheets, h_mapping)
        h_diag = diagnose(h_df, h_info)
        if h_diag['ready'] or h_diag['row_count'] > diag['row_count']:
            ai_error = (ai_error or '') + ('；' if ai_error else '') + 'AI 映射未覆盖必需字段，已回退内置规则'
            mapping, df, info, diag = h_mapping, h_df, h_info, h_diag
            mode = 'rules'
    return {
        'df': df,
        'mapping': mapping,
        'info': info,
        'diagnosis': diag,
        'preview': preview_records(df),
        'profiles': profiles,
        'mode': mode,
        'ai_error': ai_error,
        'file_name': Path(path).name,
    }

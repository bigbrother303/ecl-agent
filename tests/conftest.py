"""pytest 公共夹具与回归比对工具。

测试全部在临时目录 / 内存中运行，不会写入或修改仓库里的 data/、outputs/、配置。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

GOLDEN = json.loads((Path(__file__).resolve().parent / 'golden.json').read_text(encoding='utf-8'))

# 与老版本共有的结果字段（新增的 disclosed_source 等扩展字段不参与回归哈希）
OLD_KEYS = [
    'code', 'name', 'year', 'mode', 'ar_total', 'm', 'h', 'm0_rate', 'm1_rate',
    'forward_factor', 'beta', 't', 'r2', 'n_years', 'hist_mean_rate', 'disclosed_rate',
    'disclosed_page', 'actual_writeoff', 'industry_avg_rate',
    'diff_m0_vs_disclosed_pp', 'diff_m1_vs_disclosed_pp', 'diff_histmean_vs_disclosed_pp',
    'diff_m0_vs_histmean_pp', 'diff_m0_vs_industry_pp',
]


def canon(v):
    if isinstance(v, float):
        return round(v, 10)
    if isinstance(v, list):
        return [canon(x) for x in v]
    if isinstance(v, dict):
        return {k: canon(v[k]) for k in sorted(v)}
    return v


def hash_results(results: list[dict]) -> str:
    rows = [{k: canon(r.get(k)) for k in OLD_KEYS} for r in results]
    s = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(s.encode('utf-8')).hexdigest()


def hash_errors(errors: list[dict]) -> str:
    rows = [{k: canon(e.get(k)) for k in ('row', 'code', 'year', 'error')} for e in errors]
    s = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(s.encode('utf-8')).hexdigest()


# ---------------------------------------------------------------------------
# 测试数据构造
# ---------------------------------------------------------------------------
def save_xlsx(path: Path, rows: list[list], sheet: str = '输入数据') -> Path:
    """把二维数组原样写成 xlsx（不做表头处理、不丢空行）。"""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    for row in rows:
        ws.append(list(row))
    wb.save(path)
    return path


def make_six_age_rows(rows: list[dict], with_code: bool = True, with_name: bool = True) -> list[list]:
    header = []
    if with_code:
        header.append('股票代码')
    if with_name:
        header.append('公司名称')
    header += ['年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上']
    out = [header]
    for r in rows:
        line = []
        if with_code:
            line.append(r.get('code', ''))
        if with_name:
            line.append(r.get('name', ''))
        line += [r['year'], r['ar_total'], r['age_1y'], r['age_1_2y'], r['age_2_3y'],
                 r['age_3_4y'], r['age_4_5y'], r['age_5py']]
        out.append(line)
    return out


# ---------------------------------------------------------------------------
# HTTP 帮助函数
# ---------------------------------------------------------------------------
def multipart_file(filename: str, content: bytes):
    boundary = '----ECLAgentTestBoundary7MA4YWxkTrZu0gW'
    head = (
        f'--{boundary}\r\n'
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f'Content-Type: application/octet-stream\r\n\r\n'
    ).encode('utf-8')
    tail = f'\r\n--{boundary}--\r\n'.encode('utf-8')
    return head + content + tail, f'multipart/form-data; boundary={boundary}'


def http_request(url: str, data: bytes | None = None, headers: dict | None = None, method: str | None = None, timeout: int = 40):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def http_json(url: str, payload=None, method: str | None = None, headers: dict | None = None):
    data = None
    h = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode('utf-8')
        h.setdefault('Content-Type', 'application/json')
    code, body, _ = http_request(url, data=data, headers=h, method=method or ('POST' if data is not None else 'GET'))
    try:
        return code, json.loads(body.decode('utf-8'))
    except Exception:
        return code, body.decode('utf-8', 'replace')


def collect_sse(url: str, timeout: float = 40) -> list[dict]:
    events: list[dict] = []
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode('utf-8', 'replace').strip()
            if not line or line.startswith(':'):
                continue
            if line.startswith('data:'):
                ev = json.loads(line[5:].strip())
                events.append(ev)
                if ev.get('stage') in ('finished', 'error'):
                    break
                if ev.get('stage') is None and 'error' in ev:
                    break
    return events


HIST_COLS = ['股票代码', '公司名称', '年份', '应收账款合计_千元', '1年以内_千元', '1-2年_千元',
             '2-3年_千元', '3-4年_千元', '4-5年_千元', '5年以上_千元', '3年以上合并_千元']


@pytest.fixture
def sample_template_copy(tmp_path) -> Path:
    dst = tmp_path / '输入模板.xlsx'
    shutil.copy(ROOT / 'data' / '输入模板.xlsx', dst)
    return dst


@pytest.fixture(scope='module')
def _history_frames(tmp_path_factory):
    tmp = tmp_path_factory.mktemp('hist')
    hist = pd.read_csv(ROOT / 'data' / '历史账龄库.csv', encoding='utf-8-sig')
    num = hist[hist['年份'].astype(str).str.fullmatch(r'\d{4}')][HIST_COLS]
    p_num = tmp / 'history_numeric.xlsx'
    num.to_excel(p_num, index=False, sheet_name='历史库')
    p_all = tmp / 'history_all.xlsx'
    hist[HIST_COLS].to_excel(p_all, index=False, sheet_name='历史库')
    return p_num, p_all


@pytest.fixture
def history_numeric_xlsx(_history_frames) -> Path:
    return _history_frames[0]


@pytest.fixture
def history_all_xlsx(_history_frames) -> Path:
    return _history_frames[1]


@pytest.fixture
def api_server(tmp_path, monkeypatch):
    """起一个隔离的本地服务：临时工作目录/配置/输出，避免污染仓库。"""
    import app.server as srv

    work = tmp_path / 'work'
    out = work / 'outputs'
    uploads = out / 'uploads'
    logs = work / 'logs'
    for d in (out, uploads, logs):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(srv, 'WORK_DIR', work)
    monkeypatch.setattr(srv, 'OUT_DIR', out)
    monkeypatch.setattr(srv, 'UPLOAD_DIR', uploads)
    monkeypatch.setattr(srv, 'HISTORY_FILE', out / 'history.json')
    monkeypatch.setattr(srv, 'CONFIG_FILE', work / 'ecl_agent_config.json')
    monkeypatch.setattr(srv, 'LOG_DIR', logs)
    monkeypatch.setattr(srv, '_delayed_exit', lambda: None)
    from core import local_llm as _llm
    _llm.reset_state()
    with srv.JOBS_LOCK:
        srv.JOBS.clear()

    httpd = ThreadingHTTPServer(('127.0.0.1', 0), srv.Handler)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        yield {
            'srv': srv, 'port': port, 'base': f'http://127.0.0.1:{port}',
            'work': work, 'out': out, 'uploads': uploads, 'config': work / 'ecl_agent_config.json',
        }
    finally:
        httpd.shutdown()
        httpd.server_close()
        _llm.reset_state()
        with srv.JOBS_LOCK:
            srv.JOBS.clear()


def multipart_files(files: list[tuple[str, bytes]]):
    """Build a multipart/form-data body with multiple file parts under field 'file'."""
    boundary = '----ECLAgentMultiBoundary7MA4YWxkTrZu0gW'
    chunks = []
    for filename, content in files:
        chunks.append((
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f'Content-Type: application/octet-stream\r\n\r\n'
        ).encode('utf-8') + content + b'\r\n')
    chunks.append(f'--{boundary}--\r\n'.encode('utf-8'))
    return b''.join(chunks), f'multipart/form-data; boundary={boundary}'

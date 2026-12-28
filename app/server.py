#!/usr/bin/env python3
"""ECL Agent 本地服务端（仅绑定 127.0.0.1）。

功能：
- 静态界面（web/）
- 任意 Excel/CSV 上传 → AI/规则识表 → 字段映射可手动修正
- 真实流水线执行 + SSE 实时进度（供前端画布展示每个 Agent 的状态与数据流）
- 交付物下载、历史记录、AI 接口配置、打开输出目录、退出程序
"""
from __future__ import annotations

import csv
import json
import math
import mimetypes
import os
import platform
import queue
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from email.parser import BytesParser
from email.policy import default as email_default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

IS_WIN = platform.system() == 'Windows'
IS_MAC = platform.system() == 'Darwin'

# ---------------------------------------------------------------------------
# 路径：资源目录（只读）与工作目录（可写，绿色版就在 exe 旁边）
# ---------------------------------------------------------------------------
FROZEN = bool(getattr(sys, 'frozen', False))
if FROZEN:
    RES_DIR = Path(getattr(sys, '_MEIPASS', Path(sys.executable).resolve().parent))
    WORK_DIR = Path(sys.executable).resolve().parent
else:
    RES_DIR = Path(__file__).resolve().parent.parent
    WORK_DIR = RES_DIR

# 保证工作目录可写，不可写时退化到用户目录
def _pick_work_dir(preferred: Path) -> Path:
    try:
        (preferred / 'outputs').mkdir(parents=True, exist_ok=True)
        probe = preferred / 'outputs' / '.write_test'
        probe.write_text('ok', encoding='utf-8')
        probe.unlink()
        return preferred
    except Exception:  # noqa: BLE001
        alt = Path.home() / '.ecl-agent'
        (alt / 'outputs').mkdir(parents=True, exist_ok=True)
        return alt


WORK_DIR = _pick_work_dir(WORK_DIR)


def _read_app_version() -> str:
    for p in (RES_DIR / 'VERSION', Path(__file__).resolve().parent.parent / 'VERSION'):
        try:
            if p.is_file():
                v = p.read_text(encoding='utf-8').strip()
                if v:
                    return v
        except Exception:  # noqa: BLE001
            pass
    return '0.0.0'


APP_VERSION = _read_app_version()
CORE_DIR = RES_DIR / 'core'
WEB_DIR = RES_DIR / 'web'
DATA_DIR = RES_DIR / 'data'
for _p in (RES_DIR,):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from core import advice as ecl_advice  # noqa: E402
from core import backtest as ecl_backtest  # noqa: E402
from core import local_llm as ecl_local_llm  # noqa: E402
from core import pipeline as ecl_pipeline  # noqa: E402
from core import smart_ingest  # noqa: E402
from core import workspace as ecl_workspace  # noqa: E402

OUT_DIR = WORK_DIR / 'outputs'
UPLOAD_DIR = OUT_DIR / 'uploads'
HISTORY_FILE = OUT_DIR / 'history.json'
CONFIG_FILE = WORK_DIR / 'ecl_agent_config.json'
LOG_DIR = WORK_DIR / 'logs'
for _d in (OUT_DIR, UPLOAD_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)

DEFAULT_SETTINGS = {
    'ai_base_url': 'https://api.deepseek.com/v1',
    'ai_api_key': '',
    'ai_model': 'deepseek-chat',
}

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
HISTORY_LOCK = threading.Lock()
WORKSPACE_LOCK = threading.Lock()
LAST_RESULT_LOCK = threading.Lock()
LAST_RESULT: dict = {'data': None}
WORKSPACE_EXTRACT_LOCK = threading.Lock()
SAMPLE_DIR = DATA_DIR / 'workspace_samples'


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def sanitize(obj):
    """递归转成可 JSON 序列化的纯 Python 对象（NaN/Inf → None）。"""
    if obj is None or isinstance(obj, (str, bool, int)):
        return obj
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if isinstance(obj, dict):
        return {str(k): sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [sanitize(v) for v in obj]
    if isinstance(obj, Path):
        return str(obj)
    # numpy / pandas 标量
    if hasattr(obj, 'item'):
        try:
            return sanitize(obj.item())
        except Exception:  # noqa: BLE001
            pass
    if hasattr(obj, 'to_dict'):
        try:
            return sanitize(obj.to_dict())
        except Exception:  # noqa: BLE001
            pass
    try:
        if obj != obj:  # NaN-like
            return None
    except Exception:  # noqa: BLE001
        pass
    return str(obj)


def jdumps(obj) -> str:
    return json.dumps(sanitize(obj), ensure_ascii=False, allow_nan=False)


def load_settings() -> dict:
    settings = dict(DEFAULT_SETTINGS)
    try:
        if CONFIG_FILE.exists():
            data = json.loads(CONFIG_FILE.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                for k in DEFAULT_SETTINGS:
                    if k in data and isinstance(data[k], str):
                        settings[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    return settings


def _url_origin(url: str) -> tuple[str, str, int | None]:
    try:
        u = urllib.parse.urlsplit((url or '').strip())
        port = u.port
        if port is None:
            port = 443 if u.scheme.lower() == 'https' else 80 if u.scheme.lower() == 'http' else None
        return (u.scheme.lower(), (u.hostname or '').lower(), port)
    except Exception:  # noqa: BLE001
        return ('', '', None)


def public_settings(settings: dict | None = None) -> dict:
    """返回可给前端/接口看的设置：绝不回传 API Key 明文，只给是否已配置。"""
    s = load_settings() if settings is None else settings
    return {
        'ai_base_url': s.get('ai_base_url', ''),
        'ai_model': s.get('ai_model', ''),
        'ai_api_key_set': bool((s.get('ai_api_key') or '').strip()),
    }


def _atomic_write_text(path: Path, text: str, mode: int | None = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    try:
        tmp.write_text(text, encoding='utf-8')
        if mode is not None:
            try:
                os.chmod(tmp, mode)
            except Exception:  # noqa: BLE001
                pass
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:  # noqa: BLE001
            pass


def save_settings(settings: dict):
    clean = {k: str(settings.get(k) or '') for k in DEFAULT_SETTINGS}
    _atomic_write_text(CONFIG_FILE, json.dumps(clean, ensure_ascii=False, indent=2), mode=0o600)


def load_history() -> list[dict]:
    try:
        if HISTORY_FILE.exists():
            data = json.loads(HISTORY_FILE.read_text(encoding='utf-8'))
            if isinstance(data, list):
                return data
    except Exception:  # noqa: BLE001
        pass
    return []


def append_history(rec: dict):
    with HISTORY_LOCK:
        hist = load_history()
        hist.insert(0, sanitize(rec))
        hist = hist[:30]
        try:
            _atomic_write_text(HISTORY_FILE, json.dumps(hist, ensure_ascii=False, indent=1))
        except Exception:  # noqa: BLE001
            pass


def _workspace_dirs() -> tuple[Path, Path]:
    ws_dir = OUT_DIR / 'workspace'
    docs_dir = UPLOAD_DIR / 'workspace'
    ws_dir.mkdir(parents=True, exist_ok=True)
    docs_dir.mkdir(parents=True, exist_ok=True)
    return ws_dir, docs_dir


def _empty_workspace() -> dict:
    return {'docs': [], 'records': [], 'unresolved': [], 'mode': None, 'ai_error': None,
            'summary': '', 'updated_at': None}


def load_workspace() -> dict:
    ws_dir, _ = _workspace_dirs()
    f = ws_dir / 'workspace.json'
    try:
        if f.exists():
            data = json.loads(f.read_text(encoding='utf-8'))
            if isinstance(data, dict) and isinstance(data.get('docs'), list) and isinstance(data.get('records'), list):
                state = _empty_workspace()
                state.update(data)
                return state
    except Exception:  # noqa: BLE001
        pass
    return _empty_workspace()


def save_workspace(state: dict):
    ws_dir, _ = _workspace_dirs()
    state['updated_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    _atomic_write_text(ws_dir / 'workspace.json', json.dumps(sanitize(state), ensure_ascii=False, indent=1))


def _doc_paths(state: dict) -> dict[str, Path]:
    _, docs_dir = _workspace_dirs()
    out = {}
    for d in state.get('docs', []):
        if d.get('stored'):
            out[d['display_name']] = docs_dir / d['stored']
    return out


def _public_doc(d: dict) -> dict:
    keys = ['file_id', 'display_name', 'suffix', 'kind', 'size', 'sha256', 'uploaded_at', 'truncated']
    return {k: d.get(k) for k in keys}


def workspace_payload(state: dict) -> dict:
    docs = state.get('docs', [])
    records = state.get('records', [])
    unresolved = state.get('unresolved', [])
    return {
        'ok': True,
        'docs': [_public_doc(d) for d in docs],
        'records': records,
        'unresolved': unresolved,
        'mode': state.get('mode'),
        'ai_error': state.get('ai_error'),
        'summary': state.get('summary') or '',
        'summary_counts': ecl_workspace.ledger_summary(docs, records, unresolved),
        'updated_at': state.get('updated_at'),
    }


def _unique_name(name: str, existing: set[str]) -> str:
    stem, suffix = Path(name).stem, Path(name).suffix
    cand = name
    n = 2
    while cand in existing:
        cand = f'{stem} ({n}){suffix}'
        n += 1
    return cand


def _store_workspace_file(filename: str, data: bytes, existing_names: set[str]) -> dict:
    name = safe_name(filename)
    suffix = Path(name).suffix.lower()
    if suffix not in ecl_workspace.ALLOWED_SUFFIXES:
        raise ValueError('不支持的文件类型：' + (suffix or name))
    if not data:
        raise ValueError('文件为空：' + name)
    if len(data) > 30 * 1024 * 1024:
        raise ValueError('单个文件超过 30MB：' + name)
    _, docs_dir = _workspace_dirs()
    display = _unique_name(name, existing_names)
    stored = f'{uuid.uuid4().hex[:8]}_{display}'
    stored_path = docs_dir / stored
    stored_path.write_bytes(data)
    doc = ecl_workspace.read_document(stored_path, display_name=display)
    doc['stored'] = stored
    doc.pop('sheets', None)
    doc.pop('text', None)
    return doc


def _backtest_files() -> tuple[Path, Path]:
    out = OUT_DIR / 'backtests'
    out.mkdir(parents=True, exist_ok=True)
    return OUT_DIR / 'backtest_latest.json', out


def load_backtest_latest():
    latest, _ = _backtest_files()
    try:
        if latest.exists():
            return json.loads(latest.read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001
        pass
    return None


def prepare_workspace_job(state: dict) -> dict:
    df = ecl_workspace.records_to_df(state.get('records', []))
    job_id = uuid.uuid4().hex[:12]
    cols = list(df.columns)
    has_six = all(c in cols for c in ecl_pipeline.AGE_COLS) and df[[c for c in ecl_pipeline.AGE_COLS if c in cols]].notna().any().any()
    has_merged = all(c in cols for c in ['age_1y', 'age_1_2y', 'age_2_3y', 'age_3py_merged'])
    info = {
        'sheet': '证据底稿', 'header_row': 1, 'unit': '千元', 'rate_unit': 'auto',
        'default_year': None, 'header_labels': cols, 'columns': {},
        'n_rows': int(len(df)), 'skipped_rows': 0,
        'warnings': [f'来自证据工作区：{len(df)} 条已确认记录；AI 抽取结果已人工确认，数值由本地代码校验'],
    }
    diag = {
        'ready': True, 'missing': [], 'has_six': bool(has_six), 'has_merged': bool(has_merged),
        'row_count': int(len(df)),
        'fields_found': [k for k in [f[0] for f in smart_ingest.ALL_FIELDS] if k in cols],
        'warnings': info['warnings'],
    }
    res = {
        'df': df, 'file_name': f'证据工作区（{len(df)} 条已确认记录）',
        'evidence': ecl_workspace.evidence_appendix(state.get('records', [])),
        'mapping': {'sheet': '证据底稿', 'header_row': 1, 'unit': '千元', 'rate_unit': 'auto',
                    'default_year': None, 'columns': {}, 'source': 'workspace',
                    'unit_guessed': False, 'confidence': None,
                    'notes': '来自证据工作区已确认底稿', 'skip_row_patterns': []},
        'info': info, 'diagnosis': diag,
        'preview': smart_ingest.preview_records(df),
        'profiles': [], 'mode': 'workspace', 'ai_error': None,
        'prefer_input': True,
    }
    payload = ingest_to_payload(job_id, res)
    with JOBS_LOCK:
        JOBS[job_id] = {'id': job_id, 'path': OUT_DIR / 'workspace.json', 'result': res,
                        'created': time.time(), 'running': False}
        if len(JOBS) > 20:
            for old in sorted(JOBS.values(), key=lambda j: j['created'])[:-20]:
                JOBS.pop(old['id'], None)
    return payload


def log_error(msg: str):
    try:
        with open(LOG_DIR / 'server.log', 'a', encoding='utf-8') as f:
            f.write(f'[{time.strftime("%Y-%m-%d %H:%M:%S")}] {msg}\n')
    except Exception:  # noqa: BLE001
        pass


def recover_local_llm():
    try:
        ecl_local_llm.recover_stale(WORK_DIR, settings_loader=load_settings, settings_saver=save_settings)
    except Exception:  # noqa: BLE001
        pass


def safe_name(name: str) -> str:
    base = Path(str(name)).name
    return ''.join(ch for ch in base if ch not in '\\/:*?"<>|') or 'upload.xlsx'


def ingest_to_payload(job_id: str, res: dict) -> dict:
    info = dict(res['info'])
    mapping = dict(res['mapping'])
    info['header_labels'] = info.get('header_labels') or []
    clean_mapping = {
        'sheet': mapping.get('sheet'),
        'header_row': mapping.get('header_row'),
        'unit': mapping.get('unit'),
        'rate_unit': mapping.get('rate_unit') or 'auto',
        'default_year': mapping.get('default_year'),
        'columns': mapping.get('columns') or {},
        'source': mapping.get('source'),
        'unit_guessed': bool(mapping.get('unit_guessed')),
        'confidence': mapping.get('confidence'),
        'notes': mapping.get('notes') or '',
        'skip_row_patterns': mapping.get('skip_row_patterns') or ['合计', '小计', '总计'],
    }
    profiles = []
    for p in res.get('profiles', []):
        profiles.append({
            'name': p['name'], 'n_rows': p['n_rows'], 'n_cols': p['n_cols'],
            'header_row_guess': p['header_row_guess'],
            'preview_rows': p['preview_rows'],
            'column_stats': p.get('column_stats', []),
        })
    return {
        'ok': True,
        'job_id': job_id,
        'file_name': res['file_name'],
        'mode': res['mode'],
        'ai_error': res['ai_error'],
        'mapping': clean_mapping,
        'info': info,
        'diagnosis': res['diagnosis'],
        'preview': res['preview'],
        'profiles': profiles,
        'fields': [{'key': k, 'label': lab, 'required': req} for k, lab, req in smart_ingest.ALL_FIELDS],
    }


def prepare_job_from_path(path: Path, display_name: str | None = None, mapping: dict | None = None) -> dict:
    job_id = uuid.uuid4().hex[:12]
    settings = load_settings()
    res = smart_ingest.ingest_file(path, settings=settings, mapping=mapping)
    payload = ingest_to_payload(job_id, res)
    if display_name:
        payload['file_name'] = display_name
        res['file_name'] = display_name
    with JOBS_LOCK:
        JOBS[job_id] = {'id': job_id, 'path': path, 'result': res, 'created': time.time(), 'running': False}
        # 只保留最近 20 个任务，避免内存无限增长
        if len(JOBS) > 20:
            for old in sorted(JOBS.values(), key=lambda j: j['created'])[:-20]:
                JOBS.pop(old['id'], None)
    return payload


def _history_codes() -> set[str]:
    """预置历史账龄库里的公司代码集合（用于提示哪些公司会走行业回退）。"""
    codes: set[str] = set()
    try:
        with open(DATA_DIR / '历史账龄库.csv', 'r', encoding='utf-8-sig', newline='') as f:
            for row in csv.DictReader(f):
                c = str(row.get('股票代码') or '').strip()
                if c:
                    codes.add(c.zfill(6) if c.isdigit() else c)
    except Exception:  # noqa: BLE001
        pass
    return codes


def _norm_code(v) -> str:
    s = str(v if v is not None else '').strip()
    if s.endswith('.0') and s[:-2].isdigit():
        s = s[:-2]
    return s.zfill(6) if s.isdigit() else s


def run_job_worker(job: dict, q: 'queue.Queue'):
    """在后台线程中运行真实流水线，并把事件放进队列供 SSE 推送。"""
    def cb(ev: dict):
        q.put(dict(ev))

    try:
        res = job['result']
        df = res['df']
        warnings = list(res['info'].get('warnings', []))
        # 提示行业回退：不在历史库里的公司只能拿到行业迁徙率基准，不是公司自身迁徙率
        try:
            known = _history_codes()
            input_codes = {_norm_code(c) for c in df['code'].tolist()} if 'code' in df.columns else set()
            unknown = [c for c in input_codes if c and c not in known and not c.startswith('ROW')]
            if unknown:
                shown = '、'.join(unknown[:5]) + (' 等' if len(unknown) > 5 else '')
                warnings.append(f'{len(unknown)} 家公司（{shown}）不在预置历史账龄库中：如输入包含该公司多年数据，将使用其自身迁徙率；否则按行业同档中位数回退。披露对比仅在表内提供披露率列或判分参考库收录时显示')
        except Exception:  # noqa: BLE001
            pass
        meta = {
            'file_name': res['file_name'],
            'mode': res['mode'],
            'sheet': res['info'].get('sheet'),
            'header_row': res['info'].get('header_row'),
            'unit': res['info'].get('unit'),
            'source': (res['mapping'] or {}).get('source'),
            'ai_error': res.get('ai_error'),
            'warnings': warnings,
        }
        if res.get('evidence'):
            meta['evidence'] = res['evidence']
        q.put({'stage': 'run', 'status': 'running', 'message': f'开始运行：{res["file_name"]}'})
        out = ecl_pipeline.run_pipeline(job['path'], out_dir=OUT_DIR, base=RES_DIR,
                                        progress=cb, prepared_df=df, meta=meta,
                                        prefer_input=bool(res.get('prefer_input', False)))
        outputs = {k: (Path(v).name if v else None) for k, v in out['outputs'].items()}
        meta['warnings'] = warnings
        if out['n_valid'] > 0 and len(out['results']) < out['n_valid']:
            warnings.append(f'有 {out["n_valid"] - len(out["results"])} 行通过校验但未进入盲算（年份无法解析或口径不完整），请检查年份及账龄列')
        if not outputs.get('docx'):
            warnings.append('Word 报告生成失败，请查看运行日志')
        if not outputs.get('pptx'):
            warnings.append('PPT 汇报生成失败，请查看运行日志')
        summary = []
        for r in out['results']:
            summary.append({
                'code': r.get('code'), 'name': r.get('name'), 'year': r.get('year'),
                'mode': r.get('mode'), 'm0_rate': r.get('m0_rate'), 'm1_rate': r.get('m1_rate'),
                'disclosed_rate': r.get('disclosed_rate'), 'disclosed_source': r.get('disclosed_source'),
                'diff_m0_vs_disclosed_pp': r.get('diff_m0_vs_disclosed_pp'),
                'actual_writeoff': r.get('actual_writeoff'),
            })
        rec = {
            'id': uuid.uuid4().hex[:8],
            'timestamp': out['timestamp'],
            'file_name': res['file_name'],
            'mode': res['mode'],
            'n_input': out['n_input'],
            'n_valid': out['n_valid'],
            'n_errors': len(out['errors']),
            'warnings': warnings,
            'outputs': outputs,
            'summary': summary[:50],
        }
        append_history(rec)
        final_result = {
            'timestamp': out['timestamp'], 'n_input': out['n_input'], 'n_valid': out['n_valid'],
            'errors': sanitize(out['errors']), 'results': sanitize(out['results']),
            'outputs': outputs, 'meta': meta,
        }
        job['final_result'] = final_result
        with LAST_RESULT_LOCK:
            LAST_RESULT['data'] = final_result
        q.put({'stage': 'finished', 'ok': True, 'result': final_result})
    except Exception as e:  # noqa: BLE001
        log_error('run_job_worker error:\n' + traceback.format_exc())
        q.put({'stage': 'error', 'message': str(e), 'detail': traceback.format_exc()[-1500:]})
    finally:
        job['running'] = False
        q.put(None)


# ---------------------------------------------------------------------------
# HTTP Handler
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = 'ECLAgent/' + APP_VERSION

    def log_message(self, fmt, *args):  # 安静日志
        pass

    # ---------- helpers ----------
    def _send(self, code: int, body: bytes = b'', ctype: str = 'application/json; charset=utf-8', extra: dict | None = None):
        try:
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self._write_security_headers()
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _write_security_headers(self):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Security-Policy', "frame-ancestors 'none'")
        self.send_header('Referrer-Policy', 'no-referrer')

    def _json(self, obj, code: int = 200):
        self._send(code, jdumps(obj).encode('utf-8'))

    def _read_json_body(self) -> dict:
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except Exception:  # noqa: BLE001
            length = 0
        raw = self.rfile.read(min(length, 2_000_000)) if length > 0 else b'{}'
        try:
            data = json.loads(raw.decode('utf-8'))
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _host_ok(self) -> bool:
        """只接受本机 Host，防止 DNS rebinding 用外部域名指向 127.0.0.1。"""
        host = self.headers.get('Host', '')
        try:
            name = urllib.parse.urlsplit('//' + host).hostname
        except Exception:  # noqa: BLE001
            return False
        return name in ('127.0.0.1', 'localhost', '::1')

    def _origin_ok(self) -> bool:
        """防跨站表单静默提交：有 Origin 时必须是本机来源。"""
        if not self._host_ok():
            return False
        origin = self.headers.get('Origin', '')
        if origin:
            try:
                o = urllib.parse.urlparse(origin)
                if o.hostname not in ('127.0.0.1', 'localhost', '::1'):
                    return False
                host = (self.headers.get('Host', '') or '').strip().lower()
                if o.netloc.lower() != host:
                    return False
            except Exception:  # noqa: BLE001
                return False
        if self.headers.get('Sec-Fetch-Site', '').lower() == 'cross-site':
            return False
        return True

    def _serve_file(self, path: Path, download_name: str | None = None):
        if not path.is_file():
            return self._send(404, b'not found', 'text/plain; charset=utf-8')
        ctype = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
        if path.suffix.lower() in ('.html', '.js', '.css', '.svg', '.json', '.md', '.txt'):
            ctype = {'.html': 'text/html; charset=utf-8', '.js': 'application/javascript; charset=utf-8',
                     '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml', '.json': 'application/json; charset=utf-8',
                     '.md': 'text/markdown; charset=utf-8', '.txt': 'text/plain; charset=utf-8'}.get(path.suffix.lower(), ctype)
        extra = {}
        if download_name:
            extra['Content-Disposition'] = "attachment; filename*=UTF-8''" + urllib.parse.quote(download_name)
        self._send(200, path.read_bytes(), ctype, extra)

    # ---------- GET ----------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            # 顶层页面导航到首页允许（浏览器新标签页/外部链接可能带 Sec-Fetch-Site: cross-site）；
            # 其余跨站请求（API、iframe、子资源、SSE 抽取流）一律拒绝，防止跨站触发本地副作用。
            cross_site = self.headers.get('Sec-Fetch-Site', '').lower() == 'cross-site'
            if not self._host_ok() or (cross_site and path not in ('/', '/index.html')):
                return self._json({'ok': False, 'error': '仅允许本机界面访问'}, 403)
            if path in ('/', '/index.html'):
                return self._serve_file(WEB_DIR / 'index.html')
            if path.startswith('/static/'):
                rel = path[len('/static/'):]
                p = (WEB_DIR / rel).resolve()
                if not p.is_relative_to(WEB_DIR.resolve()):
                    return self._send(403, b'forbidden', 'text/plain')
                return self._serve_file(p)
            if path == '/favicon.ico':
                return self._send(204)
            if path == '/api/meta':
                return self._json({
                    'ok': True, 'app': 'ECL-Agent', 'version': APP_VERSION,
                    'platform': platform.system(), 'work_dir': str(WORK_DIR),
                    'has_sample': (DATA_DIR / '输入模板.xlsx').exists(),
                })
            if path == '/api/settings':
                return self._json({'ok': True, 'settings': public_settings()})
            if path == '/api/history':
                return self._json({'ok': True, 'history': load_history()})
            if path == '/api/workspace':
                return self._json(workspace_payload(load_workspace()))
            if path == '/api/workspace/extract/stream':
                return self._handle_workspace_extract_stream()
            if path == '/api/backtest':
                return self._json({'ok': True, 'result': load_backtest_latest()})
            if path == '/api/local-llm':
                return self._json({'ok': True, **ecl_local_llm.status(WORK_DIR, RES_DIR)})
            if path == '/api/download':
                name = (qs.get('name') or [''])[0]
                base = OUT_DIR.resolve()
                p = (OUT_DIR / name).resolve()
                if not p.is_relative_to(base) or not p.is_file():
                    return self._send(404, b'not found', 'text/plain; charset=utf-8')
                rel = p.relative_to(base)
                if (any(part in ('uploads', 'workspace') for part in rel.parts)
                        or p.suffix.lower() not in ('.xlsx', '.docx', '.pptx', '.md', '.txt', '.csv')
                        or p.name in ('history.json', 'backtest_latest.json')):
                    return self._send(404, b'not found', 'text/plain; charset=utf-8')
                return self._serve_file(p, download_name=p.name)
            if path == '/api/run/stream':
                return self._handle_sse(qs)
            return self._send(404, b'not found', 'text/plain; charset=utf-8')
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as e:  # noqa: BLE001
            log_error('GET error:\n' + traceback.format_exc())
            return self._json({'ok': False, 'error': str(e)}, 500)

    # ---------- POST ----------
    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if not self._origin_ok():
                return self._json({'ok': False, 'error': '拒绝跨站请求（仅允许本机界面调用）'}, 403)
            if path == '/api/models/import':
                return self._handle_model_import()
            if path == '/api/advice/run':
                return self._handle_advice_run()
            if path == '/api/local-llm/start':
                return self._handle_local_llm_start()
            if path == '/api/local-llm/stop':
                return self._handle_local_llm_stop()
            if path == '/api/workspace/upload':
                return self._handle_workspace_upload()
            if path == '/api/workspace/extract':
                return self._handle_workspace_extract()
            if path == '/api/workspace/confirm':
                return self._handle_workspace_confirm()
            if path == '/api/workspace/record/update':
                return self._handle_workspace_record_update()
            if path == '/api/workspace/record/delete':
                return self._handle_workspace_record_delete()
            if path == '/api/workspace/run':
                return self._handle_workspace_run()
            if path == '/api/workspace/clear':
                return self._handle_workspace_clear()
            if path == '/api/workspace/sample':
                return self._handle_workspace_sample()
            if path == '/api/backtest/run':
                return self._handle_backtest_run()
            if path == '/api/upload':
                return self._handle_upload()
            if path == '/api/sample':
                return self._handle_sample()
            if path == '/api/remap':
                body = self._read_json_body()
                job_id = body.get('job_id')
                mapping = body.get('mapping')
                with JOBS_LOCK:
                    job = JOBS.get(job_id)
                if not job:
                    return self._json({'ok': False, 'error': '任务不存在或已过期，请重新上传文件'})
                try:
                    payload = prepare_job_from_path(job['path'], display_name=job['result']['file_name'], mapping=mapping)
                    return self._json(payload)
                except Exception as e:  # noqa: BLE001
                    return self._json({'ok': False, 'error': str(e)})
            if path == '/api/settings':
                body = self._read_json_body()
                cur = load_settings()
                new_base = cur['ai_base_url']
                if 'ai_base_url' in body and isinstance(body['ai_base_url'], str):
                    new_base = body['ai_base_url'].strip()
                clear_key = body.get('clear_ai_api_key') is True
                key_in = body.get('ai_api_key', '').strip() if isinstance(body.get('ai_api_key'), str) else ''
                # 更换接口地址的主机/协议/端口时，禁止把旧 Key 静默带到新地址；清空 Base URL 视为关闭 AI 接口
                if (new_base and not clear_key and not key_in
                        and _url_origin(cur['ai_base_url']) != _url_origin(new_base)
                        and (cur.get('ai_api_key') or '').strip()):
                    return self._json({'ok': False, 'error': '更换 Base URL 主机后请重新填写 API Key（原 Key 不会转发到新地址），或勾选清除已保存 Key'})
                for k in ('ai_base_url', 'ai_model'):
                    if k in body and isinstance(body[k], str):
                        cur[k] = body[k].strip()
                if key_in:
                    cur['ai_api_key'] = key_in
                elif clear_key:
                    cur['ai_api_key'] = '' 
                save_settings(cur)
                return self._json({'ok': True, 'settings': public_settings(cur)})
            if path == '/api/settings/test':
                body = self._read_json_body()
                cur = load_settings()
                new_base = cur['ai_base_url']
                if 'ai_base_url' in body and isinstance(body['ai_base_url'], str) and body['ai_base_url'].strip():
                    new_base = body['ai_base_url'].strip()
                key_in = body.get('ai_api_key', '').strip() if isinstance(body.get('ai_api_key'), str) else ''
                if not new_base:
                    return self._json({'ok': False, 'message': '请先填写 Base URL'})
                if not key_in and (cur.get('ai_api_key') or '').strip() and _url_origin(cur['ai_base_url']) != _url_origin(new_base):
                    return self._json({'ok': False, 'message': '更换接口主机时请重新输入对应的 API Key；原 Key 不会发往新地址'})
                tmp = dict(cur)
                tmp['ai_base_url'] = new_base
                if 'ai_model' in body and isinstance(body['ai_model'], str) and body['ai_model'].strip():
                    tmp['ai_model'] = body['ai_model'].strip()
                if key_in:
                    tmp['ai_api_key'] = key_in
                ok, msg = smart_ingest.test_ai(tmp)
                return self._json({'ok': ok, 'message': msg})
            if path == '/api/open-folder':
                _open_folder(OUT_DIR)
                return self._json({'ok': True, 'path': str(OUT_DIR)})
            if path == '/api/shutdown':
                self._json({'ok': True})
                threading.Thread(target=_delayed_exit, daemon=True).start()
                return
            return self._send(404, b'not found', 'text/plain; charset=utf-8')
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as e:  # noqa: BLE001
            log_error('POST error:\n' + traceback.format_exc())
            return self._json({'ok': False, 'error': str(e)}, 500)

    # ---------- handlers ----------
    def _handle_advice_run(self):
        body = self._read_json_body()
        job_id = body.get('job_id')
        result = None
        job = None
        with JOBS_LOCK:
            if job_id:
                job = JOBS.get(job_id)
                if job:
                    result = job.get('final_result')
        if result is None:
            with LAST_RESULT_LOCK:
                result = LAST_RESULT.get('data')
        if result is None:
            return self._json({'ok': False, 'error': '请先完成一次计量，再生成复核意见'})
        try:
            advice = ecl_advice.generate_advice(result, load_settings(), out_dir=OUT_DIR)
        except Exception as e:  # noqa: BLE001
            log_error('advice error:\n' + traceback.format_exc())
            return self._json({'ok': False, 'error': f'生成复核意见失败：{e}'})
        if job is not None:
            with JOBS_LOCK:
                job['advice'] = advice
        return self._json({'ok': True, 'advice': advice, 'file': advice.get('file')})

    def _handle_model_import(self):
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except Exception:  # noqa: BLE001
            length = 0
        if length <= 0:
            return self._json({'ok': False, 'error': '模型文件为空或缺少 Content-Length'})
        if length > 20 * 1024 * 1024 * 1024:
            return self._json({'ok': False, 'error': '模型文件过大（上限 20GB）'})
        raw_name = self.headers.get('X-Filename', '')
        try:
            filename = urllib.parse.unquote(raw_name)
            target = ecl_local_llm.model_import_target(WORK_DIR, filename)
        except Exception as e:  # noqa: BLE001
            return self._json({'ok': False, 'error': str(e)})
        st0 = ecl_local_llm.status(WORK_DIR, RES_DIR)
        if (st0.get('running') or st0.get('starting')) and st0.get('model') == target.name:
            return self._json({'ok': False, 'error': '该模型正在运行，请先停止本地模型再重新导入同名文件'})
        tmp = target.with_name(f'.{target.name}.{uuid.uuid4().hex}.part')
        got = 0
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, 'wb') as f:
                while got < length:
                    chunk = self.rfile.read(min(1024 * 1024, length - got))
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
            if got != length:
                raise ValueError(f'上传中断：收到 {got}/{length} 字节')
            os.replace(tmp, target)
        except Exception as e:  # noqa: BLE001
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:  # noqa: BLE001
                pass
            return self._json({'ok': False, 'error': f'模型导入失败：{e}'})
        st = ecl_local_llm.status(WORK_DIR, RES_DIR)
        return self._json({'ok': True, 'model': target.name, 'size': got, 'status': st})

    def _handle_local_llm_start(self):
        body = self._read_json_body()
        model = str(body.get('model') or '').strip()
        if not model:
            return self._json({'ok': False, 'error': '请选择或导入一个 .gguf 模型'})
        try:
            port = int(body['port']) if body.get('port') not in (None, '') else None
        except Exception:  # noqa: BLE001
            return self._json({'ok': False, 'error': '端口必须是整数'})
        try:
            ctx = int(body.get('ctx_size') or 4096)
        except Exception:  # noqa: BLE001
            ctx = 4096
        try:
            st = ecl_local_llm.start_model(WORK_DIR, RES_DIR, model, port=port, ctx_size=ctx,
                                           settings_loader=load_settings, settings_saver=save_settings)
        except Exception as e:  # noqa: BLE001
            return self._json({'ok': False, 'error': str(e), 'status': ecl_local_llm.status(WORK_DIR, RES_DIR)})
        return self._json({'ok': True, 'status': st, 'settings': public_settings()})

    def _handle_local_llm_stop(self):
        try:
            st = ecl_local_llm.stop_model(WORK_DIR, RES_DIR, settings_loader=load_settings, settings_saver=save_settings)
        except Exception as e:  # noqa: BLE001
            return self._json({'ok': False, 'error': str(e), 'status': ecl_local_llm.status(WORK_DIR, RES_DIR)})
        return self._json({'ok': True, 'status': st, 'settings': public_settings()})

    def _handle_workspace_upload(self):
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except Exception:  # noqa: BLE001
            length = 0
        if length <= 0:
            return self._json({'ok': False, 'error': '没有收到文件内容'})
        if length > 120 * 1024 * 1024:
            return self._json({'ok': False, 'error': '文件总大小过大（上限 120MB）'})
        ctype = self.headers.get('Content-Type', '')
        body = self.rfile.read(length)
        msg = BytesParser(policy=email_default).parsebytes(
            f'Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n'.encode('utf-8') + body)
        parts = [p for p in msg.iter_parts() if p.get_filename()]
        if not parts:
            return self._json({'ok': False, 'error': '未找到上传文件字段'})
        with WORKSPACE_LOCK:
            state = load_workspace()
            names = {d['display_name'] for d in state.get('docs', [])}
            added, errors = [], []
            for part in parts:
                fname = part.get_filename()
                data = part.get_payload(decode=True) or b''
                try:
                    doc = _store_workspace_file(fname, data, names)
                    state['docs'].append(doc)
                    names.add(doc['display_name'])
                    added.append(_public_doc(doc))
                except Exception as e:  # noqa: BLE001
                    errors.append(f'{safe_name(fname)}：{e}')
            save_workspace(state)
            payload = workspace_payload(state)
        payload['added'] = added
        payload['errors'] = errors
        return self._json(payload)

    def _handle_workspace_extract(self):
        with WORKSPACE_LOCK:
            state = load_workspace()
        if not state.get('docs'):
            return self._json({'ok': False, 'error': '工作区还没有文件，请先上传表格片段、文字标注或 PDF'})
        docs_paths = _doc_paths(state)
        try:
            res = ecl_workspace.extract_workspace(state['docs'], docs_paths, load_settings())
        except Exception as e:  # noqa: BLE001
            log_error('workspace extract error:\n' + traceback.format_exc())
            return self._json({'ok': False, 'error': f'证据抽取失败：{e}'})
        with WORKSPACE_LOCK:
            state = load_workspace()
            state['records'] = res.get('records', [])
            state['unresolved'] = res.get('unresolved', [])
            state['mode'] = res.get('mode')
            state['ai_error'] = res.get('ai_error')
            state['summary'] = res.get('summary') or ''
            save_workspace(state)
            payload = workspace_payload(state)
        return self._json(payload)

    def _handle_workspace_record_update(self):
        body = self._read_json_body()
        rec_id = str(body.get('id') or '')
        patch = body.get('patch') if isinstance(body.get('patch'), dict) else {}
        if not rec_id:
            return self._json({'ok': False, 'error': '缺少记录 id'})
        with WORKSPACE_LOCK:
            state = load_workspace()
            doc_names = {d['display_name'] for d in state.get('docs', [])}
            doc_texts = ecl_workspace.build_doc_texts(state.get('docs', []), _doc_paths(state))
            recs = state.get('records', [])
            found = None
            for i, rec in enumerate(recs):
                if rec.get('id') == rec_id:
                    found = ecl_workspace.update_candidate(rec, patch, doc_names, doc_texts)
                    recs[i] = found
                    break
            if found is None:
                return self._json({'ok': False, 'error': '记录不存在或已被删除'})
            save_workspace(state)
            payload = workspace_payload(state)
        payload['record'] = found
        return self._json(payload)

    def _handle_workspace_record_delete(self):
        body = self._read_json_body()
        rec_id = str(body.get('id') or '')
        if not rec_id:
            return self._json({'ok': False, 'error': '缺少记录 id'})
        with WORKSPACE_LOCK:
            state = load_workspace()
            before = len(state.get('records', []))
            state['records'] = [r for r in state.get('records', []) if r.get('id') != rec_id]
            if len(state['records']) == before:
                return self._json({'ok': False, 'error': '记录不存在或已被删除'})
            save_workspace(state)
            payload = workspace_payload(state)
        payload['deleted'] = rec_id
        return self._json(payload)

    def _handle_workspace_extract_stream(self):
        """SSE：流式推送工作区阅读/AI 抽取/校验进度，最终事件带完整 payload。"""
        if not WORKSPACE_EXTRACT_LOCK.acquire(blocking=False):
            return self._json({'ok': False, 'error': '当前已有一次抽取正在进行，请稍候'})
        with WORKSPACE_LOCK:
            state = load_workspace()
        if not state.get('docs'):
            WORKSPACE_EXTRACT_LOCK.release()
            return self._json({'ok': False, 'error': '工作区还没有文件，请先上传表格片段、文字标注或 PDF'})
        docs_paths = _doc_paths(state)
        q: 'queue.Queue' = queue.Queue()

        def worker():
            try:
                def cb(ev):
                    q.put(dict(ev))
                res = ecl_workspace.extract_workspace(state['docs'], docs_paths, load_settings(), progress=cb)
                with WORKSPACE_LOCK:
                    cur = load_workspace()
                    cur['records'] = res.get('records', [])
                    cur['unresolved'] = res.get('unresolved', [])
                    cur['mode'] = res.get('mode')
                    cur['ai_error'] = res.get('ai_error')
                    cur['summary'] = res.get('summary') or ''
                    save_workspace(cur)
                    payload = workspace_payload(cur)
                q.put({'stage': 'finished', 'ok': True, 'payload': payload})
            except Exception as e:  # noqa: BLE001
                log_error('workspace extract stream error:\n' + traceback.format_exc())
                q.put({'stage': 'error', 'message': str(e)})
            finally:
                try:
                    WORKSPACE_EXTRACT_LOCK.release()
                except Exception:  # noqa: BLE001
                    pass
                q.put(None)

        threading.Thread(target=worker, daemon=True).start()
        self.close_connection = True
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'close')
        self.send_header('X-Accel-Buffering', 'no')
        self._write_security_headers()
        self.end_headers()
        try:
            while True:
                try:
                    ev = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b': keepalive\n\n')
                    self.wfile.flush()
                    continue
                if ev is None:
                    break
                self.wfile.write(f'data: {jdumps(ev)}\n\n'.encode('utf-8'))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _handle_workspace_confirm(self):
        body = self._read_json_body()
        with WORKSPACE_LOCK:
            state = load_workspace()
            ids = set(body.get('ids') or []) if isinstance(body.get('ids'), list) else set()
            confirm = body.get('confirmed', True) is not False
            target_all = bool(body.get('all'))
            changed = 0
            for rec in state.get('records', []):
                if not (target_all or rec.get('id') in ids):
                    continue
                if confirm and rec.get('status') != 'ready':
                    continue
                rec['confirmed'] = bool(confirm)
                changed += 1
            save_workspace(state)
            payload = workspace_payload(state)
        payload['changed'] = changed
        return self._json(payload)

    def _handle_workspace_run(self):
        with WORKSPACE_LOCK:
            state = load_workspace()
        try:
            payload = prepare_workspace_job(state)
        except Exception as e:  # noqa: BLE001
            return self._json({'ok': False, 'error': str(e)})
        return self._json(payload)

    def _handle_workspace_clear(self):
        with WORKSPACE_LOCK:
            state = load_workspace()
            _, docs_dir = _workspace_dirs()
            removed = 0
            for d in state.get('docs', []):
                stored = d.get('stored')
                if not stored:
                    continue
                pth = (docs_dir / stored).resolve()
                if pth.is_relative_to(docs_dir.resolve()) and pth.is_file():
                    try:
                        pth.unlink()
                        removed += 1
                    except Exception:  # noqa: BLE001
                        pass
            state = _empty_workspace()
            save_workspace(state)
            payload = workspace_payload(state)
        payload['removed_files'] = removed
        return self._json(payload)

    def _handle_workspace_sample(self):
        files = sorted(SAMPLE_DIR.glob('*')) if SAMPLE_DIR.is_dir() else []
        if not files:
            return self._json({'ok': False, 'error': '没有找到示例工作区文件'})
        with WORKSPACE_LOCK:
            state = _empty_workspace()
            names: set[str] = set()
            errors = []
            for f in files:
                if not f.is_file():
                    continue
                try:
                    doc = _store_workspace_file(f.name, f.read_bytes(), names)
                    state['docs'].append(doc)
                    names.add(doc['display_name'])
                except Exception as e:  # noqa: BLE001
                    errors.append(f'{f.name}：{e}')
            if not state['docs']:
                return self._json({'ok': False, 'error': '示例工作区载入失败：' + '；'.join(errors)})
            save_workspace(state)
            payload = workspace_payload(state)
        payload['errors'] = errors
        return self._json(payload)

    def _handle_backtest_run(self):
        body = self._read_json_body()
        try:
            start = int(body.get('start_year') or ecl_backtest.DEFAULT_START)
            end = int(body.get('end_year') or ecl_backtest.DEFAULT_END)
            if not (2021 <= start <= end <= 2026):
                return self._json({'ok': False, 'error': '年份范围应为 2021–2026 且 start <= end'})
            res = ecl_backtest.run_backtest(RES_DIR, start, end)
            exports = ecl_backtest.export_backtest(res, OUT_DIR)
            res['exports'] = {k: 'backtests/' + Path(v).name for k, v in exports.items()}
            latest, archive = _backtest_files()
            latest.write_text(jdumps(res), encoding='utf-8')
            (archive / f'backtest_{res["timestamp"]}.json').write_text(jdumps(res), encoding='utf-8')
            return self._json({'ok': True, 'result': res})
        except Exception as e:  # noqa: BLE001
            log_error('backtest error:\n' + traceback.format_exc())
            return self._json({'ok': False, 'error': f'回测运行失败：{e}'})

    def _handle_upload(self):
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except Exception:  # noqa: BLE001
            length = 0
        if length <= 0:
            return self._json({'ok': False, 'error': '没有收到文件内容'})
        if length > 80 * 1024 * 1024:
            return self._json({'ok': False, 'error': '文件过大（上限 80MB）'})
        ctype = self.headers.get('Content-Type', '')
        body = self.rfile.read(length)
        msg = BytesParser(policy=email_default).parsebytes(
            f'Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n'.encode('utf-8') + body)
        file_part = None
        for part in msg.iter_parts():
            if part.get_filename():
                file_part = part
                break
        if file_part is None:
            return self._json({'ok': False, 'error': '未找到上传文件字段'})
        filename = safe_name(file_part.get_filename())
        suffix = Path(filename).suffix.lower()
        if suffix not in ('.xlsx', '.xlsm', '.xls', '.csv'):
            return self._json({'ok': False, 'error': '仅支持 .xlsx / .xlsm / .xls / .csv 表格文件'})
        data = file_part.get_payload(decode=True) or b''
        if not data:
            return self._json({'ok': False, 'error': '上传的文件是空的'})
        stored = UPLOAD_DIR / f'{uuid.uuid4().hex[:8]}_{filename}'
        stored.write_bytes(data)
        try:
            payload = prepare_job_from_path(stored, display_name=filename)
        except Exception as e:  # noqa: BLE001
            log_error('ingest error:\n' + traceback.format_exc())
            payload = {'ok': False, 'error': f'读取表格失败：{e}'}
        return self._json(payload)

    def _handle_sample(self):
        sample = DATA_DIR / '输入模板.xlsx'
        if not sample.exists():
            return self._json({'ok': False, 'error': '示例文件不存在'})
        stored = UPLOAD_DIR / f'sample_{uuid.uuid4().hex[:6]}_输入模板.xlsx'
        stored.write_bytes(sample.read_bytes())
        try:
            payload = prepare_job_from_path(stored, display_name='输入模板.xlsx（示例）')
            return self._json(payload)
        except Exception as e:  # noqa: BLE001
            return self._json({'ok': False, 'error': str(e)})

    def _handle_sse(self, qs: dict):
        job_id = (qs.get('job') or [''])[0]
        with JOBS_LOCK:
            job = JOBS.get(job_id)
        if not job:
            return self._json({'ok': False, 'error': '任务不存在或已过期，请重新上传文件'})
        res = job['result']
        if not res['diagnosis']['ready']:
            return self._json({'ok': False, 'error': '当前字段映射不完整，请先补全必需字段：' + '、'.join(res['diagnosis']['missing'])})
        with JOBS_LOCK:
            if job.get('running'):
                return self._json({'ok': False, 'error': '该任务正在运行中'})
            job['running'] = True
        q: 'queue.Queue' = queue.Queue()
        th = threading.Thread(target=run_job_worker, args=(job, q), daemon=True)
        th.start()
        self.send_response(200)
        self.close_connection = True
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'close')
        self.send_header('X-Accel-Buffering', 'no')
        self._write_security_headers()
        self.end_headers()
        try:
            while True:
                try:
                    ev = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b': keepalive\n\n')
                    self.wfile.flush()
                    continue
                if ev is None:
                    break
                data = jdumps(ev)
                self.wfile.write(f'data: {data}\n\n'.encode('utf-8'))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


def _open_folder(path: Path):
    try:
        if IS_WIN:
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif IS_MAC:
            subprocess.Popen(['open', str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen(['xdg-open', str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    except Exception:  # noqa: BLE001
        pass


def stop_local_llm_on_exit():
    """应用退出前停止本地模型并恢复原 AI 配置，避免留下孤儿 llama-server。"""
    try:
        ecl_local_llm.stop_model(WORK_DIR, RES_DIR, settings_loader=load_settings, settings_saver=save_settings)
    except Exception:  # noqa: BLE001
        pass


def _delayed_exit():
    stop_local_llm_on_exit()
    time.sleep(0.35)
    os._exit(0)


def serve(host: str = '127.0.0.1', port: int = 8765):
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    print(f'[ecl-agent] http://{host}:{port}  work_dir={WORK_DIR}', flush=True)
    srv.serve_forever()
    return srv


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=int(os.environ.get('ECL_PORT', '8765')))
    a = ap.parse_args()
    serve(a.host, a.port)

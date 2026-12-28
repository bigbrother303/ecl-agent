"""内置 llama.cpp 本地模型管理（Windows 预编译引擎 + GGUF 导入 + 启动/停止）。

边界：
- 只允许启动随应用分发的 llama-server 二进制（或测试/开发者通过 ECL_LLAMA_SERVER 显式指定）；
- 模型文件只能位于工作区 models/ 目录下的 .gguf 文件；
- 子进程只监听 127.0.0.1，命令行参数以列表传入，不经 shell；
- 启动时临时把应用 AI 配置切到本地服务，停止时恢复原配置；状态/日志/模型都落在工作区内。
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

_LOCK = threading.RLock()
_STATE: dict = {
    'proc': None, 'model': None, 'port': None, 'starting': False, 'running': False,
    'error': None, 'started_at': None, 'ctx_size': None,
}
_MODEL_NAME_RE = re.compile(r'^[^\\/:*?"<>|\x00-\x1f]+\.gguf$', re.I)


def models_dir(work_dir: Path) -> Path:
    d = Path(work_dir) / 'models'
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_file(work_dir: Path) -> Path:
    return Path(work_dir) / 'models' / 'local_llm.json'


def log_file(work_dir: Path) -> Path:
    d = Path(work_dir) / 'logs'
    d.mkdir(parents=True, exist_ok=True)
    return d / 'llama-server.log'


def binary_path(res_dir: Path) -> Path:
    override = os.environ.get('ECL_LLAMA_SERVER', '').strip()
    if override:
        return Path(override)
    exe = 'llama-server.exe' if os.name == 'nt' else 'llama-server'
    return Path(res_dir) / 'llama' / exe


def available(res_dir: Path) -> dict:
    b = binary_path(res_dir)
    ok = b.is_file() and (os.name == 'nt' or os.access(b, os.X_OK))
    ver = None
    vf = Path(res_dir) / 'llama' / 'VERSION.json'
    try:
        if vf.is_file():
            ver = json.loads(vf.read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001
        ver = None
    return {
        'available': bool(ok),
        'binary': str(b) if ok else None,
        'reason': None if ok else '当前安装包未包含 llama.cpp 引擎（Windows 构建内置；开发环境可用 ECL_LLAMA_SERVER 指定）',
        'version': ver,
    }


def list_models(work_dir: Path) -> list[dict]:
    d = models_dir(work_dir)
    out = []
    for p in sorted(d.glob('*.gguf')):
        try:
            if not p.is_file():
                continue
            st = p.stat()
            out.append({'name': p.name, 'size': st.st_size,
                        'modified': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(st.st_mtime))})
        except OSError:
            continue
    return out


def model_import_target(work_dir: Path, filename: str) -> Path:
    raw = str(filename or '').replace('\\', '/').split('/')[-1].strip()
    raw = re.sub(r'[\x00-\x1f]', '', raw)
    if not raw or not raw.lower().endswith('.gguf'):
        raise ValueError('只支持导入 .gguf 模型文件')
    if not _MODEL_NAME_RE.match(raw):
        raise ValueError('模型文件名包含非法字符')
    d = models_dir(work_dir).resolve()
    target = (d / raw).resolve()
    if not target.is_relative_to(d):
        raise ValueError('模型路径越界')
    return target


def model_path(work_dir: Path, name: str) -> Path:
    p = model_import_target(work_dir, name)
    if not p.is_file():
        raise ValueError('模型文件不存在：' + str(name))
    return p


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(('127.0.0.1', port))
            return True
        except OSError:
            return False


def _pick_port(preferred: int | None = None) -> int:
    start = int(preferred) if preferred else 8082
    if not (1024 <= start <= 65535):
        raise ValueError('端口应在 1024–65535 之间')
    for p in range(start, min(start + 30, 65536)):
        if _port_free(p):
            return p
    raise ValueError(f'端口 {start}–{start + 29} 均被占用')


def _log_tail(work_dir: Path, lines: int = 12) -> str:
    try:
        lf = log_file(work_dir)
        if lf.is_file():
            content = lf.read_text(encoding='utf-8', errors='replace').splitlines()
            return '\n'.join(content[-lines:])
    except Exception:  # noqa: BLE001
        pass
    return ''


def _health_ok(port: int) -> bool:
    for path in ('/health', '/v1/models'):
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{port}{path}', timeout=1.2) as r:
                if r.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _load_saved(work_dir: Path) -> dict:
    try:
        f = state_file(work_dir)
        if f.is_file():
            data = json.loads(f.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return data
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save_state_meta(work_dir: Path, data: dict | None):
    f = state_file(work_dir)
    try:
        if data is None:
            if f.exists():
                f.unlink()
        else:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    except Exception:  # noqa: BLE001
        pass


def status(work_dir: Path, res_dir: Path) -> dict:
    with _LOCK:
        proc = _STATE.get('proc')
        if proc is not None and proc.poll() is not None:
            rc = proc.poll()
            if not _STATE.get('running'):
                _STATE['error'] = _STATE.get('error') or f'llama-server 已退出（退出码 {rc}）'
            _STATE['proc'] = None
            _STATE['running'] = False
            _STATE['starting'] = False
        base = available(res_dir)
        running = bool(_STATE.get('running'))
        starting = bool(_STATE.get('starting'))
        port = _STATE.get('port')
        out = {
            'backend': 'llama.cpp',
            'available': base['available'],
            'binary': base['binary'],
            'reason': base['reason'],
            'version': base['version'],
            'models': list_models(work_dir),
            'running': running,
            'starting': starting,
            'model': _STATE.get('model') if (running or starting) else None,
            'port': port if (running or starting) else None,
            'base_url': f'http://127.0.0.1:{port}/v1' if port and (running or starting) else None,
            'ctx_size': _STATE.get('ctx_size'),
            'pid': proc.pid if proc is not None and proc.poll() is None else None,
            'error': _STATE.get('error'),
            'log_tail': _log_tail(work_dir),
        }
        return out


def _monitor(work_dir: Path, port: int, proc):
    deadline = time.time() + 600
    while time.time() < deadline:
        if proc.poll() is not None:
            with _LOCK:
                if _STATE.get('proc') is proc:
                    _STATE['proc'] = None
                    _STATE['running'] = False
                    _STATE['starting'] = False
                    _STATE['error'] = f'llama-server 启动失败（退出码 {proc.returncode}）'
            return
        if _health_ok(port):
            with _LOCK:
                if _STATE.get('proc') is proc:
                    _STATE['running'] = True
                    _STATE['starting'] = False
                    _STATE['error'] = None
            return
        time.sleep(1.0)
    with _LOCK:
        if _STATE.get('proc') is proc and _STATE.get('starting'):
            _STATE['starting'] = False
            _STATE['error'] = 'llama-server 启动超时（10 分钟未就绪）'


def start_model(work_dir: Path, res_dir: Path, model_name: str, port: int | None = None,
                ctx_size: int = 4096, settings_loader=None, settings_saver=None) -> dict:
    with _LOCK:
        proc = _STATE.get('proc')
        if proc is not None and proc.poll() is None:
            raise ValueError('本地模型已在运行；请先停止再启动')
        base = available(res_dir)
        if not base['available']:
            raise ValueError(base['reason'] or '当前安装包未包含 llama.cpp 引擎')
        mp = model_path(work_dir, model_name)
        use_port = _pick_port(port)
        try:
            ctx_size = int(ctx_size or 4096)
        except Exception as e:  # noqa: BLE001
            raise ValueError('ctx_size 必须是整数') from e
        if not (512 <= ctx_size <= 262144):
            raise ValueError('ctx_size 应在 512–262144 之间')
        alias = Path(model_name).stem
        cmd = [str(Path(base['binary'])), '-m', str(mp), '--host', '127.0.0.1',
               '--port', str(use_port), '-c', str(ctx_size), '--alias', alias]
        lf = log_file(work_dir)
        lf.parent.mkdir(parents=True, exist_ok=True)
        log_handle = open(lf, 'ab')
        kwargs = {'stdout': log_handle, 'stderr': subprocess.STDOUT, 'stdin': subprocess.DEVNULL,
                  'cwd': str(Path(base['binary']).parent)}
        if os.name == 'nt':
            kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        prev = None
        try:
            if settings_loader is not None:
                prev = settings_loader()
            proc = subprocess.Popen(cmd, **kwargs)
        except Exception as e:  # noqa: BLE001
            log_handle.close()
            raise ValueError(f'启动 llama-server 失败：{e}') from e
        log_handle.close()
        _STATE.update({'proc': proc, 'model': model_name, 'port': use_port, 'starting': True,
                       'running': False, 'error': None, 'started_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                       'ctx_size': ctx_size})
        if settings_loader is not None and settings_saver is not None:
            _save_state_meta(work_dir, {'prev_settings': prev, 'port': use_port,
                                        'model': model_name, 'base_url': f'http://127.0.0.1:{use_port}/v1'})
            new_settings = dict(prev or {})
            new_settings.update({'ai_base_url': f'http://127.0.0.1:{use_port}/v1',
                                 'ai_api_key': 'local-llama', 'ai_model': alias})
            settings_saver(new_settings)
        threading.Thread(target=_monitor, args=(work_dir, use_port, proc), daemon=True).start()
        return status(work_dir, res_dir)


def stop_model(work_dir: Path, res_dir: Path, settings_loader=None, settings_saver=None) -> dict:
    with _LOCK:
        proc = _STATE.get('proc')
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=8)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        _STATE.update({'proc': None, 'model': None, 'port': None, 'starting': False,
                       'running': False, 'error': None, 'ctx_size': None})
        saved = _load_saved(work_dir)
        prev = saved.get('prev_settings')
        if isinstance(prev, dict) and settings_saver is not None:
            cur = settings_loader() if settings_loader is not None else {}
            local_url = saved.get('base_url')
            if cur.get('ai_base_url') == local_url:
                settings_saver(prev)
        _save_state_meta(work_dir, None)
        return status(work_dir, res_dir)


def reset_state():
    """仅测试使用：强制清理进程与内存状态。"""
    with _LOCK:
        proc = _STATE.get('proc')
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        _STATE.update({'proc': None, 'model': None, 'port': None, 'starting': False, 'running': False,
                       'error': None, 'started_at': None, 'ctx_size': None})

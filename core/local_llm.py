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
import signal
import socket
import subprocess
import threading
import time
import urllib.request
import uuid
from pathlib import Path

_LOCK = threading.RLock()
_STATE: dict = {
    'proc': None, 'model': None, 'port': None, 'starting': False, 'running': False,
    'error': None, 'started_at': None, 'ctx_size': None,
}
_MODEL_NAME_RE = re.compile(r'^[^\\/:*?"<>|\x00-\x1f]+\.gguf$', re.I)
START_TIMEOUT_SEC = 600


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
        'reason': None if ok else '当前环境未包含 llama.cpp 引擎（Windows 安装包内置；Linux 开发环境可用 ECL_LLAMA_SERVER 指定）',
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
    stem = raw.rsplit('.', 1)[0].strip().upper()
    if raw != raw.rstrip(' .') or re.match(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$', stem):
        raise ValueError('模型文件名不能是 Windows 保留设备名或以点/空格结尾')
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


def _local_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _health_ok(port: int) -> bool:
    opener = _local_opener()
    for path in ('/health', '/v1/models'):
        try:
            with opener.open(f'http://127.0.0.1:{port}{path}', timeout=1.2) as r:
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
            tmp = f.with_name(f'.{f.name}.{uuid.uuid4().hex}.tmp')
            try:
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
                try:
                    os.chmod(tmp, 0o600)
                except Exception:  # noqa: BLE001
                    pass
                os.replace(tmp, f)
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        pass


def _restore_if_local(work_dir: Path, settings_loader=None, settings_saver=None):
    """若当前 AI 配置仍指向本管理器启动的本地地址，则恢复启动前的 base/model/key 状态。"""
    if settings_saver is None:
        return
    saved = _load_saved(work_dir)
    prev = saved.get('prev_settings')
    if not isinstance(prev, dict):
        return
    cur = settings_loader() if settings_loader is not None else {}
    local_url = saved.get('base_url')
    if local_url and cur.get('ai_base_url') == local_url:
        merged = dict(cur)
        merged['ai_base_url'] = prev.get('ai_base_url', '')
        merged['ai_model'] = prev.get('ai_model', '')
        if prev.get('had_key') is False and merged.get('ai_api_key') == 'local-llama':
            merged['ai_api_key'] = ''
        settings_saver(merged)


def _terminate_process(proc, timeout: float = 8.0):
    """终止本地模型进程；Windows 用 taskkill /T 杀进程树，POSIX 杀进程组/进程。"""
    if proc is None or proc.poll() is not None:
        return
    if os.name == 'nt':
        try:
            subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12)
        except Exception:  # noqa: BLE001
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass
        try:
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                pass
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:  # noqa: BLE001
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=timeout)
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=3)
    except Exception:  # noqa: BLE001
        pass


def _pid_cmdline(pid: int) -> str:
    if os.name == 'nt':
        try:
            out = subprocess.run(
                ['powershell', '-NoProfile', '-Command',
                 f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
                capture_output=True, text=True, timeout=8)
            return (out.stdout or '').strip() if out.returncode == 0 else ''
        except Exception:  # noqa: BLE001
            return ''
    try:
        raw = Path(f'/proc/{int(pid)}/cmdline').read_bytes()
        return raw.replace(b'\0', b' ').decode('utf-8', 'replace')
    except Exception:  # noqa: BLE001
        return ''


def _pid_matches(pid: int, port, model: str, binary: str = '') -> bool:
    """确认遗留 PID 仍是本管理器启动的 llama-server，避免 PID 复用误杀。"""
    cmd = _pid_cmdline(pid)
    if not cmd or '--port' not in cmd or str(port) not in cmd:
        return False
    low = cmd.lower()
    if model and model.lower() not in low:
        return False
    if binary and Path(binary).name.lower() not in low:
        return False
    return 'llama' in low or (bool(binary) and Path(binary).name.lower() in low)


def _pid_alive(pid: int) -> bool:
    if os.name == 'nt':
        return bool(_pid_cmdline(pid))
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _kill_stale_pid(pid: int):
    if os.name == 'nt':
        try:
            subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12)
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        os.kill(int(pid), signal.SIGTERM)
    except OSError:
        return
    for _ in range(30):
        if not _pid_alive(pid):
            return
        time.sleep(0.1)
    try:
        os.kill(int(pid), signal.SIGKILL)
    except OSError:
        pass


def status(work_dir: Path, res_dir: Path) -> dict:
    with _LOCK:
        proc = _STATE.get('proc')
        if proc is not None and proc.poll() is not None:
            # 不在此处清 _STATE['proc']：交给 _monitor 统一恢复配置并清理状态文件，避免竞态丢失恢复
            rc = proc.poll()
            if not _STATE.get('running'):
                _STATE['error'] = _STATE.get('error') or f'llama-server 已退出（退出码 {rc}）'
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


def _monitor(work_dir: Path, port: int, proc, settings_loader=None, settings_saver=None):
    deadline = time.time() + START_TIMEOUT_SEC
    healthy = False
    while True:
        rc = proc.poll()
        if rc is not None:
            with _LOCK:
                current = _STATE.get('proc') is proc
                if current:
                    _STATE['proc'] = None
                    _STATE['running'] = False
                    _STATE['starting'] = False
                    _STATE['error'] = (f'llama-server 异常退出（退出码 {rc}）' if healthy
                                       else f'llama-server 启动失败（退出码 {rc}）')
            if current:
                _restore_if_local(work_dir, settings_loader, settings_saver)
                _save_state_meta(work_dir, None)
            return
        if not healthy:
            if time.time() >= deadline:
                with _LOCK:
                    current = _STATE.get('proc') is proc and bool(_STATE.get('starting'))
                    if current:
                        _STATE['proc'] = None
                        _STATE['starting'] = False
                        _STATE['running'] = False
                        _STATE['error'] = 'llama-server 启动超时（10 分钟未就绪），已终止进程'
                if current:
                    _terminate_process(proc)
                    _restore_if_local(work_dir, settings_loader, settings_saver)
                    _save_state_meta(work_dir, None)
                return
            if _health_ok(port):
                with _LOCK:
                    if _STATE.get('proc') is proc:
                        _STATE['running'] = True
                        _STATE['starting'] = False
                        _STATE['error'] = None
                        healthy = True
        time.sleep(1.0)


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
        log_handle = open(lf, 'wb')
        kwargs = {'stdout': log_handle, 'stderr': subprocess.STDOUT, 'stdin': subprocess.DEVNULL,
                  'cwd': str(Path(base['binary']).parent)}
        if os.name == 'nt':
            kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        else:
            kwargs['start_new_session'] = True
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
        try:
            if settings_loader is not None and settings_saver is not None:
                prev = prev or {}
                had_key = bool((prev.get('ai_api_key') or '').strip())
                # 不把真实 API Key 写入 models/local_llm.json；只保存非敏感恢复信息
                _save_state_meta(work_dir, {
                    'prev_settings': {'ai_base_url': prev.get('ai_base_url', ''), 'ai_model': prev.get('ai_model', ''),
                                      'had_key': had_key},
                    'port': use_port, 'model': model_name, 'base_url': f'http://127.0.0.1:{use_port}/v1',
                    'pid': proc.pid, 'binary': str(Path(base['binary'])),
                })
                new_settings = dict(prev)
                new_settings.update({'ai_base_url': f'http://127.0.0.1:{use_port}/v1', 'ai_model': alias})
                if not had_key:
                    new_settings['ai_api_key'] = 'local-llama'
                settings_saver(new_settings)
        except Exception as e:  # noqa: BLE001
            _terminate_process(proc, timeout=3.0)
            with _LOCK:
                _STATE.update({'proc': None, 'model': None, 'port': None, 'starting': False,
                               'running': False, 'error': None, 'ctx_size': None})
            try:
                _restore_if_local(work_dir, settings_loader, settings_saver)
            except Exception:  # noqa: BLE001
                pass
            _save_state_meta(work_dir, None)
            raise ValueError(f'启动本地模型时保存 AI 配置失败：{e}') from e
        threading.Thread(target=_monitor, args=(work_dir, use_port, proc, settings_loader, settings_saver),
                         daemon=True).start()
        return status(work_dir, res_dir)


def stop_model(work_dir: Path, res_dir: Path, settings_loader=None, settings_saver=None) -> dict:
    with _LOCK:
        proc = _STATE.get('proc')
        if proc is not None and proc.poll() is None:
            _terminate_process(proc)
        _STATE.update({'proc': None, 'model': None, 'port': None, 'starting': False,
                       'running': False, 'error': None, 'ctx_size': None})
        _restore_if_local(work_dir, settings_loader, settings_saver)
        _save_state_meta(work_dir, None)
        return status(work_dir, res_dir)


def recover_stale(work_dir: Path, settings_loader=None, settings_saver=None):
    """应用启动时调用：清理上次异常退出遗留的 llama-server 孤儿进程，并恢复原 AI 配置。"""
    with _LOCK:
        if _STATE.get('proc') is not None and _STATE['proc'].poll() is None:
            return
        if state_file(work_dir).is_file():
            saved = _load_saved(work_dir)
            pid = saved.get('pid')
            port = saved.get('port')
            model = saved.get('model') or ''
            binary = saved.get('binary') or ''
            if isinstance(pid, int) and pid > 0 and port and _pid_matches(pid, port, model, binary):
                _kill_stale_pid(pid)
            _restore_if_local(work_dir, settings_loader, settings_saver)
            _save_state_meta(work_dir, None)


def reset_state():
    """仅测试使用：强制清理进程与内存状态。"""
    with _LOCK:
        proc = _STATE.get('proc')
        if proc is not None and proc.poll() is None:
            _terminate_process(proc, timeout=3.0)
        _STATE.update({'proc': None, 'model': None, 'port': None, 'starting': False, 'running': False,
                       'error': None, 'started_at': None, 'ctx_size': None})

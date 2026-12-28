#!/usr/bin/env python3
"""桌面启动入口：双击后启动本地服务并自动打开浏览器。

- 绿色版（PyInstaller onedir）：直接运行 ECL-Agent.exe；
- 开发模式：python app/desktop.py [--port 8765] [--no-browser]。
"""
from __future__ import annotations

import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def _log(msg: str):
    try:
        base = Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else HERE.parent
        log_dir = base / 'logs'
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / 'startup.log', 'a', encoding='utf-8') as f:
            f.write(f'[{time.strftime("%Y-%m-%d %H:%M:%S")}] {msg}\n')
    except Exception:  # noqa: BLE001
        pass


def _show_error(msg: str):
    _log('ERROR: ' + msg)
    if os.name == 'nt':
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, 'ECL Agent 启动失败', 0x10)
        except Exception:  # noqa: BLE001
            pass
    else:
        try:
            print(msg, file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if os.name != 'nt':
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(('127.0.0.1', port))
            return True
        except OSError:
            return False


def _expected_work_dir() -> Path:
    base = Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else HERE.parent
    return base.resolve()


def _is_our_app(port: int, expected_work_dir: Path | None = None) -> bool:
    try:
        import json
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f'http://127.0.0.1:{port}/api/meta', timeout=1.5) as r:
            data = json.loads(r.read().decode('utf-8', 'replace'))
        if data.get('app') != 'ECL-Agent':
            return False
        if expected_work_dir is not None:
            wd = data.get('work_dir')
            if wd and Path(wd).resolve() != Path(expected_work_dir).resolve():
                return False
        return True
    except Exception:  # noqa: BLE001
        return False


def main():
    no_browser = '--no-browser' in sys.argv
    port = None
    for i, a in enumerate(sys.argv):
        if a == '--port' and i + 1 < len(sys.argv):
            try:
                port = int(sys.argv[i + 1])
            except Exception:  # noqa: BLE001
                port = None
    candidates = [port] if port else list(range(8765, 8786))
    chosen = None
    for p in candidates:
        if p is None:
            continue
        if _port_free(p):
            chosen = p
            break
        if _is_our_app(p, _expected_work_dir()):
            # 已有实例在运行：直接打开浏览器
            _log(f'instance already running on {p}, opening browser')
            if not no_browser:
                webbrowser.open(f'http://127.0.0.1:{p}')
            return
    if chosen is None:
        _show_error('找不到可用端口（8765-8785 均被占用）。请关闭其他程序后重试。')
        return

    try:
        import server
    except Exception as e:  # noqa: BLE001
        _show_error(f'加载程序模块失败：{e}')
        return

    try:
        server.recover_local_llm()
        from http.server import ThreadingHTTPServer
        srv = ThreadingHTTPServer(('127.0.0.1', chosen), server.Handler)
        srv.daemon_threads = True
    except Exception as e:  # noqa: BLE001
        _show_error(f'启动本地服务失败：{e}')
        return

    url = f'http://127.0.0.1:{chosen}'
    _log(f'started on {url} frozen={getattr(sys, "frozen", False)}')

    def open_browser():
        time.sleep(0.6)
        if not no_browser:
            try:
                webbrowser.open(url)
            except Exception as e:  # noqa: BLE001
                _log(f'open browser failed: {e}')

    threading.Thread(target=open_browser, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.stop_local_llm_on_exit()
        except Exception:  # noqa: BLE001
            pass
        try:
            srv.server_close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == '__main__':
    try:
        main()
    except Exception as e:  # noqa: BLE001
        import traceback
        _log('fatal: ' + traceback.format_exc())
        _show_error(f'程序异常：{e}\n日志见 logs/startup.log')

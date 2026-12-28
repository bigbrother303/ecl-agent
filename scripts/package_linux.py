#!/usr/bin/env python3
"""把 PyInstaller onedir 目录打成 Linux 绿色 tar.gz（保留可执行权限）。"""
from __future__ import annotations

import os
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_NAME = 'ECL计量Agent'
DIST = ROOT / 'dist' / APP_NAME

USAGE = """ECL 计量 Agent Linux 绿色版使用说明
====================================
1. 解压：tar -xzf ECL-Agent-linux-x64.tar.gz
2. 运行：进入解压出的 ECL计量Agent 目录，执行 ./ECL计量Agent
   （也可以运行 ./启动.sh；或者直接双击可执行文件，取决于文件管理器设置）
3. 程序会在本机启动本地服务并打开浏览器；页面为 http://127.0.0.1:8765
   （若端口被占用会自动尝试 8765-8785），服务只监听 127.0.0.1。
4. AI 识表为可选功能：在页面右上角「设置」填入任意 OpenAI 兼容接口。
   不填写时使用内置规则识表与手动字段映射；API Key 只保存在本机 ecl_agent_config.json。
5. 输出文件（Excel/Word/PPT/Markdown、历史记录）在当前目录 outputs/ 下。
6. 退出：页面右上角「退出」，或在终端按 Ctrl+C。
7. 如提示缺少浏览器，可手动打开页面地址；系统需有可用的图形界面与浏览器。
"""
LAUNCHER = """#!/bin/sh
cd "$(dirname "$0")" || exit 1
exec ./ECL计量Agent "$@"
"""


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
    if not DIST.is_dir():
        print(f'未找到构建目录：{DIST}', file=sys.stderr)
        return 1
    exe = DIST / APP_NAME
    if not exe.is_file():
        print(f'未找到可执行文件：{exe}', file=sys.stderr)
        return 1
    os.chmod(exe, 0o755)
    (DIST / '使用说明.txt').write_text(USAGE, encoding='utf-8')
    launcher = DIST / '启动.sh'
    launcher.write_text(LAUNCHER, encoding='utf-8')
    os.chmod(launcher, 0o755)
    out = ROOT / 'dist' / 'ECL-Agent-linux-x64.tar.gz'
    if out.exists():
        out.unlink()
    with tarfile.open(out, 'w:gz') as tf:
        tf.add(DIST, arcname=APP_NAME)
    print(f'OK {out} size={out.stat().st_size / 1024 / 1024:.2f}MB')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

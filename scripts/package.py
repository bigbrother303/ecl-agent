#!/usr/bin/env python3
"""把 PyInstaller onedir 目录打成可直接解压运行的绿色 zip（UTF-8 文件名）。"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_NAME = 'ECL计量Agent'
DIST = ROOT / 'dist' / APP_NAME

USAGE = """ECL 计量 Agent 绿色版使用说明
================================
1. 将整个压缩包解压到任意英文/中文目录（建议不要放在 C:\\Program Files 下）。
2. 双击 ECL计量Agent.exe，程序会在本机启动一个本地服务并自动打开浏览器。
   浏览器页面为 http://127.0.0.1:8765 （若端口被占用会自动换到 8765-8785）。
3. 把任意 Excel/CSV 拖进页面，确认识别结果/字段映射后点击「开始计量」。
4. AI 智能识表为可选项：点右上角「设置」填写任意 OpenAI 兼容接口的 Base URL、API Key、模型名。
   不填也能用内置规则读表；API Key 只保存在本机 ecl_agent_config.json，不会上传。
5. 输出文件（Excel/Word/PPT/Markdown、历史记录）在当前目录 outputs/ 下。
6. 关闭程序：页面右上角「退出」，或直接关闭启动时的黑色窗口（如有）。
7. 首次运行如被 Windows SmartScreen/杀毒软件提示，是未签名 exe 的常见误报，选择「仍要运行」即可。
"""
USAGE = USAGE.replace('\\\\', '\\')


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
    if not DIST.is_dir():
        print(f'未找到构建目录：{DIST}', file=sys.stderr)
        return 1
    exe = DIST / f'{APP_NAME}.exe'
    if not exe.is_file():
        print(f'未找到可执行文件：{exe}', file=sys.stderr)
        return 1
    (DIST / '使用说明.txt').write_text(USAGE, encoding='utf-8-sig')
    out = ROOT / 'dist' / f'{APP_NAME}-windows-x64.zip'
    if out.exists():
        out.unlink()
    n = 0
    with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in sorted(DIST.rglob('*')):
            if p.is_file():
                zf.write(p, Path(APP_NAME) / p.relative_to(DIST))
                n += 1
    print(f'OK {out} files={n} size={out.stat().st_size / 1024 / 1024:.2f}MB')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

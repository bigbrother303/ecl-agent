#!/usr/bin/env python3
"""把根目录 VERSION 同步到 Inno Setup 安装脚本（CI 与本地发布前使用）。"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def sync_installer(root: Path = ROOT) -> str:
    version = (root / 'VERSION').read_text(encoding='utf-8').strip()
    if not re.fullmatch(r'\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?', version):
        raise ValueError(f'VERSION 格式不合法：{version!r}')
    iss = root / 'installer' / 'ecl-agent.iss'
    text = iss.read_text(encoding='utf-8')
    new, n = re.subn(r'^#define\s+MyAppVersion\s+"[^"]*"', f'#define MyAppVersion "{version}"', text, count=1, flags=re.M)
    if n != 1:
        raise ValueError('installer/ecl-agent.iss 缺少 #define MyAppVersion')
    if new != text:
        iss.write_text(new, encoding='utf-8')
    return version


if __name__ == '__main__':
    print(sync_installer())

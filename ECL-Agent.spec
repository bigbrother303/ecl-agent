# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir 配置：Windows 绿色版（ECL计量Agent.exe + _internal）。"""
import sys
from pathlib import Path

ROOT = Path(SPECPATH)
ICON = str(ROOT / 'assets' / 'icon.ico') if sys.platform == 'win32' else None
DATA_FILES = ['历史账龄库.csv', '历史核销标签.csv', '宏观时序.csv', '判分参考_公司披露值.csv', '输入模板.xlsx', '样本清单.csv']
DATAS = [
    (str(ROOT / 'web'), 'web'),
    (str(ROOT / 'docs'), 'docs'),
    (str(ROOT / 'data' / 'workspace_samples'), 'data/workspace_samples'),
    (str(ROOT / 'licenses'), 'licenses'),
    (str(ROOT / 'THIRD_PARTY_NOTICES.md'), '.'),
    (str(ROOT / 'VERSION'), '.'),
] + [(str(ROOT / 'data' / f), 'data') for f in DATA_FILES]
if sys.platform == 'win32' and (ROOT / 'llama').is_dir():
    DATAS.append((str(ROOT / 'llama'), 'llama'))
if sys.platform == 'win32' and (ROOT / 'poppler').is_dir():
    DATAS.append((str(ROOT / 'poppler'), 'poppler'))
HIDDEN = [
    'server',
    'core',
    'core.pipeline',
    'core.smart_ingest',
    'core.report_gen',
    'core.ecl_core_std',
    'openpyxl',
    'xlrd',
    'docx',
    'pptx',
]

a = Analysis(
    [str(ROOT / 'app' / 'desktop.py')],
    pathex=[str(ROOT), str(ROOT / 'app')],
    binaries=[],
    datas=DATAS,
    hiddenimports=HIDDEN,
    hookspath=[],
    runtime_hooks=[],
    excludes=['langflow', 'langchain', 'tkinter', 'matplotlib'],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='ECL计量Agent',
    icon=ICON,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='ECL计量Agent',
)

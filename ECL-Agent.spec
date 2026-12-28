# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir 配置：Windows 绿色版（ECL计量Agent.exe + _internal）。"""
import sys
from pathlib import Path

ROOT = Path(SPECPATH)
ICON = str(ROOT / 'assets' / 'icon.ico') if sys.platform == 'win32' else None
DATAS = [
    (str(ROOT / 'web'), 'web'),
    (str(ROOT / 'data'), 'data'),
    (str(ROOT / 'docs'), 'docs'),
]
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

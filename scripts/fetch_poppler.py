#!/usr/bin/env python3
"""下载并解压固定版本的 Windows Poppler（pdftotext/pdftoppm 及依赖 DLL），用于 Windows 构建内置 PDF 能力。

固定版本：poppler-windows v24.08.0-0（Release-24.08.0-0.zip）
仅解压 Library/bin 下的 pdftotext.exe、pdftoppm.exe 与顶层 DLL，以及 share/poppler/COPYING* 许可文件。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import tempfile
import urllib.request
import zipfile
from pathlib import Path

POPPLER_TAG = 'v24.08.0-0'
POPPLER_ZIP_NAME = 'Release-24.08.0-0.zip'
POPPLER_URL = f'https://github.com/oschwartz10612/poppler-windows/releases/download/{POPPLER_TAG}/{POPPLER_ZIP_NAME}'
POPPLER_SHA256 = '58a6f9ae269756231d2f9aa6cba39d75fec6deacaf3c4a50683383b5f3d5a527'


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def extract_poppler(archive: Path, out_dir: Path) -> dict:
    out_dir = Path(out_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
        root = next((n.split('/')[0] for n in names if n.startswith('poppler-') and '/' in n), '')
        if not root:
            raise ValueError('Poppler 压缩包结构异常：找不到 poppler-* 根目录')
        prefix_bin = f'{root}/Library/bin/'
        prefix_lic = f'{root}/share/poppler/'
        for info in zf.infolist():
            name = info.filename
            if name.endswith('/'):
                continue
            if name.startswith(prefix_bin):
                rel = name[len(prefix_bin):]
                if '/' in rel:
                    continue
                if rel.lower() in ('pdftotext.exe', 'pdftoppm.exe') or rel.lower().endswith('.dll'):
                    target = out_dir / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as src, open(target, 'wb') as dst:
                        shutil.copyfileobj(src, dst)
                    copied += 1
            elif name.startswith(prefix_lic) and name[len(prefix_lic):].startswith('COPYING'):
                rel = name[len(prefix_lic):]
                if '/' in rel:
                    continue
                target = out_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, 'wb') as dst:
                    shutil.copyfileobj(src, dst)
                    copied += 1
    for required in ('pdftotext.exe', 'pdftoppm.exe'):
        if not (out_dir / required).is_file():
            raise ValueError(f'Poppler 压缩包缺少 {required}')
    meta = {'tag': POPPLER_TAG, 'url': POPPLER_URL, 'sha256': POPPLER_SHA256, 'files': copied}
    (out_dir / 'VERSION.json').write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding='utf-8')
    return meta


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default='poppler')
    ap.add_argument('--archive', default='', help='可选：使用已下载的压缩包（仍会校验 SHA256）')
    args = ap.parse_args()
    out_dir = Path(args.out)
    with tempfile.TemporaryDirectory(prefix='ecl_poppler_') as td:
        if args.archive:
            archive = Path(args.archive)
        else:
            archive = Path(td) / POPPLER_ZIP_NAME
            print(f'Downloading {POPPLER_URL}', flush=True)
            req = urllib.request.Request(POPPLER_URL, headers={'User-Agent': 'ECL-Agent-build/1.0'})
            with urllib.request.urlopen(req, timeout=180) as r, open(archive, 'wb') as f:
                shutil.copyfileobj(r, f)
        got = _sha256(archive)
        if got.lower() != POPPLER_SHA256.lower():
            raise SystemExit(f'Poppler SHA256 mismatch: got {got}, expected {POPPLER_SHA256}')
        meta = extract_poppler(archive, out_dir)
        print(f'Poppler extracted to {out_dir}: {meta["files"]} files, tag={POPPLER_TAG}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

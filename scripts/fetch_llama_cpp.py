#!/usr/bin/env python3
"""拉取 llama.cpp 稳定版对应的 Windows x64 CPU 预编译包并解压到 llama/。

解析逻辑：
1. 取 GitHub releases/latest（稳定版）；
2. 若稳定版 release 自带 win-cpu-x64 zip 则直接用；
3. 否则读取稳定版附带的 nightly-tag.txt，下载该 tag 的 *-bin-win-cpu-x64.zip；
4. 校验 zip 路径安全后解压，写入 VERSION.json。
可用 LLAMA_CPP_TAG 指定 tag，LLAMA_CPP_OUT 指定输出目录。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

API = 'https://api.github.com/repos/ggml-org/llama.cpp'
PINNED_STABLE = 'v1.2.0'
PINNED_TAG = 'b13368'
PINNED_ASSET = 'llama-b13368-bin-win-cpu-x64.zip'
PINNED_SHA256 = '6ddc1b22f4d41c191097cb1474e6ccc64d76f006c2b178cb04c61e64cddc103f'


def _headers(token: str | None) -> dict:
    h = {'User-Agent': 'ecl-agent-llama-fetcher/1.0', 'Accept': 'application/vnd.github+json'}
    if token:
        h['Authorization'] = 'Bearer ' + token
    return h


def _get_json(url: str, token: str | None):
    req = urllib.request.Request(url, headers=_headers(token))
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read().decode('utf-8'))


def _download(url: str, dest: Path, token: str | None = None):
    req = urllib.request.Request(url, headers={'User-Agent': 'ecl-agent-llama-fetcher/1.0'})
    with urllib.request.urlopen(req, timeout=180) as r, open(dest, 'wb') as f:
        while True:
            chunk = r.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)


def resolve_asset(token: str | None, latest: bool = False) -> tuple[str, dict]:
    forced = os.environ.get('LLAMA_CPP_TAG', '').strip()
    stable_tag = PINNED_STABLE
    if forced:
        rel = _get_json(f'{API}/releases/tags/{forced}', token)
        tag = forced
    elif not latest:
        # 默认固定到稳定版 v1.2.0 对应的 b13368，保证构建可复现
        rel = _get_json(f'{API}/releases/tags/{PINNED_TAG}', token)
        assets = rel.get('assets') or []
        win = [a for a in assets if a.get('name') == PINNED_ASSET]
        if not win:
            raise RuntimeError(f'固定版本 {PINNED_TAG} 缺少资产 {PINNED_ASSET}')
        return PINNED_TAG, win[0], stable_tag
    else:
        stable = _get_json(f'{API}/releases/latest', token)
        stable_tag = stable.get('tag_name')
        assets = stable.get('assets') or []
        win = [a for a in assets if 'win-cpu-x64.zip' in a.get('name', '')]
        if win:
            return stable_tag, win[0], stable_tag
        nt = [a for a in assets if a.get('name') == 'nightly-tag.txt']
        if nt:
            tmp = Path(tempfile.gettempdir()) / 'llama_nightly_tag.txt'
            _download(nt[0]['browser_download_url'], tmp, token)
            tag = tmp.read_text(encoding='utf-8', errors='replace').strip().splitlines()[0].strip()
        else:
            # 回退：取带 Windows 资产的最新 release
            rels = _get_json(f'{API}/releases?per_page=30', token)
            rel = next((r for r in rels if any('win-cpu-x64.zip' in a.get('name', '') for a in (r.get('assets') or []))), None)
            if rel is None:
                raise RuntimeError('在 llama.cpp releases 中未找到 win-cpu-x64 预编译包')
            tag = rel['tag_name']
        rel = _get_json(f'{API}/releases/tags/{tag}', token)
    assets = rel.get('assets') or []
    win = [a for a in assets if 'win-cpu-x64.zip' in a.get('name', '')]
    if not win:
        raise RuntimeError(f'llama.cpp 发布 {tag} 没有 win-cpu-x64.zip 资产')
    return tag, win[0], stable_tag


def safe_extract(zf: zipfile.ZipFile, out: Path):
    for info in zf.infolist():
        name = info.filename.replace('\\', '/')
        if not name or name.endswith('/'):
            continue
        parts = [p for p in name.split('/') if p not in ('', '.', '..')]
        if not parts or name.startswith('/') or '..' in name.split('/'):
            continue
        target = (out / Path(*parts)).resolve()
        if not target.is_relative_to(out.resolve()):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, open(target, 'wb') as dst:
            dst.write(src.read())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default=os.environ.get('LLAMA_CPP_OUT', 'llama'))
    ap.add_argument('--force', action='store_true')
    ap.add_argument('--latest', action='store_true', help='解析最新稳定版（默认固定 v1.2.0/b13368）')
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    exe = out / 'llama-server.exe'
    if exe.is_file() and not args.force:
        print(f'llama.cpp already present: {exe}')
        return 0
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    tag, asset, stable = resolve_asset(token, latest=args.latest)
    url = asset['browser_download_url']
    print(f'resolving stable={stable} build={tag} asset={asset["name"]} size={asset.get("size")}')
    import shutil
    with tempfile.TemporaryDirectory(prefix='llama_cpp_') as td:
        zpath = Path(td) / asset['name']
        _download(url, zpath, token)
        sha = hashlib.sha256(zpath.read_bytes()).hexdigest()
        if tag == PINNED_TAG and PINNED_SHA256 and sha != PINNED_SHA256:
            raise RuntimeError(f'固定版本 {tag} 的 zip SHA256 不匹配：{sha}')
        with zipfile.ZipFile(zpath) as zf:
            safe_extract(zf, out)
    if not exe.is_file():
        # 有些包可能解到子目录；查找并扁平候选
        found = list(out.rglob('llama-server.exe'))
        if not found:
            print('ERROR: llama-server.exe not found in archive', file=sys.stderr)
            return 1
        exe = found[0]
    lic = Path(__file__).resolve().parent.parent / 'licenses' / 'llama.cpp-LICENSE'
    if lic.is_file():
        try:
            (out / 'LICENSE-llama.cpp').write_bytes(lic.read_bytes())
        except Exception:
            pass
    (out / 'VERSION.json').write_text(json.dumps({
        'stable_release': stable, 'build_tag': tag, 'asset': asset['name'],
        'source_url': url, 'sha256': sha, 'size': asset.get('size'),
        'fetched_at': time.strftime('%Y-%m-%d %H:%M:%S'),
    }, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'OK {out} build={tag} exe={exe} sha256={sha[:16]}...')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

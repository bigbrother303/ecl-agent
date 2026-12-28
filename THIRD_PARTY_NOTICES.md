# Third-Party Notices

## llama.cpp (Windows prebuilt)

- Project: https://github.com/ggml-org/llama.cpp
- License: MIT (see `licenses/llama.cpp-LICENSE`)
- Bundled artifact: `llama-b13368-bin-win-cpu-x64.zip` (stable release `v1.2.0` nightly-tag `b13368`)
- Source URL: https://github.com/ggml-org/llama.cpp/releases/download/b13368/llama-b13368-bin-win-cpu-x64.zip
- SHA256: `6ddc1b22f4d41c191097cb1474e6ccc64d76f006c2b178cb04c61e64cddc103f`
- Only included in Windows builds (under `_internal/llama/`); fetched at build time by `scripts/fetch_llama_cpp.py`.

Other Python dependencies (pandas, openpyxl, python-docx, python-pptx, xlrd, PyInstaller)
are distributed under their respective open-source licenses.


## Poppler (Windows PDF tools)

- Project: https://github.com/oschwartz10612/poppler-windows (Poppler: https://poppler.freedesktop.org/)
- License: GPL-2.0 (see `licenses/poppler-COPYING` / `licenses/poppler-COPYING.gpl2`; bundled third-party DLL licenses are in the same Poppler license files)
- Bundled artifact: `Release-24.08.0-0.zip` (poppler-windows `v24.08.0-0`)
- Source URL: https://github.com/oschwartz10612/poppler-windows/releases/download/v24.08.0-0/Release-24.08.0-0.zip
- SHA256: `58a6f9ae269756231d2f9aa6cba39d75fec6deacaf3c4a50683383b5f3d5a527`
- Only included in Windows builds (under `_internal/poppler/`); fetched at build time by `scripts/fetch_poppler.py`. Source code for Poppler is available at https://poppler.freedesktop.org/ and https://github.com/oschwartz10612/poppler-windows.

## Pillow

- Project: https://python-pillow.org / https://github.com/python-pillow/Pillow
- License: MIT-CMU / HPND (see `licenses/Pillow-LICENSE`)
- Used for downsampling uploaded images before vision requests; installed from PyPI and bundled by PyInstaller.

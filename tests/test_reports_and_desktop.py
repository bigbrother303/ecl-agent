"""交付物生成与桌面启动辅助函数测试。"""
from __future__ import annotations

import socket
from pathlib import Path

import pandas as pd
import pytest

from conftest import ROOT, http_json

from core import pipeline, report_gen


def _sample_results(tmp_path):
    return pipeline.run_pipeline(ROOT / 'data' / '输入模板.xlsx', out_dir=tmp_path / 'o', base=ROOT)['results']


def test_reports_contents_and_work_orders(tmp_path):
    results = _sample_results(tmp_path)
    outs = report_gen.generate_reports(results, [{'row': 9, 'code': '000001', 'name': '坏数据公司',
                                                   'year': '2024', 'error': '账龄分档不完整'}],
                                      tmp_path / 'out', '20260101_000000')
    assert set(outs) == {'excel', 'markdown', 'docx', 'pptx'}
    for k in ('excel', 'markdown', 'docx'):
        assert Path(outs[k]).is_file(), k
    import zipfile
    with zipfile.ZipFile(outs['docx']) as zf:
        assert 'word/document.xml' in zf.namelist()
        doc_xml = zf.read('word/document.xml').decode('utf-8')
        assert '中联重科' in doc_xml and '工程机械行业应收账款' in doc_xml
        from xml.etree import ElementTree as ET
        ET.fromstring(doc_xml)
    df = pd.read_excel(outs['excel'], sheet_name='对比结果')
    assert len(df) == len(results)
    for col in ['股票代码', '公司', '年份', '盲算M0(%)', '公司自披露(%)', 'M0与披露差(pp)', '历史均值基准(%)', '行业平均(%)']:
        assert col in df.columns
    orders = pd.read_excel(outs['excel'], sheet_name='复核工单(模拟)')
    # 中联重科 2024 差 13.58pp > 3pp，应进工单；输入错误行也应进工单
    assert any((orders['公司'] == '中联重科') & (orders['年份'].astype(str) == '2024'))
    assert any(orders['公司'] == '坏数据公司')
    md = Path(outs['markdown']).read_text(encoding='utf-8')
    assert '中联重科' in md and '盲算M0' in md and '坏数据公司' in md
    assert 'Agent A/B 不读取公司披露值' in md
    # 阈值以下的样本（三一重工 2024 +1.4pp）不进工单
    assert not any((orders['公司'] == '三一重工') & (orders['年份'].astype(str) == '2024'))


def test_reports_empty_and_missing_disclosure(tmp_path):
    outs = report_gen.generate_reports([], [], tmp_path / 'out', '20260101_000001')
    assert Path(outs['excel']).is_file() and Path(outs['markdown']).is_file() and Path(outs['docx']).is_file()
    md = Path(outs['markdown']).read_text(encoding='utf-8')
    assert '有效样本：0' in md

    # 未收录披露值（disclosed_rate/diff 为 None）也不能格式化崩溃
    rows = [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['688777', '无披露公司', 2024, 1000, 600, 200, 100, 50, 30, 20],
    ]
    from conftest import save_xlsx
    p = save_xlsx(tmp_path / 'nodisc.xlsx', rows)
    res = pipeline.run_pipeline(p, out_dir=tmp_path / 'o2', base=ROOT)
    outs2 = report_gen.generate_reports(res['results'], res['errors'], tmp_path / 'out2', '20260101_000002')
    assert Path(outs2['excel']).is_file()
    md2 = Path(outs2['markdown']).read_text(encoding='utf-8')
    assert '无披露公司' in md2
    df2 = pd.read_excel(outs2['excel'], sheet_name='对比结果')
    assert pd.isna(df2.iloc[0]['公司自披露(%)'])


def test_openpyxl_and_excel_reading_do_not_modify_input(tmp_path):
    before = (ROOT / 'data' / '输入模板.xlsx').read_bytes()
    _sample_results(tmp_path)
    after = (ROOT / 'data' / '输入模板.xlsx').read_bytes()
    assert before == after


def test_desktop_port_and_instance_helpers(api_server):
    import app.desktop as desktop
    # 已被占用的端口不是 free
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        s.listen(1)
        busy = s.getsockname()[1]
        assert desktop._port_free(busy) is False
    # 已运行的本应用端口可被识别；不同 work_dir 不应被误认
    assert desktop._is_our_app(api_server['port']) is True
    assert desktop._is_our_app(api_server['port'], expected_work_dir=api_server['work']) is True
    assert desktop._is_our_app(api_server['port'], expected_work_dir='/tmp/other-ecl-workdir') is False
    assert desktop._is_our_app(1) is False


def test_docx_stdlib_fallback_writes_valid_ooxml(tmp_path):
    """不依赖 python-docx 的内置兜底生成器：任何环境都能产出可打开的 .docx。"""
    path = tmp_path / 'fallback.docx'
    report_gen._write_docx_stdlib(
        [{'name': '测试公司', 'year': '2024', 'm0_rate': 0.2, 'disclosed_rate': None,
          'diff_m0_vs_disclosed_pp': None, 'hist_mean_rate': None}],
        [{'公司': '测试公司', '年份': '2024', '问题': '差异超阈值', '建议': '复核', '状态': '待复核'}],
        path,
    )
    import zipfile
    from xml.etree import ElementTree as ET
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        assert {'[Content_Types].xml', '_rels/.rels', 'word/document.xml'} <= names
        xml = zf.read('word/document.xml').decode('utf-8')
        ET.fromstring(xml)
        assert '测试公司' in xml and '差异超阈值' in xml and '—' in xml


def test_report_failure_is_written_to_log(tmp_path, monkeypatch):
    import sys
    import zipfile
    from conftest import save_xlsx
    rows = [
        ['股票代码', '公司名称', '年份', '应收账款合计', '1年以内', '1-2年', '2-3年', '3-4年', '4-5年', '5年以上'],
        ['000157', '中联重科', 2024, 1000, 600, 200, 100, 50, 30, 20],
    ]
    p = save_xlsx(tmp_path / 'r.xlsx', rows)
    res = pipeline.run_pipeline(p, out_dir=tmp_path / 'o', base=ROOT)
    # 强制 Word / PPT 两条生成路径都失败
    monkeypatch.setitem(sys.modules, 'docx', None)
    monkeypatch.setitem(sys.modules, 'pptx', None)
    def boom(*a, **k):
        raise OSError('simulated disk full')
    monkeypatch.setattr(report_gen, '_write_docx_stdlib', boom)
    outs = report_gen.generate_reports(res['results'], res['errors'], tmp_path / 'out', '20260101_000003')
    assert outs['docx'] is None and outs['pptx'] is None
    log = tmp_path / 'logs' / 'server.log'
    assert log.is_file()
    text = log.read_text(encoding='utf-8')
    assert 'Word 报告生成失败' in text and 'simulated disk full' in text
    assert 'PPT 报告生成失败' in text


def test_version_consistency_across_sources(tmp_path):
    """VERSION 为单一来源：server/installer/workflow/README 与同步脚本一致。"""
    import re
    import shutil
    version = (ROOT / 'VERSION').read_text(encoding='utf-8').strip()
    assert version
    server_version = __import__('app.server', fromlist=['APP_VERSION']).APP_VERSION
    assert server_version == version
    iss = (ROOT / 'installer' / 'ecl-agent.iss').read_text(encoding='utf-8')
    m = re.search(r'#define\s+MyAppVersion\s+"([^"]+)"', iss)
    assert m and m.group(1) == version
    wf = (ROOT / '.github' / 'workflows' / 'build.yml').read_text(encoding='utf-8')
    assert 'steps.ver.outputs.version' in wf and 'scripts/sync_version.py' in wf
    import re as _re
    assert not _re.search(r'ECL-Agent-Setup-\d+\.\d+\.\d+\.exe', wf)  # workflow 不写死版本资产名
    readme = (ROOT / 'README.md').read_text(encoding='utf-8')
    assert f'ECL-Agent-Setup-{version}.exe' in readme
    # 同步脚本：修改 VERSION 后能把 .iss 版本同步过去（在临时副本上验证）
    tmp_repo = tmp_path / 'repo'
    (tmp_repo / 'installer').mkdir(parents=True)
    (tmp_repo / 'VERSION').write_text('9.9.9\n', encoding='utf-8')
    (tmp_repo / 'installer' / 'ecl-agent.iss').write_text(iss, encoding='utf-8')
    import importlib.util
    spec = importlib.util.spec_from_file_location('sync_version', ROOT / 'scripts' / 'sync_version.py')
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    assert mod.sync_installer(tmp_repo) == '9.9.9'
    assert '#define MyAppVersion "9.9.9"' in (tmp_repo / 'installer' / 'ecl-agent.iss').read_text(encoding='utf-8')

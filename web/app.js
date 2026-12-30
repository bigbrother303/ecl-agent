/* ECL Agent 前端逻辑：上传 → 智能识表/映射 → 三 Agent 画布实时运行 → 结果交付 */
(() => {
  'use strict';

  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => [...root.querySelectorAll(s)];

  const FIELD_LABELS = {
    code: '股票代码', name: '公司名称', year: '年份 / 报告期', ar_total: '应收账款合计',
    age_1y: '1年以内', age_1_2y: '1-2年', age_2_3y: '2-3年', age_3_4y: '3-4年', age_4_5y: '4-5年',
    age_5py: '5年以上', age_3py_merged: '3年以上合并', disclosed_comp_rate: '公司自披露综合计提率',
    actual_writeoff: '实际核销额', prov_total: '坏账准备合计',
  };
  const PREVIEW_FIELDS = ['code', 'name', 'year', 'ar_total', 'age_1y', 'age_1_2y', 'age_2_3y', 'age_3_4y', 'age_4_5y', 'age_5py', 'age_3py_merged', 'disclosed_comp_rate', 'actual_writeoff'];
  const FIELD_ORDER = ['code', 'name', 'year', 'ar_total', 'age_1y', 'age_1_2y', 'age_2_3y', 'age_3_4y', 'age_4_5y', 'age_5py', 'age_3py_merged', 'disclosed_comp_rate', 'actual_writeoff', 'prov_total'];
  const REQUIRED = new Set(['ar_total']);
  const EDGES = [
    { id: 'input-a', from: 'input', to: 'a', label: '原始表格' },
    { id: 'a-b', from: 'a', to: 'b', label: '标准化账龄数据' },
    { id: 'b-c', from: 'b', to: 'c', label: '盲算结果（锁定）' },
    { id: 'c-reports', from: 'c', to: 'reports', label: '判卷结果 + 工单' },
  ];
  const OUTPUT_META = {
    excel: { label: 'Excel 对比底稿', ext: 'XLSX' },
    docx: { label: 'Word 对比报告', ext: 'DOCX' },
    pptx: { label: 'PPT 汇报', ext: 'PPTX' },
    markdown: { label: 'Markdown 摘要', ext: 'MD' },
  };

  const S = {
    meta: null, settings: { ai_base_url: '', ai_model: '', ai_api_key_set: false },
    ingest: null, mapping: null, activeNode: null, es: null, running: false,
    nodeEvents: {}, results: null, edgeState: {}, ctx: null,
    ws: null, backtest: null,
  };

  // ---------- 基础 ----------
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const pct = (v, d = 2) => (v === null || v === undefined || Number.isNaN(v)) ? '—' : (Number(v) * 100).toFixed(d) + '%';
  const num = (v, d = 2) => (v === null || v === undefined || Number.isNaN(v)) ? '—' : Number(v).toLocaleString('zh-CN', { maximumFractionDigits: d });
  const pp = (v) => (v === null || v === undefined || Number.isNaN(v)) ? '—' : (v >= 0 ? '+' : '') + Number(v).toFixed(2);

  function toast(msg, type = '') {
    const el = document.createElement('div');
    el.className = 'toast ' + type;
    el.textContent = msg;
    $('#toastWrap').appendChild(el);
    setTimeout(() => { el.style.opacity = '0'; el.style.transition = 'opacity .3s'; setTimeout(() => el.remove(), 320); }, 3600);
  }

  async function api(path, opts = {}) {
    const r = await fetch(path, opts);
    let d;
    try { d = await r.json(); } catch (e) { throw new Error('本地服务返回异常（HTTP ' + r.status + '）'); }
    return d;
  }

  function busy(show, text = '正在处理…', sub = '') {
    const m = $('#busyMask');
    if (show) {
      $('#busyText').textContent = text;
      $('#busySub').textContent = sub;
      m.hidden = false;
    } else m.hidden = true;
  }

  function showView(name) {
    ['workspace', 'upload', 'prepare', 'workbench', 'backtest'].forEach((v) => {
      const el = $('#view' + v[0].toUpperCase() + v.slice(1));
      if (el) el.hidden = (v !== name);
    });
    const activeTab = name === 'backtest' ? 'backtest'
      : (name === 'workspace' || (name === 'workbench' && S.ingest && S.ingest.mode === 'workspace')) ? 'workspace' : 'upload';
    $$('.nav-tab').forEach((b) => b.classList.toggle('active', b.dataset.view === activeTab));
    window.scrollTo({ top: 0, behavior: 'auto' });
  }

  // ---------- 初始化 ----------
  async function init() {
    bindEvents();
    bindWorkspaceEvents();
    if (window.ResizeObserver) {
      const ro = new ResizeObserver(() => {
        if (!$('#viewWorkbench').hidden) requestAnimationFrame(layoutCanvas);
      });
      ro.observe($('#canvasNodes'));
    }
    try {
      const [meta, settings] = await Promise.all([api('/api/meta'), api('/api/settings')]);
      S.meta = meta;
      if (settings.ok) S.settings = settings.settings;
    } catch (e) {
      toast('连接本地服务失败：' + e.message, 'err');
    }
    updateAiPill();
    showView('workspace');
    try { await loadWorkspace(); } catch (e) { /* keep empty workspace usable */ }
  }

  function hasAI() {
    return !!(S.settings.ai_base_url && S.settings.ai_model && S.settings.ai_api_key_set);
  }

  function updateAiPill() {
    const pill = $('#aiPill');
    const on = hasAI();
    pill.classList.toggle('on', on);
    $('#aiPillText').textContent = on ? `AI 分析：${S.settings.ai_model}` : 'AI：未配置（点击设置）';
  }

  function bindEvents() {
    const drop = $('#dropzone'), input = $('#fileInput');
    $('#btnPick').addEventListener('click', (e) => { e.stopPropagation(); input.click(); });
    drop.addEventListener('click', (e) => { if (e.target.closest('button') || e.target.closest('input')) return; input.click(); });
    input.addEventListener('change', () => { if (input.files[0]) { const f = input.files[0]; input.value = ''; handleFile(f); } });
    ['dragenter', 'dragover'].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add('hover'); }));
    ['dragleave', 'drop'].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove('hover'); }));
    drop.addEventListener('drop', (e) => { const f = e.dataTransfer.files[0]; if (f) handleFile(f); });
    $('#btnSample').addEventListener('click', loadSample);

    $('#btnBackUpload').addEventListener('click', () => showView('upload'));
    $('#btnBackPrepare').addEventListener('click', () => {
      closeStream();
      if (S.ingest && S.ingest.mode === 'workspace') showView('workspace'); else showView('prepare');
    });
    $('#btnRemap').addEventListener('click', remap);
    $('#btnRun').addEventListener('click', startRun);

    $('#btnSettings').addEventListener('click', openSettings);
    $('#aiPill').addEventListener('click', openSettings);
    $('#btnHistory').addEventListener('click', openHistory);
    $('#btnExit').addEventListener('click', () => {
      if (!confirm('确认退出 ECL Agent？退出后本地服务将关闭，已生成文件仍保留在输出文件夹。')) return;
      fetch('/api/shutdown', { method: 'POST' }).finally(() => {
        document.body.innerHTML = '<div style="display:grid;place-items:center;height:100vh;color:var(--muted);font-family:sans-serif">ECL Agent 已退出，可关闭此页面。</div>';
      });
    });

    // 设置弹窗
    $$('[data-close]').forEach((b) => b.addEventListener('click', () => { $('#' + b.dataset.close).hidden = true; }));
    $$('#settingsModal, #historyModal').forEach((m) => m.addEventListener('click', (e) => { if (e.target === m) m.hidden = true; }));
    $$('.chip-btn[data-preset]').forEach((b) => b.addEventListener('click', () => applyPreset(b.dataset.preset)));
    $('#btnTestAI').addEventListener('click', testAI);
    $('#btnSaveSettings').addEventListener('click', saveSettings);
    $('#btnRunAdvice').addEventListener('click', runAdvice);
    $('#btnImportGguf').addEventListener('click', () => $('#llmGgufInput').click());
    $('#llmGgufInput').addEventListener('change', () => {
      const f = $('#llmGgufInput').files[0];
      if (f) { importGguf(f); $('#llmGgufInput').value = ''; }
    });
    $('#btnStartLocal').addEventListener('click', startLocalModel);
    $('#btnStopLocal').addEventListener('click', stopLocalModel);

    $('#btnOpenFolder').addEventListener('click', openFolder);
    $('#btnOpenFolderTop').addEventListener('click', openFolder);
    $('#btnAgain').addEventListener('click', () => { closeStream(); showView((S.ingest && S.ingest.mode === 'workspace') ? 'workspace' : 'upload'); });

    $('#drawerClose').addEventListener('click', closeDrawer);
    $$('.node').forEach((n) => n.addEventListener('click', () => openDrawer(n.dataset.node)));
    window.addEventListener('resize', () => { if (!$('#viewWorkbench').hidden) layoutCanvas(); });
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') { closeDrawer(); $$('.modal-mask').forEach((m) => m.hidden = true); } });
  }

  // ---------- 上传 / 示例 ----------
  async function handleFile(file) {
    if (!/\.(xlsx|xlsm|xls|csv)$/i.test(file.name)) { toast('仅支持 .xlsx / .xlsm / .xls / .csv 文件', 'err'); return; }
    const loading = $('#uploadLoading');
    $('#uploadLoadingText').textContent = hasAI() ? `AI（${S.settings.ai_model}）正在读表…` : '正在识别表格…';
    loading.hidden = false;
    try {
      const fd = new FormData();
      fd.append('file', file, file.name);
      const res = await api('/api/upload', { method: 'POST', body: fd });
      if (!res.ok) throw new Error(res.error || '识表失败');
      applyIngest(res);
    } catch (e) {
      toast(e.message || '识表失败', 'err');
    } finally {
      loading.hidden = true;
    }
  }

  async function loadSample() {
    busy(true, '载入示例数据…');
    try {
      const res = await api('/api/sample', { method: 'POST' });
      if (!res.ok) throw new Error(res.error || '载入失败');
      applyIngest(res);
    } catch (e) {
      toast(e.message, 'err');
    } finally { busy(false); }
  }

  function applyIngest(res) {
    S.ingest = res;
    S.mapping = JSON.parse(JSON.stringify(res.mapping || {}));
    S.mapping.columns = S.mapping.columns || {};
    $('#btnBackPrepare').textContent = '← 返回映射';
    renderPrepare();
    showView('prepare');
  }

  // ---------- 映射 / 预览 ----------
  function currentSheetProfile() {
    if (!S.ingest) return null;
    return (S.ingest.profiles || []).find((p) => p.name === S.mapping.sheet) || (S.ingest.profiles || [])[0] || null;
  }

  function headersFor(sheet, row) {
    const p = (S.ingest.profiles || []).find((x) => x.name === sheet);
    if (p && row >= 1 && row <= (p.preview_rows || []).length) {
      return p.preview_rows[row - 1].map((x) => x || '');
    }
    if (S.ingest.info && S.ingest.info.sheet === sheet && Number(S.ingest.info.header_row) === Number(row)) {
      return S.ingest.info.header_labels || [];
    }
    return (p && p.preview_rows && p.preview_rows.length) ? (p.preview_rows[Math.min(p.header_row_guess, p.preview_rows.length) - 1] || []) : [];
  }

  function resolveColIndex(val, headers) {
    if (val === null || val === undefined || val === '') return null;
    if (typeof val === 'number' && Number.isInteger(val)) return val;
    const s = String(val).trim();
    if (/^\d+$/.test(s) && Number(s) < headers.length) return Number(s);
    let idx = headers.findIndex((h) => String(h).trim() === s);
    if (idx >= 0) return idx;
    idx = headers.findIndex((h) => { const hs = String(h).trim(); return s.length >= 2 && hs && (s.includes(hs) || hs.includes(s)); });
    if (idx >= 0) return idx;
    if (/^[A-Za-z]{1,3}$/.test(s)) {
      let n = 0; for (const ch of s.toUpperCase()) n = n * 26 + (ch.charCodeAt(0) - 64);
      return n - 1 < headers.length ? n - 1 : null;
    }
    return null;
  }

  function columnSample(sheet, headerRow, colIdx) {
    const p = (S.ingest.profiles || []).find((x) => x.name === sheet);
    if (!p || colIdx === null || colIdx === undefined) return '';
    const rows = p.preview_rows || [];
    for (let i = Math.max(0, headerRow); i < rows.length; i++) {
      const v = rows[i] && rows[i][colIdx];
      if (v !== undefined && v !== null && String(v).trim() !== '') return String(v).trim();
    }
    return '';
  }

  function sampleText(sheet, headerRow, colIdx) {
    if (colIdx === null || colIdx === undefined) return '—';
    const smp = columnSample(sheet, headerRow, colIdx);
    return smp || '—';
  }

  function renderPrepare() {
    const d = S.ingest;
    const info = d.info, diag = d.diagnosis;
    $('#prepareFileName').textContent = d.file_name || '未命名文件';
    $('#prepareMetaLine').textContent = `${info.sheet || '—'} · 表头第 ${info.header_row} 行 · 单位 ${info.unit} · 解析出 ${info.n_rows} 行`;
    const badge = $('#prepareModeBadge');
    badge.className = 'mode-badge ' + (d.mode || 'rules');
    badge.textContent = d.mode === 'ai' ? 'AI 语义识表' : d.mode === 'manual' ? '手动映射' : '内置规则识表';

    const aiNote = $('#aiNote');
    let notes = [];
    const conf = d.mapping && d.mapping.confidence;
    if (d.ai_error) notes.push('AI 识表提示：' + d.ai_error + '。已自动回退到内置规则识别，可手动修改下方映射。');
    else if (d.mode !== 'ai' && !hasAI()) notes.push('当前使用内置规则识表（未配置 API Key）。字段已自动映射，请核对；配置 AI 后可用于表头不规范的表格。');
    if (notes.length) {
      aiNote.textContent = notes.join(' ');
      aiNote.classList.toggle('warn', !!d.ai_error);
      aiNote.hidden = false;
    } else aiNote.hidden = true;

    const src = (d.mapping && d.mapping.source) || '';
    let srcText = (d.mapping && d.mapping.notes) ? d.mapping.notes : (src === 'ai' ? '由 AI 语义识别，可手动修正' : src === 'manual' ? '已按手动映射解析' : '内置规则识别，可手动修正');
    if (d.mode === 'ai' && conf !== null && conf !== undefined) srcText = `AI 语义识别 · 置信度 ${Math.round(conf * 100)}% · 可手动修正`;
    $('#mappingSourceNote').textContent = srcText;

    // 顶部控件
    const selSheet = $('#selSheet');
    selSheet.innerHTML = (d.profiles || []).map((p) => `<option value="${esc(p.name)}" title="${p.n_rows} 行 × ${p.n_cols} 列">${esc(p.name)}</option>`).join('');
    selSheet.value = S.mapping.sheet || info.sheet || '';
    $('#inpHeaderRow').value = S.mapping.header_row || info.header_row || 1;
    $('#selUnit').value = S.mapping.unit || info.unit || '千元';
    $('#selRateUnit').value = S.mapping.rate_unit || info.rate_unit || 'auto';
    $('#inpDefaultYear').value = S.mapping.default_year || '';

    renderMappingFields();
    renderPrepareWarnings();

    // 预览表
    const fieldsInPreview = PREVIEW_FIELDS.filter((k) => (d.preview || []).some((r) => k in r) || (k === 'code' || k === 'name' || k === 'year' || k === 'ar_total'));
    let th = '<tr>' + fieldsInPreview.map((k) => `<th>${esc(FIELD_LABELS[k] || k)}</th>`).join('') + '</tr>';
    let tb = '';
    (d.preview || []).forEach((r) => {
      tb += '<tr>' + fieldsInPreview.map((k) => {
        let v = r[k];
        if (k === 'disclosed_comp_rate') v = v === null || v === undefined ? '—' : (Number(v) * 100).toFixed(2) + '%';
        else if (typeof v === 'number') v = num(v, 2);
        return `<td>${esc(v ?? '—')}</td>`;
      }).join('') + '</tr>';
    });
    if (!tb) tb = `<tr><td colspan="${fieldsInPreview.length}" style="text-align:center;color:var(--dim)">暂无数据行，请调整字段映射后重新解析</td></tr>`;
    $('#previewTable').innerHTML = th + tb;
    $('#previewSummary').textContent = `${info.n_rows} 行 · 已跳过 ${info.skipped_rows ?? 0} 行（标题/合计等）· 映射 ${Object.keys(S.mapping.columns || {}).length} 个字段`;

    const banner = $('#readyBanner');
    if (diag.ready) {
      banner.className = 'ready-banner ok';
      banner.innerHTML = `必需字段已齐全：应收账款合计 + 账龄分档${diag.has_six ? '（六档）' : '（四档合并）'}。可以开始计量；如需调整，请修改映射后点击「按当前映射重新解析」。`;
    } else {
      banner.className = 'ready-banner bad';
      banner.innerHTML = '暂不能开始计量，缺少：<b>' + esc((diag.missing || []).join('；')) + '</b>。请在下方字段映射中补齐，然后点击「按当前映射重新解析」。';
    }
    banner.hidden = false;

    $('#btnRun').disabled = !diag.ready;
    $('#actionInfo').textContent = diag.ready
      ? `已识别 ${diag.row_count} 行有效数据，采用${diag.has_six ? '六档迁徙' : '四档简化'}口径。点击后将运行 Agent A→B→C 并在本机生成交付物。`
      : '请先补全必需字段映射并重新解析。';
    $('#remapStatus').textContent = '';
  }

  function renderMappingFields() {
    const wrap = $('#mappingFields');
    const headers = headersFor(S.mapping.sheet, Number(S.mapping.header_row || 1));
    const cols = S.mapping.columns || {};
    wrap.innerHTML = FIELD_ORDER.map((k) => {
      const idx = resolveColIndex(cols[k], headers);
      let opts = '<option value="">— 未映射 —</option>';
      headers.forEach((h, i) => {
        const label = `第${i + 1}列：${h || '（空表头）'}`;
        opts += `<option value="${i}" ${idx === i ? 'selected' : ''}>${esc(label)}</option>`;
      });
      const mapped = idx !== null && idx !== undefined;
      const label = mapped ? `示例：${esc(sampleText(S.mapping.sheet, Number(S.mapping.header_row || 1), idx))}` : '未映射（不读取该列）';
      return `<div class="mapping-row ${REQUIRED.has(k) ? 'required' : ''} ${mapped ? 'mapped' : ''}" data-field="${k}">
        <span class="m-label" title="${esc(FIELD_LABELS[k] || k)}">${esc(FIELD_LABELS[k] || k)}</span>
        <div class="m-control">
          <select data-map-field="${k}" class="${mapped ? '' : 'unmapped'}">${opts}</select>
          <span class="m-sample" data-sample-field="${k}">${label}</span>
        </div>
      </div>`;
    }).join('');
    $$('#mappingFields select').forEach((sel) => {
      sel.addEventListener('change', () => {
        const k = sel.dataset.mapField;
        S.mapping.columns = S.mapping.columns || {};
        let idx = null;
        if (sel.value === '') delete S.mapping.columns[k];
        else { idx = Number(sel.value); S.mapping.columns[k] = idx; }
        const row = sel.closest('.mapping-row');
        row.classList.toggle('mapped', sel.value !== '');
        sel.classList.toggle('unmapped', sel.value === '');
        const smpEl = row.querySelector(`.m-sample[data-sample-field="${k}"]`);
        if (smpEl) smpEl.textContent = sel.value === '' ? '未映射（不读取该列）' : `示例：${sampleText(S.mapping.sheet, Number(S.mapping.header_row || 1), idx)}`;
      });
    });
  }

  function renderPrepareWarnings() {
    const box = $('#prepareWarnings');
    const diag = S.ingest.diagnosis || {};
    const info = S.ingest.info || {};
    const arr = [...(diag.warnings || []), ...(info.warnings || [])];
    const uniq = [...new Set(arr)];
    if (!uniq.length) { box.hidden = true; box.innerHTML = ''; return; }
    box.hidden = false;
    box.innerHTML = uniq.map((w) => `<div class="warn-item">${esc(w)}</div>`).join('');
  }

  function collectMapping() {
    const columns = {};
    $$('#mappingFields select').forEach((sel) => {
      if (sel.value !== '') columns[sel.dataset.mapField] = Number(sel.value);
    });
    const dy = $('#inpDefaultYear').value.trim();
    return {
      sheet: $('#selSheet').value,
      header_row: Number($('#inpHeaderRow').value) || 1,
      unit: $('#selUnit').value,
      rate_unit: $('#selRateUnit') ? $('#selRateUnit').value : 'auto',
      default_year: dy || null,
      columns,
      skip_row_patterns: (S.mapping && S.mapping.skip_row_patterns) || ['合计', '小计', '总计'],
    };
  }

  async function remap() {
    if (!S.ingest) return;
    const mapping = collectMapping();
    busy(true, '按当前映射重新解析…');
    try {
      const res = await api('/api/remap', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ job_id: S.ingest.job_id, mapping }),
      });
      if (!res.ok) throw new Error(res.error || '解析失败');
      S.ingest = res;
      S.mapping = JSON.parse(JSON.stringify(res.mapping || mapping));
      S.mapping.columns = S.mapping.columns || {};
      renderPrepare();
      toast(res.diagnosis.ready ? '映射已更新，可以开始计量' : '映射已更新，但仍有必需字段缺失', res.diagnosis.ready ? 'ok' : '');
    } catch (e) {
      toast(e.message, 'err');
    } finally { busy(false); }
  }

  // ---------- 画布 / 运行 ----------
  function initCanvasData() {
    S.nodeEvents = {}; S.results = null; S.edgeState = {};
    EDGES.forEach((e) => { S.edgeState[e.id] = { status: 'idle', label: e.label }; });
    const info = S.ingest.info;
    // 重置节点
    $$('.node').forEach((n) => {
      n.dataset.status = n.dataset.node === 'input' ? 'done' : 'idle';
      n.classList.remove('active');
      const st = $('.node-state', n);
      st.dataset.state = n.dataset.node === 'input' ? 'done' : 'idle';
    });
    const body = (k) => $(`.node-body[data-body="${k}"]`);
    body('input').innerHTML = '';
    body('a').innerHTML = '<div class="node-idle">等待输入</div>';
    body('b').innerHTML = '<div class="node-idle">不使用公司披露数据</div>';
    body('c').innerHTML = '<div class="node-idle">盲算锁定后读取披露数据</div>';
    body('reports').innerHTML = '<div class="node-idle">等待判卷结果</div>';

    // 输入节点内容
    const modeLabel = S.ingest.mode === 'ai' ? 'AI 语义识表' : S.ingest.mode === 'manual' ? '手动映射' : S.ingest.mode === 'workspace' ? '证据工作区' : '规则识表';
    const fname = S.ingest.file_name || '文件';
    body('input').innerHTML = `
      <div class="node-line"><b title="${esc(fname)}">${esc(fname.length > 16 ? fname.slice(0, 15) + '…' : fname)}</b></div>
      <div class="node-chips">
        <span class="chip">${esc(info.sheet || 'Sheet')}</span>
        <span class="chip">表头第 ${info.header_row} 行</span>
        <span class="chip">${esc(info.unit)}</span>
      </div>
      <div class="node-line" style="color:var(--muted)">解析出 <b>${info.n_rows}</b> 行 · ${esc(modeLabel)}</div>`;
    $('#wbFileName').textContent = fname;
    $('#wbFileSub').textContent = `${info.sheet || ''} · ${info.unit} · ${S.ingest.mapping && S.ingest.mapping.source === 'ai' ? 'AI 识表' : '映射结果'}`;
    setWbStatus('准备运行', '');
    $('#resultsCard').hidden = true;
    S.activeNode = null;
    closeDrawer();
    buildCanvasSkeleton();
    layoutCanvas();
  }

  function buildCanvasSkeleton() {
    const svg = $('#edgeSvg');
    svg.innerHTML = '';
    const labels = $('#canvasLabels');
    labels.innerHTML = '';
    EDGES.forEach((e) => {
      const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      path.setAttribute('class', 'edge-path');
      path.dataset.edge = e.id;
      path.setAttribute('fill', 'none');
      svg.appendChild(path);
      const circle = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
      circle.setAttribute('class', 'edge-pulse');
      circle.dataset.edge = e.id;
      circle.setAttribute('r', '3.6');
      circle.setAttribute('fill', '#111113');
      circle.style.display = 'none';
      svg.appendChild(circle);
      const lab = document.createElement('div');
      lab.className = 'edge-label';
      lab.dataset.edge = e.id;
      lab.textContent = e.label;
      labels.appendChild(lab);
    });
    requestAnimationFrame(() => layoutCanvas());
  }

  function layoutCanvas() {
    const wrap = $('#canvasWrap');
    const nodesWrap = $('#canvasNodes');
    if (!wrap || !nodesWrap) return;
    const w = wrap.scrollWidth, h = wrap.scrollHeight;
    const svg = $('#edgeSvg');
    svg.style.width = w + 'px'; svg.style.height = h + 'px';
    const labels = $('#canvasLabels');
    labels.style.width = w + 'px'; labels.style.height = h + 'px';
    const wrapRect = wrap.getBoundingClientRect();
    const rectOf = (key) => {
      const el = $(`.node[data-node="${key}"]`);
      const r = el.getBoundingClientRect();
      return {
        left: r.left - wrapRect.left + wrap.scrollLeft, right: r.right - wrapRect.left + wrap.scrollLeft,
        top: r.top - wrapRect.top + wrap.scrollTop, bottom: r.bottom - wrapRect.top + wrap.scrollTop,
        cy: (r.top + r.bottom) / 2 - wrapRect.top + wrap.scrollTop,
      };
    };
    S.ctx = {};
    EDGES.forEach((e) => {
      const a = rectOf(e.from), b = rectOf(e.to);
      const x1 = a.right, y1 = a.cy, x2 = b.left, y2 = b.cy;
      const dx = Math.max(26, (x2 - x1) * 0.5);
      const d = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
      const path = $(`#edgeSvg path[data-edge="${e.id}"]`);
      if (path) path.setAttribute('d', d);
      const lab = $(`#canvasLabels .edge-label[data-edge="${e.id}"]`);
      if (lab) {
        lab.style.left = ((x1 + x2) / 2) + 'px';
        lab.style.top = (Math.max(a.bottom, b.bottom) + 20) + 'px';
      }
      S.ctx[e.id] = { path, total: path ? path.getTotalLength() : 0 };
    });
    EDGES.forEach((e) => applyEdgeState(e.id));
  }

  function applyEdgeState(edgeId) {
    const st = S.edgeState[edgeId] || { status: 'idle' };
    const path = $(`#edgeSvg path[data-edge="${edgeId}"]`);
    const lab = $(`#canvasLabels .edge-label[data-edge="${edgeId}"]`);
    if (path) {
      path.style.stroke = st.status === 'done' ? 'rgba(17,17,19,.72)' : st.status === 'active' ? '#111113' : 'rgba(113,113,122,.42)';
      path.style.strokeWidth = st.status === 'idle' ? '1.6' : '2.2';
      path.style.strokeDasharray = st.status === 'idle' ? 'none' : '6 6';
      path.style.animation = st.status === 'active' ? 'dashmove 0.9s linear infinite' : 'none';
      path.style.filter = st.status === 'active' ? 'drop-shadow(0 0 4px rgba(0,0,0,.22))' : 'none';
    }
    if (lab) {
      lab.classList.toggle('active', st.status === 'active');
      lab.classList.toggle('done', st.status === 'done');
      lab.textContent = st.label || (EDGES.find((e) => e.id === edgeId) || {}).label || '';
    }
    const circle = $(`#edgeSvg circle[data-edge="${edgeId}"]`);
    if (circle) circle.style.display = st.status === 'active' ? '' : 'none';
  }

  function pulseLoop(t) {
    if (S.ctx) {
      EDGES.forEach((e, idx) => {
        const st = S.edgeState[e.id];
        const ctx = S.ctx[e.id];
        const circle = $(`#edgeSvg circle[data-edge="${e.id}"]`);
        if (!ctx || !circle) return;
        if (st && st.status === 'active' && ctx.path && ctx.total) {
          const p = ((t / 1100) + idx * 0.19) % 1;
          const pt = ctx.path.getPointAtLength(ctx.total * p);
          circle.setAttribute('cx', pt.x);
          circle.setAttribute('cy', pt.y);
        }
      });
    }
    requestAnimationFrame(pulseLoop);
  }

  function setNodeStatus(stage, status) {
    stage = String(stage || '').toLowerCase();
    const node = $(`.node[data-node="${stage}"]`);
    if (!node) return;
    node.dataset.status = status;
    const st = $('.node-state', node);
    if (st) st.dataset.state = status;
    const body = $(`.node-body[data-body="${stage}"]`);
    if (body && status === 'running') {
      if (!body.querySelector('.running-line')) body.innerHTML = '<div class="node-line running-line" style="display:flex;gap:8px;align-items:center"><span class="spinner"></span>运行中…</div>';
    }
  }

  function setWbStatus(text, cls) {
    const el = $('#wbStatus');
    el.className = 'wb-status ' + (cls || '');
    $('#wbStatusText').textContent = text;
  }

  function setEdge(edgeId, status, label) {
    const st = S.edgeState[edgeId] || (S.edgeState[edgeId] = {});
    st.status = status;
    if (label) st.label = label;
    applyEdgeState(edgeId);
  }

  function startRun() {
    if (!S.ingest || !S.ingest.diagnosis.ready) { toast('请先补全字段映射', 'err'); return; }
    closeStream();
    S.running = true;
    S.nodeEvents = {}; S.results = null;
    showView('workbench');
    initCanvasData();
    setWbStatus('流水线运行中…', 'running');
    const es = new EventSource('/api/run/stream?job=' + encodeURIComponent(S.ingest.job_id));
    S.es = es;
    const queue = [];
    let draining = false;

    const drain = async () => {
      if (draining) return;
      draining = true;
      while (queue.length) {
        const ev = queue.shift();
        await applyEvent(ev);
        await sleep(ev.stage === 'finished' || ev.stage === 'error' ? 0 : 360);
      }
      draining = false;
    };

    es.onmessage = (m) => {
      let ev;
      try { ev = JSON.parse(m.data); } catch (e) { return; }
      queue.push(ev);
      drain();
    };
    es.onerror = () => {
      // 服务端正常结束时也会触发 error；若队列还有事件或已 finished 则忽略
      if (!queue.length && !draining && S.running) {
        // 可能是连接中断，读一下最终结果不现实；提示用户
        const last = Object.values(S.nodeEvents).pop();
        if (!S.results) {
          setWbStatus('连接中断', 'error');
          toast('与本地服务的连接中断，请重试', 'err');
          S.running = false;
        }
      }
      es.close();
    };
  }

  function closeStream() {
    if (S.es) { try { S.es.close(); } catch (e) {} S.es = null; }
    S.running = false;
  }

  async function applyEvent(ev) {
    const stage = String(ev.stage || '').toLowerCase();
    if (stage === 'run') {
      setWbStatus(ev.message || '流水线运行中…', 'running');
      return;
    }
    if (stage === 'error') {
      S.running = false;
      closeStream();
      setWbStatus('运行出错', 'error');
      const node = String(ev.node || '').toLowerCase() || currentRunningNode();
      if (node) setNodeStatus(node, 'error');
      toast('运行出错：' + (ev.message || '未知错误'), 'err');
      const card = $('#resultsCard');
      card.hidden = false;
      $('#errorBanner').hidden = false;
      $('#errorBanner').textContent = '运行出错：' + (ev.message || '未知错误');
      $('#resultsSub').textContent = '';
      $('#resultSummary').innerHTML = '';
      $('#resultTable').innerHTML = '';
      $('#downloads').innerHTML = '';
      $('#issuesBox').hidden = true;
      return;
    }
    if (stage === 'finished') {
      S.running = false;
      closeStream();
      S.results = ev.result;
      S.nodeEvents.finished = ev.result;
      renderResults(ev.result);
      setWbStatus('计量完成', 'done');
      renderReportsNode(ev.result.outputs || {});
      requestAnimationFrame(layoutCanvas);
      setEdge('c-reports', 'done', '交付物已生成');
      if (S.activeNode) openDrawer(S.activeNode, true);
      setTimeout(() => {
        const card = $('#resultsCard');
        if (card && !card.hidden) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }, 260);
      return;
    }
    // A / B / C / reports
    if (ev.status === 'running') {
      S.nodeEvents[stage] = Object.assign(S.nodeEvents[stage] || {}, { running: true, message: ev.message });
      setNodeStatus(stage, 'running');
      setWbStatus(ev.message || '运行中…', 'running');
      const inEdge = EDGES.find((e) => e.to === stage);
      if (inEdge) setEdge(inEdge.id, 'active');
      if (stage === 'reports') {
        // 交付物节点没有单独入边 c-reports active
      }
      if (S.activeNode === stage) openDrawer(stage, true);
      return;
    }
    if (ev.status === 'done') {
      S.nodeEvents[stage] = Object.assign({}, S.nodeEvents[stage] || {}, ev, { running: false });
      setNodeStatus(stage, 'done');
      setWbStatus(ev.message || '完成', 'running');
      renderNodeBody(stage, ev);
      requestAnimationFrame(layoutCanvas);
      const edgeInfo = {
        a: ['input-a', 'a-b'],
        b: ['a-b', 'b-c'],
        c: ['b-c', 'c-reports'],
        reports: ['c-reports', null],
      }[stage] || [];
      if (stage === 'a') {
        setEdge('input-a', 'done', `原始表格 → ${ev.n_input} 行`);
        setEdge('a-b', 'idle');
        if (ev.n_valid > 0) setEdge('a-b', 'active');
        if (ev.n_valid === 0) {
          // 全部被拦截时后续不会产生结果，仍继续等 finished
        }
      } else if (stage === 'b') {
        setEdge('a-b', 'done', `标准化账龄 × ${ev.results ? ev.results.length : 0}`);
        setEdge('b-c', 'active');
      } else if (stage === 'c') {
        setEdge('b-c', 'done', `盲算 M0/M1 × ${ev.results ? ev.results.length : 0}`);
        setEdge('c-reports', 'active');
      } else if (stage === 'reports') {
        const cnt = ev.outputs ? Object.values(ev.outputs).filter(Boolean).length : 0;
        setEdge('c-reports', 'done', `交付物 × ${cnt}`);
      }
      if (S.activeNode === stage) openDrawer(stage, true);
    }
  }

  function currentRunningNode() {
    const order = ['reports', 'c', 'b', 'a'];
    for (const k of order) {
      const node = $(`.node[data-node="${k}"]`);
      if (node && node.dataset.status === 'running') return k;
    }
    return null;
  }

  function renderNodeBody(stage, ev) {
    const body = $(`.node-body[data-body="${stage}"]`);
    if (!body) return;
    if (stage === 'a') {
      const nErr = (ev.errors || []).length;
      body.innerHTML = `
        <div class="node-line">校验通过 <b>${ev.n_valid}</b> / ${ev.n_input} 行</div>
        <div class="node-chips">
          <span class="chip ${ev.n_valid ? 'good' : 'bad'}">有效 ${ev.n_valid}</span>
          <span class="chip ${nErr ? 'warn' : ''}">拦截 ${nErr}</span>
        </div>
        ${nErr ? `<div class="node-line" style="color:var(--text)">示例：${esc(String((ev.errors[0] || {}).error || '').slice(0, 34))}…</div>` : ''}`;
      return;
    }
    if (stage === 'b') {
      const rs = ev.results || [];
      const avg = rs.length ? rs.reduce((s, r) => s + (r.m0_rate || 0), 0) / rs.length : null;
      const ff = rs.length ? rs[0].forward_factor : null;
      const ffSig = rs.length ? rs[0].forward_significant : null;
      let rows = '';
      rs.slice(0, 2).forEach((r) => {
        rows += `<div class="node-mini-row"><span>${esc(String(r.name).slice(0, 6))} ${esc(r.year)}</span><b>${pct(r.m0_rate)}</b></div>`;
      });
      body.innerHTML = `
        <div class="node-line">完成 <b>${rs.length}</b> 家公司-期盲算</div>
        <div class="node-chips">
          <span class="chip cyan">均 M0 ${pct(avg)}</span>
          <span class="chip">前瞻因子 ${ff === null || ff === undefined ? '—' : Number(ff).toFixed(3)}${ffSig === false ? '（回退）' : ''}</span>
        </div>
        ${rows || '<div class="node-idle">没有可盲算的有效行</div>'}`;
      return;
    }
    if (stage === 'c') {
      const rs = ev.results || [];
      const matched = rs.filter((r) => r.disclosed_rate !== null && r.disclosed_rate !== undefined).length;
      let rows = '';
      rs.slice(0, 2).forEach((r) => {
        const d = r.diff_m0_vs_disclosed_pp;
        rows += `<div class="node-mini-row"><span>${esc(String(r.name).slice(0, 6))} ${esc(r.year)}</span><b>${d === null || d === undefined ? 'M0 ' + pct(r.m0_rate) : pp(d) + ' pp'}</b></div>`;
      });
      body.innerHTML = `
        <div class="node-line">匹配披露值 <b>${matched}</b> / ${rs.length} 条</div>
        <div class="node-chips">
          <span class="chip ${matched ? 'good' : ''}">判卷 ${matched}</span>
          <span class="chip">未收录 ${rs.length - matched}</span>
        </div>
        ${rows || '<div class="node-idle">无结果</div>'}`;
      return;
    }
    if (stage === 'reports') {
      renderReportsNode(ev.outputs || {});
    }
  }

  function renderReportsNode(outputs) {
    const body = $('.node-body[data-body="reports"]');
    if (!body) return;
    const keys = Object.keys(OUTPUT_META).filter((k) => outputs[k]);
    const chips = keys.map((k) => `<span class="chip good">${OUTPUT_META[k].ext}</span>`).join('');
    body.innerHTML = `
      <div class="node-line">已生成 <b>${keys.length}</b> 份交付物</div>
      <div class="node-chips">${chips || '<span class="chip warn">未生成</span>'}</div>
      <div class="node-line" style="color:var(--muted)">点击节点可下载 →</div>`;
  }

  // ---------- 结果渲染 ----------
  function renderResults(result) {
    const results = result.results || [];
    const errors = result.errors || [];
    const card = $('#resultsCard');
    card.hidden = false;
    $('#errorBanner').hidden = true;
    $('#resultsSub').textContent = (result.timestamp ? `运行批次 ${result.timestamp} · ` : '') + `输入 ${result.n_input} 行，有效 ${result.n_valid} 行`;

    const matched = results.filter((r) => r.disclosed_rate !== null && r.disclosed_rate !== undefined);
    const avgM0 = results.length ? results.reduce((s, r) => s + (r.m0_rate || 0), 0) / results.length : null;
    const avgAbsDiff = matched.length ? matched.reduce((s, r) => s + Math.abs(r.diff_m0_vs_disclosed_pp || 0), 0) / matched.length : null;
    $('#resultSummary').innerHTML = `
      <div class="sum-tile good"><b>${result.n_valid}</b><span>有效样本</span></div>
      <div class="sum-tile ${errors.length ? 'warn' : ''}"><b>${errors.length}</b><span>校验拦截</span></div>
      <div class="sum-tile"><b>${pct(avgM0)}</b><span>平均盲算 M0</span></div>
      <div class="sum-tile"><b>${matched.length ? pp(avgAbsDiff) + ' pp' : '—'}</b><span>平均 |M0−披露|</span></div>`;

    const cols = ['公司', '年份', '口径', '盲算 M0', 'M1 前瞻', '公司自披露', 'M0−披露 (pp)', '行业平均', '历史均值', '当年实际核销(千元)'];
    let html = '<tr>' + cols.map((c) => `<th>${c}</th>`).join('') + '</tr>';
    if (!results.length) {
      html += `<tr><td colspan="${cols.length}" style="text-align:center;color:var(--dim)">没有可计量的有效行，请检查输入数据或字段映射</td></tr>`;
    }
    results.forEach((r) => {
      const d = r.diff_m0_vs_disclosed_pp;
      const dCls = d === null || d === undefined ? '' : (Math.abs(d) > 3 ? 'warn' : '');
      html += `<tr>
        <td>${esc(r.name)}</td><td>${esc(r.year)}</td><td>${esc(r.mode)}</td>
        <td>${pct(r.m0_rate)}</td><td>${pct(r.m1_rate)}</td><td>${pct(r.disclosed_rate)}</td>
        <td class="${dCls}">${d === null || d === undefined ? '—' : pp(d)}</td>
        <td>${pct(r.industry_avg_rate)}</td><td>${pct(r.hist_mean_rate)}</td>
        <td>${r.actual_writeoff === null || r.actual_writeoff === undefined ? '—' : num(r.actual_writeoff, 2)}</td>
      </tr>`;
    });
    $('#resultTable').innerHTML = html;

    // 校验错误 / 提示
    const issues = [];
    if (errors.length) {
      issues.push('<b>输入校验拦截：</b>');
      errors.slice(0, 20).forEach((e) => {
        issues.push(`· 第 ${esc(e.row ?? '?')} 行 ${esc(e.code || '')} ${esc(e.year || '')}：${esc(e.error || '')}`);
      });
      if (errors.length > 20) issues.push(`… 另有 ${errors.length - 20} 行未显示`);
    }
    if (results.length && matched.length < results.length) {
      issues.push(`<b>提示：</b>${results.length - matched.length} 条样本没有公司披露值可对比，只输出盲算 M0/M1 与行业迁徙基准。`);
    }
    const fromInput = results.filter((r) => r.disclosed_source === 'input').length;
    if (fromInput) issues.push(`<b>提示：</b>其中 ${fromInput} 条公司披露值来自你上传表格自带的计提率列（不在预置判分参考中）。`);
    const metaWarn = (result.meta && result.meta.warnings) || [];
    metaWarn.forEach((w) => issues.push('· ' + esc(w)));
    const box = $('#issuesBox');
    if (issues.length) { box.hidden = false; box.innerHTML = issues.join('<br>'); } else { box.hidden = true; box.innerHTML = ''; }

    // 复核意见区重置
    $('#adviceBody').innerHTML = '';
    $('#adviceStatus').textContent = '';
    const advBtn = $('#btnRunAdvice');
    if (advBtn) { advBtn.disabled = false; advBtn.textContent = hasAI() ? '生成 AI 复核意见' : '生成复核意见（规则兜底）'; }

    // 下载
    const dl = [];
    Object.keys(OUTPUT_META).forEach((k) => {
      if (result.outputs && result.outputs[k]) {
        dl.push(`<a class="dl-btn" href="/api/download?name=${encodeURIComponent(result.outputs[k])}"><span class="ext">${OUTPUT_META[k].ext}</span>${OUTPUT_META[k].label}</a>`);
      }
    });
    $('#downloads').innerHTML = dl.join('') || '<span style="color:var(--muted);font-size:12px">没有生成文件（请查看运行日志 logs/server.log）</span>';
    $('#btnOpenFolder').style.display = '';
  }

  // ---------- 画布节点详情抽屉 ----------
  function openDrawer(nodeKey, keepScroll = false) {
    S.activeNode = nodeKey;
    $$('.node').forEach((n) => n.classList.toggle('active', n.dataset.node === nodeKey));
    const drawer = $('#drawer');
    drawer.classList.add('open');
    drawer.setAttribute('aria-hidden', 'false');
    const body = $('#drawerBody');
    const prevScroll = keepScroll ? body.scrollTop : 0;
    const ev = S.nodeEvents[nodeKey];
    const titles = {
      input: ['数据输入', '智能识表 · 标准化结果'],
      a: ['Agent A · 读入校验', '结构校验 · 六档勾稽 · 字段映射'],
      b: ['Agent B · 盲算计量', '迁徙率法 M0 + OLS 前瞻因子 M1'],
      c: ['Agent C · 判卷复算', '对比公司自披露 / 历史均值 / 行业均值'],
      reports: ['交付物', 'Excel · Word · PPT · Markdown · 复核工单'],
    };
    $('#drawerTitle').textContent = titles[nodeKey][0];
    $('#drawerSub').textContent = titles[nodeKey][1];

    if (nodeKey === 'input') {
      body.innerHTML = drawerInput();
    } else if (nodeKey === 'a') {
      body.innerHTML = ev && ev.status === 'done' ? drawerA(ev) : waitingHtml(nodeKey);
    } else if (nodeKey === 'b') {
      body.innerHTML = ev && ev.status === 'done' ? drawerB(ev) : waitingHtml(nodeKey);
    } else if (nodeKey === 'c') {
      body.innerHTML = ev && ev.status === 'done' ? drawerC(ev) : waitingHtml(nodeKey);
    } else if (nodeKey === 'reports') {
      body.innerHTML = ev && ev.status === 'done' ? drawerReports(ev) : waitingHtml(nodeKey);
    }
    body.scrollTop = prevScroll;
  }

  function closeDrawer() {
    S.activeNode = null;
    $$('.node').forEach((n) => n.classList.remove('active'));
    const drawer = $('#drawer');
    drawer.classList.remove('open');
    drawer.setAttribute('aria-hidden', 'true');
  }

  function waitingHtml(nodeKey) {
    const node = $(`.node[data-node="${nodeKey}"]`);
    const running = node && node.dataset.status === 'running';
    return running
      ? '<div style="display:flex;align-items:center;gap:10px;color:var(--text)"><span class="spinner"></span>该阶段正在运行，结果完成后自动更新。</div>'
      : '<p>该节点尚未运行。点击「开始计量」后，将在此显示输入、输出与口径。</p>';
  }

  function drawerInput() {
    const d = S.ingest, info = d.info, m = d.mapping || {};
    const cols = Object.entries(m.columns || {}).map(([k, v]) => {
      const c = (info.columns || {})[k];
      const label = c && c.header ? c.header : (Array.isArray(info.header_labels) && typeof v === 'number' ? info.header_labels[v] : v);
      return `<div class="drawer-kv"><div class="k">${esc(FIELD_LABELS[k] || k)}</div><div class="v">← 第 ${(c && c.index !== undefined ? c.index + 1 : (Number(v) + 1))} 列「${esc(label || '')}」</div></div>`;
    }).join('');
    return `
      <h4>本次输入</h4>
      <div class="drawer-kv"><div class="k">文件名</div><div class="v">${esc(d.file_name)}</div></div>
      <div class="drawer-kv"><div class="k">工作表</div><div class="v">${esc(info.sheet)}</div></div>
      <div class="drawer-kv"><div class="k">表头 / 单位</div><div class="v">第 ${info.header_row} 行 · ${esc(info.unit)}${m.default_year ? ' · 默认年份 ' + esc(m.default_year) : ''}</div></div>
      <div class="drawer-kv"><div class="k">识表方式</div><div class="v">${d.mode === 'ai' ? 'AI 语义识表' : d.mode === 'manual' ? '手动字段映射' : d.mode === 'workspace' ? '证据工作区' : '内置规则识表'}</div></div>
      <div class="drawer-kv"><div class="k">解析行数</div><div class="v">${info.n_rows} 行有效（跳过 ${info.skipped_rows ?? 0} 行标题/合计/说明行）</div></div>
      <h4>字段映射</h4>
      ${cols || '<p>尚未映射任何字段</p>'}`;
  }

  function drawerA(ev) {
    const errs = ev.errors || [];
    let html = `<h4>输出摘要</h4>
      <div class="drawer-kv"><div class="k">输入行数</div><div class="v">${ev.n_input} 行</div></div>
      <div class="drawer-kv"><div class="k">校验通过</div><div class="v">${ev.n_valid} 行</div></div>
      <div class="drawer-kv"><div class="k">拦截</div><div class="v">${errs.length} 行</div></div>
      <div class="drawer-kv"><div class="k">标准化字段</div><div class="v">${(ev.columns || []).map((c) => `<span class="drawer-pill">${esc(c)}</span>`).join('')}</div></div>`;
    if (errs.length) {
      html += '<h4>校验拦截明细</h4><div class="table-wrap"><table><tr><th>行</th><th>标识</th><th>年份</th><th>原因</th></tr>';
      errs.slice(0, 50).forEach((e) => {
        html += `<tr><td>${esc(e.row ?? '?')}</td><td>${esc(e.code || '')} ${esc(e.name && e.name !== e.code ? e.name : '')}</td><td>${esc(e.year || '')}</td><td style="text-align:left;white-space:normal">${esc(e.error || '')}</td></tr>`;
      });
      html += '</table></div>';
    }
    html += `<h4>口径说明</h4><ul>
      <li>六档账龄齐全时校验「六档之和 = 应收账款合计」，容差 ±2 千元（即 ±2 万元错误归零后的千元口径容差）。</li>
      <li>仅有「3年以上合并」档时按四档简化口径校验前三档 + 合并档之和。</li>
      <li>所有金额在识表阶段已换算为千元，计提率换算为小数；缺失年份按映射面板的默认年份补齐。</li></ul>`;
    return html;
  }

  function forwardFallbackText(r) {
    if (r.forward_significant) return '斜率显著，已应用前瞻因子';
    const reason = r.forward_fallback;
    const map = {
      insufficient_years: '年度样本不足 3 个，因子回退 1.0',
      missing_macro_current: '缺少当期宏观数据，因子回退 1.0',
      not_significant: '斜率不显著，因子回退 1.0',
      invalid_fit: '回归结果无效，因子回退 1.0',
      invalid_factor: '因子超出有效范围，回退 1.0',
    };
    return map[reason] || '因子按规则回退 1.0';
  }

  function drawerB(ev) {
    const rs = ev.results || [];
    let html = `<h4>盲算结果（未使用公司披露值）</h4>`;
    if (!rs.length) return html + '<p>没有可盲算的样本行，可能全部被 Agent A 拦截或年份无法解析。</p>';
    html += `<div class="table-wrap"><table><tr><th>公司</th><th>年份</th><th>口径</th><th>M0</th><th>M1</th><th>前瞻因子</th><th>历史均值</th></tr>`;
    rs.forEach((r) => {
      html += `<tr><td>${esc(r.name)}</td><td>${esc(r.year)}</td><td>${esc(r.mode)}</td><td>${pct(r.m0_rate)}</td><td>${pct(r.m1_rate)}</td><td>${r.forward_factor == null ? '—' : Number(r.forward_factor).toFixed(3)}</td><td>${pct(r.hist_mean_rate)}</td></tr>`;
    });
    html += '</table></div>';
    const first = rs[0];
    if (first && first.m) {
      html += `<h4>首条迁徙率 / 损失率明细（${esc(first.name)} ${esc(first.year)}）</h4>
        <div class="drawer-kv"><div class="k">各档迁徙率 m</div><div class="v">${(first.m || []).map((x) => (x * 100).toFixed(2) + '%').join(' / ')}</div></div>
        <div class="drawer-kv"><div class="k">历史损失率 h</div><div class="v">${(first.h || []).map((x) => (x * 100).toFixed(2) + '%').join(' / ')}</div></div>
        <div class="drawer-kv"><div class="k">OLS 前瞻回归</div><div class="v">β = ${first.beta == null ? '—' : Number(first.beta).toFixed(4)} · t = ${first.t == null ? '—' : Number(first.t).toFixed(2)} · R² = ${first.r2 == null ? '—' : Number(first.r2).toFixed(3)} · 年度样本 ${first.n_years ?? '—'} 期 · ${forwardFallbackText(first)}</div></div>`;
    }
    html += `<h4>口径说明</h4><ul>
      <li>M0 = 账龄迁徙率法：用历史账龄滚迁中位数得到各档历史损失率 h，再按当期各档余额加权。</li>
      <li>M1 = M0 × OLS 前瞻因子；景气指数 Z = 挖掘机销量同比/100 + (PMI−50)/10。训练对与归一化基准均只使用评估年度之前的已实现数据；年度样本不足 3 个、缺少当期宏观数据，或斜率 |t| 未超过双侧 5% 临界值时，因子回退 1.0。</li>
      <li>本阶段不读取公司披露的坏账准备或计提率。</li></ul>`;
    return html;
  }

  function drawerC(ev) {
    const rs = ev.results || [];
    let html = `<h4>判卷对比</h4>`;
    if (!rs.length) return html + '<p>无有效盲算样本，暂无法判卷。</p>';
    html += `<div class="table-wrap"><table><tr><th>公司</th><th>年份</th><th>M0</th><th>M1</th><th>公司披露</th><th>M0−披露 pp</th><th>行业平均</th><th>当年实际核销</th></tr>`;
    rs.forEach((r) => {
      const d = r.diff_m0_vs_disclosed_pp;
      html += `<tr><td>${esc(r.name)}</td><td>${esc(r.year)}</td><td>${pct(r.m0_rate)}</td><td>${pct(r.m1_rate)}</td><td>${pct(r.disclosed_rate)}${r.disclosed_source === 'input' ? ' <span class="drawer-pill">输入提供</span>' : ''}</td><td>${d == null ? '—' : pp(d)}</td><td>${pct(r.industry_avg_rate)}</td><td>${r.actual_writeoff == null ? '—' : num(r.actual_writeoff, 2)}</td></tr>`;
    });
    html += '</table></div>';
    html += `<h4>口径说明</h4><ul>
      <li>盲算结果锁定后，C 阶段才读取判分参考数据中的公司自披露综合计提率与当年实际核销。</li>
      <li>「行业平均」= 同年判分参考库中除本公司外其余公司自披露综合计提率的均值（留一法，避免自身披露值进入基准）。</li>
      <li>综合计提率是存量、全周期口径；实际核销为该评估年度同年披露值，是单年流量口径，两者口径不同，不宜直接相减作为优劣判断。</li>
      <li>差异绝对值 &gt; 3 个百分点会进入复核工单。</li></ul>`;
    return html;
  }

  function drawerReports(ev) {
    const outs = (S.results && S.results.outputs) || ev.outputs || {};
    const keys = Object.keys(OUTPUT_META).filter((k) => outs[k]);
    let html = `<h4>已生成交付物</h4>`;
    if (!keys.length) html += '<p>本次没有生成文件。</p>';
    keys.forEach((k) => {
      html += `<div style="margin-bottom:10px"><a class="dl-btn" href="/api/download?name=${encodeURIComponent(outs[k])}"><span class="ext">${OUTPUT_META[k].ext}</span>${OUTPUT_META[k].label}</a><div style="font-size:11px;color:var(--dim);margin-top:4px">${esc(outs[k])}</div></div>`;
    });
    const dir = S.meta ? S.meta.work_dir : '';
    html += `<h4>输出位置</h4><p>所有文件保存在本机输出目录：<br><code style="color:var(--text)">${esc(dir)}/outputs</code></p>
      <button class="btn ghost small" onclick="fetch('/api/open-folder',{method:'POST'})">打开输出文件夹</button>`;
    return html;
  }

  // ---------- 设置 ----------
  async function openSettings() {
    try {
      const res = await api('/api/settings');
      if (res.ok) S.settings = res.settings;
    } catch (e) {}
    $('#setBaseUrl').value = S.settings.ai_base_url || '';
    $('#setApiKey').value = '';
    $('#setApiKey').placeholder = S.settings.ai_api_key_set ? '已保存（留空保持不变）' : 'sk-…（仅保存在本机，不会回显）';
    $('#chkClearKey').checked = false;
    $('#clearKeyRow').hidden = !S.settings.ai_api_key_set;
    $('#setModel').value = S.settings.ai_model || '';
    $('#testResult').textContent = '';
    $('#testResult').className = 'test-result';
    $('#settingsModal').hidden = false;
    loadLocalLlm();
  }

  function applyPreset(name) {
    if (name === 'deepseek') {
      $('#setBaseUrl').value = 'https://api.deepseek.com/v1';
      $('#setModel').value = 'deepseek-chat';
    } else if (name === 'openai') {
      $('#setBaseUrl').value = 'https://api.openai.com/v1';
      $('#setModel').value = 'gpt-4o-mini';
    } else if (name === 'ollama') {
      $('#setBaseUrl').value = 'http://127.0.0.1:11434/v1';
      $('#setModel').value = 'qwen2.5:7b';
      $('#setApiKey').value = $('#setApiKey').value || 'ollama';
    }
  }

  async function testAI() {
    const el = $('#testResult');
    const typedKey = $('#setApiKey').value.trim();
    if ($('#chkClearKey').checked && !typedKey) {
      el.className = 'test-result bad';
      el.textContent = '已勾选清除已保存的 API Key；请先取消勾选，或输入新 Key 后再测试。';
      return;
    }
    if (!$('#setBaseUrl').value.trim()) {
      el.className = 'test-result bad';
      el.textContent = '请先填写 Base URL。';
      return;
    }
    el.className = 'test-result pending';
    el.textContent = '正在测试连接…';
    try {
      const body = { ai_base_url: $('#setBaseUrl').value.trim(), ai_api_key: typedKey, ai_model: $('#setModel').value.trim() };
      const res = await api('/api/settings/test', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      el.className = 'test-result ' + (res.ok ? 'ok' : 'bad');
      el.textContent = (res.ok ? '✓ ' : '✗ ') + (res.message || (res.ok ? '连接成功' : '连接失败'));
    } catch (e) {
      el.className = 'test-result bad';
      el.textContent = '✗ ' + e.message;
    }
  }

  async function saveSettings() {
    try {
      const body = { ai_base_url: $('#setBaseUrl').value.trim(), ai_model: $('#setModel').value.trim() };
      const key = $('#setApiKey').value.trim();
      if (key) body.ai_api_key = key;
      else if ($('#chkClearKey').checked) body.clear_ai_api_key = true;
      const res = await api('/api/settings', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      if (!res.ok) throw new Error(res.error || '保存失败');
      S.settings = res.settings;
      updateAiPill();
      $('#setApiKey').value = '';
      $('#settingsModal').hidden = true;
      toast('设置已保存', 'ok');
    } catch (e) { toast(e.message, 'err'); }
  }

  function syncSettingsForm(settings) {
    if (!settings) return;
    S.settings = settings;
    $('#setBaseUrl').value = settings.ai_base_url || '';
    $('#setModel').value = settings.ai_model || '';
    $('#setApiKey').value = '';
    $('#setApiKey').placeholder = settings.ai_api_key_set ? '已保存（留空保持不变）' : 'sk-…（仅保存在本机，不会回显）';
    $('#clearKeyRow').hidden = !settings.ai_api_key_set;
    updateAiPill();
  }

  async function loadLocalLlm() {
    try {
      const st = await api('/api/local-llm');
      if (st.ok) { S.localLlm = st; renderLocalLlm(st); }
    } catch (e) {
      $('#llmAvailability').textContent = '读取本地模型状态失败：' + e.message;
    }
  }

  function renderLocalLlm(st) {
    const badge = $('#llmStatusBadge');
    badge.className = 'mode-badge ' + (st.running ? 'ai' : st.available ? 'rules' : 'manual');
    badge.textContent = st.running ? '运行中' : st.starting ? '启动中' : st.available ? '引擎就绪' : '无内置引擎';
    const ver = st.version || {};
    if (!st.available) {
      $('#llmAvailability').textContent = st.reason || '当前安装包未包含 llama.cpp 引擎；仍可导入 GGUF 文件备用，或配置外部 OpenAI 兼容接口。';
    } else {
      $('#llmAvailability').textContent = `内置 llama.cpp ${ver.build_tag || ''}${ver.stable_release ? '（稳定版 ' + ver.stable_release + '）' : ''}；支持 Windows x64 CPU 推理。导入 .gguf 后一键启动，停止时自动恢复原 AI 配置。`;
    }
    const sel = $('#llmModelSelect');
    const models = st.models || [];
    const prev = sel.value || S.localLlmSelected || '';
    sel.innerHTML = models.length
      ? models.map((m) => `<option value="${esc(m.name)}">${esc(m.name)}（${(m.size / 1024 / 1024).toFixed(1)} MB）</option>`).join('')
      : '<option value="">尚未导入 GGUF 模型</option>';
    if (models.some((m) => m.name === prev)) sel.value = prev;
    S.localLlmSelected = sel.value;
    $('#btnStartLocal').disabled = !st.available || !models.length || st.running || st.starting;
    $('#btnStopLocal').disabled = !(st.running || st.starting);
    $('#btnImportGguf').disabled = st.running || st.starting;
    let info = '';
    if (st.running || st.starting) {
      info = `模型：${st.model}\n地址：${st.base_url}${st.pid ? ' · PID ' + st.pid : ''}${st.error ? '\n错误：' + st.error : ''}`;
    } else if (st.error) {
      info = '错误：' + st.error;
    }
    if (st.error && st.log_tail) info += '\n日志：\n' + st.log_tail;
    $('#llmInfo').textContent = info;
    if (st.starting) {
      if (S.llmPoll) clearTimeout(S.llmPoll);
      S.llmPoll = setTimeout(async () => {
        if (!$('#settingsModal').hidden) {
          try {
            const ns = await api('/api/local-llm');
            if (ns.ok) { S.localLlm = ns; renderLocalLlm(ns); if (ns.running) { $('#llmMsg').className = 'test-result ok'; $('#llmMsg').textContent = '本地模型已就绪，AI 配置已切到本地服务。'; } }
          } catch (e) {}
        }
      }, 1500);
    }
  }

  async function importGguf(file) {
    const msg = $('#llmMsg');
    if (!/\.gguf$/i.test(file.name)) { msg.className = 'test-result bad'; msg.textContent = '只支持导入 .gguf 文件'; return; }
    msg.className = 'test-result pending';
    msg.textContent = `正在导入 ${file.name}（${(file.size / 1024 / 1024).toFixed(1)} MB），文件会保存到工作区 models/ 目录…`;
    $('#btnImportGguf').disabled = true;
    try {
      const res = await api('/api/models/import', {
        method: 'POST',
        headers: { 'Content-Type': 'application/octet-stream', 'X-Filename': encodeURIComponent(file.name) },
        body: file,
      });
      if (!res.ok) throw new Error(res.error || '导入失败');
      S.localLlm = res.status;
      S.localLlmSelected = res.model;
      renderLocalLlm(res.status);
      $('#llmModelSelect').value = res.model;
      msg.className = 'test-result ok';
      msg.textContent = `已导入 ${res.model}，可以点击「启动本地模型」。`;
    } catch (e) {
      msg.className = 'test-result bad';
      msg.textContent = e.message || '导入失败';
      $('#btnImportGguf').disabled = false;
    }
  }

  async function startLocalModel() {
    const model = $('#llmModelSelect').value;
    const msg = $('#llmMsg');
    if (!model) { msg.className = 'test-result bad'; msg.textContent = '请先导入并选择一个 .gguf 模型'; return; }
    msg.className = 'test-result pending';
    msg.textContent = '正在启动内置 llama-server 并加载模型…';
    try {
      const res = await api('/api/local-llm/start', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ model, ctx_size: 4096 }) });
      if (!res.ok) throw new Error(res.error || '启动失败');
      if (res.settings) syncSettingsForm(res.settings);
      S.localLlm = res.status;
      renderLocalLlm(res.status);
      msg.className = 'test-result pending';
      msg.textContent = 'llama-server 启动中；模型加载完成后状态会变为运行中。';
    } catch (e) {
      msg.className = 'test-result bad';
      msg.textContent = e.message || '启动失败';
      loadLocalLlm();
    }
  }

  async function stopLocalModel() {
    const msg = $('#llmMsg');
    msg.className = 'test-result pending';
    msg.textContent = '正在停止本地模型…';
    try {
      const res = await api('/api/local-llm/stop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      if (!res.ok) throw new Error(res.error || '停止失败');
      if (res.settings) syncSettingsForm(res.settings);
      S.localLlm = res.status;
      renderLocalLlm(res.status);
      msg.className = 'test-result ok';
      msg.textContent = '已停止本地模型，并恢复启动前的 AI 配置。';
    } catch (e) {
      msg.className = 'test-result bad';
      msg.textContent = e.message || '停止失败';
    }
  }

  async function runAdvice() {
    const btn = $('#btnRunAdvice');
    const status = $('#adviceStatus');
    const body = $('#adviceBody');
    btn.disabled = true;
    status.textContent = hasAI() ? `正在调用 ${S.settings.ai_model} 生成复核意见…` : '未配置 AI，将使用规则兜底生成复核意见…';
    body.innerHTML = '';
    try {
      const res = await api('/api/advice/run', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ job_id: S.ingest ? S.ingest.job_id : null }),
      });
      if (!res.ok) throw new Error(res.error || '生成失败');
      renderAdvice(res.advice || {}, res.file);
      status.textContent = '';
    } catch (e) {
      status.textContent = '';
      body.innerHTML = `<div class="warn-item">${esc(e.message || '生成复核意见失败')}</div>`;
    } finally { btn.disabled = false; }
  }

  function renderAdvice(ad, file) {
    const body = $('#adviceBody');
    const sevLabel = { high: '高', medium: '中', low: '低' };
    const list = (title, arr) => {
      if (!arr || !arr.length) return '';
      return `<h4 class="drawer-h">${esc(title)}</h4><ul>${arr.map((x) => `<li>${esc(x)}</li>`).join('')}</ul>`;
    };
    let html = '';
    if (file) html += `<div class="downloads" style="margin:0 0 8px"><a class="dl-btn" href="/api/download?name=${encodeURIComponent(file)}"><span class="ext">MD</span>下载复核意见 Markdown</a></div>`;
    const modeText = ad.mode === 'ai' ? `AI 生成（${ad.model || ''}）` : '规则兜底（未配置 AI 或 AI 调用失败）';
    html += `<div class="card-sub" style="margin-bottom:6px">生成时间：${esc(ad.generated_at || '')} · 方式：${esc(modeText)}</div>`;
    if (ad.ai_error) html += `<div class="warn-item" style="margin-bottom:8px">AI 调用提示：${esc(ad.ai_error)}</div>`;
    html += `<div class="advice-summary">${esc(ad.summary || '')}</div>`;
    (ad.findings || []).forEach((f) => {
      const refs = (f.evidence_refs || []).length ? `<div class="advice-refs">证据引用：${esc(f.evidence_refs.join('；'))}</div>` : '';
      html += `<div class="advice-finding">
        <div class="adv-head"><span class="advice-sev ${esc(f.severity || 'medium')}">${esc(sevLabel[f.severity] || f.severity || '中')}</span>
          <b>${esc(f.company || '')} ${esc(f.year || '')} · ${esc(f.title || '')}</b></div>
        <div>${esc(f.detail || '')}</div>${refs}</div>`;
    });
    html += list('需向复核人确认', ad.review_questions);
    html += list('建议动作', ad.suggested_actions);
    html += list('局限', ad.limitations);
    html += `<div class="advice-disclaimer">${esc(ad.disclaimer || '本意见仅作辅助复核参考，不改变任何计量数字。')}</div>`;
    body.innerHTML = html;
  }

  async function openHistory() {
    const modal = $('#historyModal');
    const body = $('#historyBody');
    modal.hidden = false;
    body.innerHTML = '<div class="empty-tip">加载中…</div>';
    try {
      const res = await api('/api/history');
      const hist = res.history || [];
      if (!hist.length) { body.innerHTML = '<div class="empty-tip">暂无运行记录。完成一次计量后将在此显示。</div>'; return; }
      body.innerHTML = hist.map((h) => {
        const links = Object.keys(OUTPUT_META).filter((k) => h.outputs && h.outputs[k]).map((k) =>
          `<a class="dl-btn" style="padding:5px 10px;font-size:11.5px" href="/api/download?name=${encodeURIComponent(h.outputs[k])}"><span class="ext">${OUTPUT_META[k].ext}</span>${OUTPUT_META[k].label}</a>`).join('');
        const ts = String(h.timestamp || '');
        const pretty = ts.length >= 15 ? `${ts.slice(0, 4)}-${ts.slice(4, 6)}-${ts.slice(6, 8)} ${ts.slice(9, 11)}:${ts.slice(11, 13)}:${ts.slice(13, 15)}` : ts;
        return `<div class="history-item">
          <div class="history-top"><span class="history-file">${esc(h.file_name)}</span><span class="history-time">${esc(pretty)}</span></div>
          <div class="history-meta"><span>有效样本 ${h.n_valid}/${h.n_input}</span><span>校验拦截 ${h.n_errors}</span><span>${h.mode === 'workspace' ? '证据工作区' : h.mode === 'ai' ? 'AI 识表' : h.mode === 'manual' ? '手动映射' : '规则识表'}</span></div>
          <div class="history-links">${links || '<span style="color:var(--dim);font-size:11.5px">无文件</span>'}</div>
        </div>`;
      }).join('');
    } catch (e) { body.innerHTML = `<div class="empty-tip">加载失败：${esc(e.message)}</div>`; }
  }

  async function openFolder() {
    try {
      const res = await api('/api/open-folder', { method: 'POST' });
      if (res.ok) toast('已打开输出文件夹'); else toast(res.error || '打开失败', 'err');
    } catch (e) { toast('打开失败：' + e.message, 'err'); }
  }

  // ---------- 证据工作区 / 回测实验室 ----------
  function fmtBytes(n) {
    if (n === null || n === undefined) return '';
    if (n < 1024) return n + ' B';
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
    return (n / 1024 / 1024).toFixed(2) + ' MB';
  }

  function bindWorkspaceEvents() {
    $$('.nav-tab').forEach((b) => b.addEventListener('click', () => {
      const v = b.dataset.view;
      if (v !== 'workbench') closeStream();
      showView(v);
      if (v === 'workspace') loadWorkspace().catch(() => {});
      if (v === 'backtest') loadBacktest().catch(() => {});
    }));
    $('#btnGoSingle').addEventListener('click', () => showView('upload'));
    $('#btnUploadBackWs').addEventListener('click', () => { showView('workspace'); loadWorkspace().catch(() => {}); });

    const drop = $('#wsDropzone'), input = $('#wsFileInput');
    $('#btnWsPick').addEventListener('click', (e) => { e.stopPropagation(); input.click(); });
    drop.addEventListener('click', (e) => { if (e.target.closest('button') || e.target.closest('input')) return; input.click(); });
    input.addEventListener('change', () => { if (input.files && input.files.length) { wsUploadFiles([...input.files]); input.value = ''; } });
    ['dragenter', 'dragover'].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add('hover'); }));
    ['dragleave', 'drop'].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove('hover'); }));
    drop.addEventListener('drop', (e) => { const fs = e.dataTransfer && e.dataTransfer.files; if (fs && fs.length) wsUploadFiles([...fs]); });
    $('#btnWsSample').addEventListener('click', loadSampleWorkspace);
    $('#btnWsExtract').addEventListener('click', extractWorkspace);
    $('#btnWsClear').addEventListener('click', clearWorkspace);
    $('#btnWsConfirmReady').addEventListener('click', () => wsConfirm({ all: true, confirmed: true }));
    $('#btnWsConfirmSelected').addEventListener('click', () => {
      const ids = $$('.ws-pick:checked').map((c) => c.dataset.id);
      if (!ids.length) { toast('请先勾选要确认的记录', 'err'); return; }
      wsConfirm({ ids, confirmed: true });
    });
    $('#btnWsUnconfirm').addEventListener('click', () => {
      const ids = $$('.ws-pick:checked').map((c) => c.dataset.id);
      if (!ids.length) { toast('请先勾选要取消确认的记录', 'err'); return; }
      wsConfirm({ ids, confirmed: false });
    });
    $('#btnWsRun').addEventListener('click', runWorkspace);

    $('#btnRunBacktest').addEventListener('click', runBacktest);
    $('#wsLedgerTable').addEventListener('click', (e) => {
      const btn = e.target.closest('button');
      if (!btn) return;
      if (btn.classList.contains('ws-edit')) openRecordModal(btn.dataset.id);
      else if (btn.classList.contains('ws-del')) deleteRecord(btn.dataset.id);
    });
    $('#btnSaveRecord').addEventListener('click', saveRecordEdit);
    $$('[data-close="recordModal"]').forEach((b) => b.addEventListener('click', () => { $('#recordModal').hidden = true; }));
    $('#recordModal').addEventListener('click', (e) => { if (e.target === $('#recordModal')) $('#recordModal').hidden = true; });
  }

  async function loadWorkspace() {
    const res = await api('/api/workspace');
    if (res.ok) { S.ws = res; renderWorkspace(); }
  }

  async function wsUploadFiles(files) {
    const loading = $('#wsUploading');
    loading.hidden = false;
    try {
      const fd = new FormData();
      files.forEach((f) => fd.append('file', f, f.name));
      const res = await api('/api/workspace/upload', { method: 'POST', body: fd });
      if (!res.ok) throw new Error(res.error || '上传失败');
      S.ws = res;
      renderWorkspace();
      if ((res.errors || []).length) toast('部分文件未接收：' + res.errors.join('；'), 'err');
      else toast(`已加入 ${files.length} 个文件`, 'ok');
    } catch (e) {
      toast(e.message || '上传失败', 'err');
    } finally { loading.hidden = true; }
  }

  async function loadSampleWorkspace() {
    try {
      busy(true, '正在载入示例工作区…');
      const res = await api('/api/workspace/sample', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      if (!res.ok) throw new Error(res.error || '载入失败');
      S.ws = res; renderWorkspace();
      toast('已载入示例工作区（表格片段 + 文字标注）', 'ok');
    } catch (e) { toast(e.message, 'err'); }
    finally { busy(false); }
  }

  function extractWorkspace() {
    if (!S.ws || !(S.ws.docs || []).length) { toast('请先上传或载入工作区文件', 'err'); return; }
    if (S.wsExtracting) return;
    S.wsExtracting = true;
    const prog = $('#wsProgress'), txt = $('#wsProgressText');
    prog.hidden = false;
    prog.querySelector('.spinner').style.display = '';
    txt.textContent = '正在连接抽取进度流…';
    $('#btnWsExtract').disabled = true;
    const finish = () => {
      S.wsExtracting = false;
      $('#btnWsExtract').disabled = !(S.ws && (S.ws.docs || []).length);
      if (S.wsEs) { try { S.wsEs.close(); } catch (e) {} S.wsEs = null; }
    };
    const es = new EventSource('/api/workspace/extract/stream?t=' + Date.now());
    S.wsEs = es;
    let gotDone = false;
    es.onmessage = (m) => {
      let ev;
      try { ev = JSON.parse(m.data); } catch (e) { return; }
      if (ev.stage === 'finished') {
        gotDone = true;
        finish();
        prog.querySelector('.spinner').style.display = 'none';
        txt.textContent = (ev.ok ? '抽取完成。' : '抽取失败。');
        if (ev.ok && ev.payload) {
          S.ws = ev.payload;
          renderWorkspace();
          prog.hidden = true;
          if (ev.payload.mode === 'rules' && ev.payload.ai_error) toast('AI 抽取失败，已回退规则抽取：' + ev.payload.ai_error, 'err');
          else if (ev.payload.mode === 'ai') toast('AI 抽取完成，请在底稿中核对并确认', 'ok');
          else toast('抽取完成，请在底稿中核对并确认', 'ok');
        } else {
          toast(ev.message || '抽取失败', 'err');
        }
        return;
      }
      if (ev.stage === 'error') {
        finish();
        prog.hidden = true;
        toast('抽取出错：' + (ev.message || '未知错误'), 'err');
        return;
      }
      if (ev.message) txt.textContent = ev.message;
    };
    es.onerror = () => {
      if (!gotDone) {
        finish();
        prog.hidden = true;
        toast('与本地抽取服务的连接中断，请重试', 'err');
        loadWorkspace().catch(() => {});
      }
    };
  }

  function openRecordModal(id) {
    const r = ((S.ws && S.ws.records) || []).find((x) => x.id === id);
    if (!r) { toast('记录不存在', 'err'); return; }
    S.editingRecordId = id;
    const setv = (sel, v) => { $(sel).value = (v === null || v === undefined) ? '' : v; };
    setv('#recCode', r.code); setv('#recName', r.name); setv('#recYear', r.year);
    setv('#recArTotal', r.ar_total); setv('#recAge1', r.age_1y); setv('#recAge12', r.age_1_2y);
    setv('#recAge23', r.age_2_3y); setv('#recAge34', r.age_3_4y); setv('#recAge45', r.age_4_5y);
    setv('#recAge5py', r.age_5py); setv('#recAge3py', r.age_3py_merged);
    setv('#recRate', r.disclosed_comp_rate); setv('#recWriteoff', r.actual_writeoff);
    $('#recEditMsg').textContent = '';
    $('#recEditMsg').className = 'test-result';
    $('#recordModal').hidden = false;
  }

  async function saveRecordEdit() {
    const id = S.editingRecordId;
    if (!id) return;
    const numval = (sel) => { const v = $(sel).value.trim(); return v === '' ? null : v; };
    const patch = {
      code: $('#recCode').value.trim(), name: $('#recName').value.trim(), year: $('#recYear').value.trim(),
      ar_total: numval('#recArTotal'), age_1y: numval('#recAge1'), age_1_2y: numval('#recAge12'),
      age_2_3y: numval('#recAge23'), age_3_4y: numval('#recAge34'), age_4_5y: numval('#recAge45'),
      age_5py: numval('#recAge5py'), age_3py_merged: numval('#recAge3py'),
      disclosed_comp_rate: numval('#recRate'), actual_writeoff: numval('#recWriteoff'),
    };
    try {
      const res = await api('/api/workspace/record/update', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id, patch }) });
      if (!res.ok) throw new Error(res.error || '保存失败');
      S.ws = res; renderWorkspace();
      $('#recordModal').hidden = true;
      const n = res.record || {};
      toast((n.status === 'ready' ? '已保存并重新校验通过，请重新确认' : '已保存，记录仍需复核'), n.status === 'ready' ? 'ok' : '');
    } catch (e) {
      $('#recEditMsg').textContent = e.message || '保存失败';
      $('#recEditMsg').className = 'test-result bad';
    }
  }

  async function deleteRecord(id) {
    if (!confirm('确认删除这条候选记录？此操作不会删除已上传的源文件。')) return;
    try {
      const res = await api('/api/workspace/record/delete', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id }) });
      if (!res.ok) throw new Error(res.error || '删除失败');
      S.ws = res; renderWorkspace();
      toast('记录已删除', 'ok');
    } catch (e) { toast(e.message || '删除失败', 'err'); }
  }

  async function clearWorkspace() {
    if (!confirm('确认清空当前工作区（文档与候选记录）？已上传的工作区文件副本也会被删除，历史交付物不会删除。')) return;
    try {
      const res = await api('/api/workspace/clear', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      if (res.ok) { S.ws = res; renderWorkspace(); toast('工作区已清空', 'ok'); }
    } catch (e) { toast(e.message, 'err'); }
  }

  async function wsConfirm(payload) {
    try {
      const res = await api('/api/workspace/confirm', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
      if (!res.ok) throw new Error(res.error || '操作失败');
      S.ws = res; renderWorkspace();
      toast(payload.confirmed === false ? '已取消确认' : '已确认选定记录', 'ok');
    } catch (e) { toast(e.message, 'err'); }
  }

  async function runWorkspace() {
    try {
      busy(true, '正在准备已确认底稿…');
      const res = await api('/api/workspace/run', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      if (!res.ok) throw new Error(res.error || '无法开始计量');
      busy(false);
      S.ingest = res;
      S.mapping = res.mapping || {};
      $('#btnBackPrepare').textContent = '← 返回工作区';
      startRun();
    } catch (e) { busy(false); toast(e.message, 'err'); }
  }

  function renderWorkspace() {
    const ws = S.ws || { docs: [], records: [], unresolved: [], summary_counts: {}, mode: null, ai_error: null, summary: '' };
    const docs = ws.docs || [], records = ws.records || [], counts = ws.summary_counts || {};
    $('#wsDocSummary').textContent = `${docs.length} 个文档`;
    $('#wsDocs').innerHTML = docs.map((d) => `
      <div class="ws-doc-row">
        <span class="ws-doc-kind">${esc((d.suffix || '').replace('.', '').toUpperCase() || d.kind)}</span>
        <span class="ws-doc-name" title="${esc(d.display_name)}">${esc(d.display_name)}</span>
        <span class="ws-doc-meta">${d.kind === 'pdf' ? (d.scanned ? '扫描PDF' : 'PDF') : d.kind === 'table' ? '表格' : d.kind === 'image' ? '图片' : '文本'} · ${fmtBytes(d.size)}</span>
      </div>`).join('');
    $('#btnWsExtract').disabled = !docs.length;
    $('#btnWsExtract').textContent = hasAI() ? 'AI 抽取候选底稿' : '抽取候选底稿（规则兜底）';
    const modeText = ws.mode === 'ai' ? 'AI 抽取' : ws.mode === 'rules' ? '规则兜底' : '未抽取';
    $('#wsModeBadge').textContent = modeText;
    let summaryHtml = '';
    if (!docs.length) summaryHtml = '工作区为空。请先放入表格片段、文字标注或年报 PDF 片段。';
    else if (!records.length) summaryHtml = `已放入 <b>${docs.length}</b> 个片段文件，尚未抽取。点击左侧「AI 抽取候选底稿」开始。`;
    else {
      summaryHtml = `共 <b>${counts.record_count || 0}</b> 条候选记录：通过校验 <b>${counts.ready_count || 0}</b> 条，需复核 <b>${counts.needs_review_count || 0}</b> 条，已确认 <b>${counts.confirmed_count || 0}</b> 条；未解决片段 <b>${counts.unresolved_count || 0}</b> 条。` +
        (ws.summary ? `<br><span style="color:var(--muted)">${esc(ws.summary)}</span>` : '');
      if (ws.ai_error) summaryHtml += `<br><span style="color:var(--text)">AI 抽取提示：${esc(ws.ai_error)}</span>`;
    }
    $('#wsSummary').innerHTML = summaryHtml;
    const unres = ws.unresolved || [];
    $('#wsUnresolved').hidden = !unres.length;
    $('#wsUnresolved').innerHTML = unres.length ? '<b>未解决片段：</b><br>' + unres.slice(0, 8).map((u) => `· ${esc(u.source_file || '')}：${esc(u.reason || '')}`).join('<br>') : '';
    $('#wsLedgerSub').textContent = `${records.length} 条记录，${counts.confirmed_count || 0} 条已确认`;
    const tbl = $('#wsLedgerTable');
    if (!records.length) {
      tbl.innerHTML = '<tr><td colspan="13" style="text-align:center;color:var(--dim)">暂无候选记录。上传片段后点击「AI 抽取候选底稿」；也可逐条编辑或删除候选记录。</td></tr>';
    } else {
      let html = '<tr><th>选</th><th>状态</th><th>公司</th><th>代码</th><th>年份</th><th>应收(千元)</th><th>计提率</th><th>核销</th><th>置信度</th><th>来源</th><th>证据摘录</th><th>校验问题</th><th>操作</th></tr>';
      records.forEach((r) => {
        const ready = r.status === 'ready';
        const src = (r.sources || []).map((x) => `${x.file || ''}${x.locator ? ' / ' + x.locator : ''}${x.missing ? '（来源缺失）' : ''}`).join('；');
        const st = r.confirmed ? '<span class="ws-pill ok">已确认</span>' : ready ? '<span class="ws-pill warn">候选通过</span>' : '<span class="ws-pill bad">需复核</span>';
        html += `<tr>
          <td class="nowrap"><input type="checkbox" class="ws-pick" data-id="${esc(r.id)}" ${r.confirmed ? 'checked' : ''} ${ready ? '' : 'disabled'}></td>
          <td class="nowrap">${st}</td>
          <td class="nowrap">${esc(r.name || '—')}</td>
          <td class="nowrap">${esc(r.code || '—')}</td>
          <td class="nowrap">${esc(r.year || '—')}</td>
          <td class="nowrap">${num(r.ar_total, 2)}</td>
          <td class="nowrap">${pct(r.disclosed_comp_rate)}</td>
          <td class="nowrap">${r.actual_writeoff == null ? '—' : num(r.actual_writeoff, 2)}</td>
          <td class="nowrap">${r.confidence == null ? '—' : Math.round(r.confidence * 100) + '%'}</td>
          <td class="ev-source">${esc(src || '—')}</td>
          <td class="ev-quote">${esc(r.evidence_quote || '—')}</td>
          <td class="ws-issue">${esc((r.issues || []).join('；') || '—')}</td>
          <td class="nowrap"><button class="link-btn ws-edit" data-id="${esc(r.id)}">编辑</button> · <button class="link-btn ws-del" data-id="${esc(r.id)}">删除</button></td>
        </tr>`;
      });
      tbl.innerHTML = html;
    }
    $('#btnWsRun').disabled = !(counts.confirmed_count > 0);
  }

  async function loadBacktest() {
    const res = await api('/api/backtest');
    if (res.ok && res.result) { S.backtest = res.result; renderBacktest(res.result); }
  }

  async function runBacktest() {
    try {
      const start = Number($('#btStart').value || 2022);
      const end = Number($('#btEnd').value || 2025);
      if (start > end) { toast('起始年不能大于结束年', 'err'); return; }
      busy(true, '正在运行滚动回测…', '使用当前实现口径（含前瞻因子显著性门槛）');
      const res = await api('/api/backtest/run', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ start_year: start, end_year: end }) });
      if (!res.ok) throw new Error(res.error || '回测失败');
      S.backtest = res.result;
      renderBacktest(res.result);
      toast('回测完成', 'ok');
    } catch (e) { toast(e.message || '回测失败', 'err'); }
    finally { busy(false); }
  }

  function renderBacktest(result) {
    if (!result) return;
    const s = result.summary || {};
    const fmtPp = (v) => v == null ? '—' : Number(v).toFixed(2) + ' pp';
    const fmtCorr = (v) => v == null ? '—' : Number(v).toFixed(3);
    $('#btStatus').textContent = `样本 ${s.matched || 0}/${s.n || 0} 条有披露值 · 生成时间 ${result.generated_at || ''}`;
    $('#btSummaryCards').innerHTML = `
      <div class="sum-tile"><b>${s.matched || 0}/${s.n || 0}</b><span>有效样本</span></div>
      <div class="sum-tile"><b>${fmtPp(s.mae_m0_pp)}</b><span>M0 平均绝对误差</span></div>
      <div class="sum-tile"><b>${fmtPp(s.mae_industry_pp)}</b><span>行业均值基准 MAE</span></div>
      <div class="sum-tile"><b>${fmtPp(s.mae_m0_shrunk_pp)}</b><span>公司迁徙率收缩 M0 MAE</span></div>
      <div class="sum-tile"><b>${fmtPp(s.mae_robust_m1_pp)}</b><span>稳健回归 M1 MAE（实验）</span></div>
      <div class="sum-tile"><b>${fmtCorr(s.corr_m0_disclosed)}</b><span>M0−披露相关系数</span></div>
      <div class="sum-tile"><b>${s.n_significant_years || 0} / ${s.n_fallback_years || 0}</b><span>前瞻显著 / 回退 样本行</span></div>`;
    const ex = result.exports || {};
    const dl = [];
    if (ex.xlsx) dl.push(`<a class="dl-btn" href="/api/download?name=${encodeURIComponent(ex.xlsx)}"><span class="ext">XLSX</span>导出回测 Excel</a>`);
    if (ex.markdown) dl.push(`<a class="dl-btn" href="/api/download?name=${encodeURIComponent(ex.markdown)}"><span class="ext">MD</span>导出回测 Markdown</a>`);
    $('#btDownloads').hidden = !dl.length;
    $('#btDownloads').innerHTML = dl.join('');
    $('#btNote').hidden = false;
    $('#btNote').textContent = `说明：本页结果由当前仓库 core/backtest.py 按所选年份区间实时计算（本次 ${s.matched || 0}/${s.n || 0} 条匹配；M0 MAE ${s.mae_m0_pp == null ? '—' : Number(s.mae_m0_pp).toFixed(2)}pp；行业均值基准 MAE ${s.mae_industry_pp == null ? '—' : Number(s.mae_industry_pp).toFixed(2)}pp；前瞻显著 ${s.n_significant_years || 0} 条、回退 ${s.n_fallback_years || 0} 条）。历史核销率（流量）与披露综合计提率（存量）口径不同，不比较 MAE；未随仓库附脚本的旧研究数字不引用。`;
    let yh = '<tr><th>年份</th><th>样本</th><th>匹配披露</th><th>M0 MAE(pp)</th><th>M1 MAE(pp)</th><th>历史流量差(不可比)</th><th>行业均值基准 MAE(pp)</th><th>收缩M0 MAE(pp)</th><th>稳健M1 MAE(pp)</th><th>M0−披露相关系数</th></tr>';
    (result.by_year || []).forEach((y) => {
      yh += `<tr><td>${esc(y.year)}</td><td>${y.n}</td><td>${y.matched}</td><td>${y.mae_m0 == null ? '—' : Number(y.mae_m0).toFixed(2)}</td><td>${y.mae_m1 == null ? '—' : Number(y.mae_m1).toFixed(2)}</td><td>${y.mae_hist == null ? '—' : Number(y.mae_hist).toFixed(2)}</td><td>${y.mae_industry == null ? '—' : Number(y.mae_industry).toFixed(2)}</td><td>${y.mae_m0_shrunk == null ? '—' : Number(y.mae_m0_shrunk).toFixed(2)}</td><td>${y.mae_robust_m1 == null ? '—' : Number(y.mae_robust_m1).toFixed(2)}</td><td>${y.corr_m0_disclosed == null ? '—' : Number(y.corr_m0_disclosed).toFixed(3)}</td></tr>`;
    });
    $('#btYearTable').innerHTML = yh;
    const cases = (result.cases || []).slice().sort((a, b) => Math.abs((b.diff_m0_vs_disclosed_pp || 0)) - Math.abs((a.diff_m0_vs_disclosed_pp || 0)));
    $('#btCaseSub').textContent = `共 ${cases.length} 条，按 |M0−披露| 从大到小排列`;
    let ch = '<tr><th>公司</th><th>年份</th><th>M0</th><th>M1</th><th>公司披露</th><th>M0−披露(pp)</th><th>历史均值</th><th>收缩M0</th><th>稳健M1(实验)</th><th>前瞻因子</th><th>因子状态</th></tr>';
    cases.forEach((c) => {
      const fb = c.forward_significant ? '显著' : ({ insufficient_years: '样本不足', missing_macro_current: '缺当期宏观', not_significant: '斜率不显著', invalid_fit: '回归无效' }[c.forward_fallback] || '回退');
      ch += `<tr><td>${esc(c.name)}</td><td>${esc(c.year)}</td><td>${pct(c.m0_rate)}</td><td>${pct(c.m1_rate)}</td><td>${pct(c.disclosed_rate)}</td><td>${c.diff_m0_vs_disclosed_pp == null ? '—' : pp(c.diff_m0_vs_disclosed_pp)}</td><td>${pct(c.hist_mean_rate)}</td><td>${pct(c.m0_shrunk_rate)}</td><td>${pct(c.robust_m1_rate)}</td><td>${c.forward_factor == null ? '—' : Number(c.forward_factor).toFixed(3)}</td><td>${fb}</td></tr>`;
    });
    $('#btCaseTable').innerHTML = ch;
    $('#btMethodology').innerHTML = '<b>口径与方法：</b><ul>' + (result.methodology || []).map((m) => `<li>${esc(m)}</li>`).join('') + '</ul>';
  }

  // 启动
  requestAnimationFrame(pulseLoop);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();

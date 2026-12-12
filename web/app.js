/* 口播工坊 · Koubo Studio — 前端（vanilla JS，无构建、无 CDN）
 *
 * 只依赖 CONTRACTS.md 里的接口：
 *   /api/health /api/styles /api/platforms /api/voices
 *   /api/projects [GET/POST] /api/projects/{pid} [GET/PATCH]
 *   /api/projects/{pid}/run /stop /events(SSE) /preview-voice
 *   /api/projects/{pid}/publish [GET] /publish/rebuild /publish/open
 *   /files/{pid}/...
 */
'use strict';

/* ── 常量与状态 ───────────────────────────────────────────── */

const FALLBACK_STAGES = ['script', 'tts', 'subs', 'visuals', 'audio', 'render', 'cover', 'publish'];
const STAGE_LABELS = {
  script: '文稿', tts: '配音', subs: '字幕', visuals: '画面',
  audio: '混音', render: '渲染', cover: '封面', publish: '发布',
};
const STATUS_TEXT = {
  created: '待出片', running: '渲染中', done: '已完成', failed: '失败', stopped: '已停止',
};
const STATUS_DOT = {
  created: '', running: 'is-running', done: 'is-done', failed: 'is-failed', stopped: 'is-stopped',
};
const RATE_OPTIONS = [
  ['-20%', '0.80× 慢'], ['-10%', '0.90× 稍慢'], ['+0%', '1.00× 标准'],
  ['+10%', '1.10× 稍快'], ['+20%', '1.20× 快'],
];
const SAMPLE_PREVIEW = '大家好，今天用一分钟，把这件事讲清楚。';
const CHARS_PER_SECOND = 4.6;

const state = {
  health: null,
  styles: [],
  platforms: [],
  voices: [],
  voiceGroups: [],
  defaultVoice: 'zh-CN-XiaoxiaoNeural',
  stages: FALLBACK_STAGES.slice(),
  stageLabels: { ...STAGE_LABELS },
  projects: [],
  pid: null,
  detail: null,
  publish: null,
  job: null,
  progress: { pct: 0, stage: null },
  logs: [],
  offsets: {},
  es: null,
  esPid: null,
  conn: 'idle',
  artSig: null,
  artTab: 'video',
  pubPlatform: null,
  external: null,          // {running, reason, pid, owner, updated_age, lock}
  externalTimer: null,
  externalNotified: null,
  dirty: false,
  saveTimer: null,
  previewTimer: null,
  running: false,
};

const el = {};

/* ── 小工具 ───────────────────────────────────────────────── */

const $id = (x) => document.getElementById(x);

function esc(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function clamp(n, a, b) { return Math.min(b, Math.max(a, n)); }

function pad2(n) { return String(n).padStart(2, '0'); }

function fmtClock(unix) {
  if (!unix) return '';
  const d = new Date(unix * 1000);
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

function fmtDate(unix) {
  if (!unix) return '';
  const d = new Date(unix * 1000);
  const now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  if (sameDay) return `今天 ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}

function fmtBytes(bytes) {
  if (!bytes && bytes !== 0) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function fmtDuration(seconds) {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s} 秒`;
  const m = Math.floor(s / 60);
  const rest = s % 60;
  return rest ? `${m} 分 ${rest} 秒` : `${m} 分`;
}

function stageLabel(stage) {
  if (!stage || stage === 'all') return '全部阶段';
  return state.stageLabels[stage] || stage;
}

function platformMeta(key) {
  return state.platforms.find((p) => p.key === key) || null;
}

function styleMeta(key) {
  return state.styles.find((s) => s.key === key) || null;
}

function voiceMeta(id) {
  return state.voices.find((v) => v.id === id) || null;
}

function hexToRgb(hex) {
  const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || '').trim());
  if (!m) return null;
  const v = parseInt(m[1], 16);
  return { r: (v >> 16) & 255, g: (v >> 8) & 255, b: v & 255 };
}

function luminance(rgb) {
  const f = (c) => {
    const x = c / 255;
    return x <= 0.04045 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4);
  };
  return 0.2126 * f(rgb.r) + 0.7152 * f(rgb.g) + 0.0722 * f(rgb.b);
}

/* ── HTTP ─────────────────────────────────────────────────── */

class ApiError extends Error {
  constructor(message, status, data) {
    super(message);
    this.status = status;
    this.data = data;
  }
}

async function api(path, options = {}) {
  const opts = { ...options };
  opts.headers = { 'Content-Type': 'application/json', ...(options.headers || {}) };
  const res = await fetch(path, opts);
  const text = await res.text();
  let data = null;
  if (text) {
    try { data = JSON.parse(text); } catch { data = { error: text }; }
  }
  if (!res.ok) {
    const detail = data && (data.error || data.detail);
    const msg = typeof detail === 'string' ? detail : `请求失败（HTTP ${res.status}）`;
    throw new ApiError(msg, res.status, data);
  }
  return data;
}

const enc = encodeURIComponent;

/* ── Toast ────────────────────────────────────────────────── */

function toast(message, kind = 'info') {
  const node = document.createElement('div');
  node.className = `toast is-${kind}`;
  node.textContent = message;
  el['toast-layer'].appendChild(node);
  setTimeout(() => {
    node.classList.add('is-leaving');
    setTimeout(() => node.remove(), 240);
  }, kind === 'error' ? 5200 : 3200);
}

/* ── 初始化 ───────────────────────────────────────────────── */

function cacheEls() {
  [
    'btn-new', 'btn-new-empty', 'project-list', 'project-count', 'health',
    'empty-editor', 'editor', 'inp-title', 'save-state', 'style-swatch',
    'sel-style', 'sel-platform', 'sel-voice', 'sel-rate', 'btn-preview',
    'preview-row', 'preview-audio', 'preview-name', 'btn-preview-close',
    'inp-script', 'stat-chars', 'stat-dur', 'stat-sentences',
    'panel-sub', 'conn-pill', 'panel-empty', 'run-card', 'status-dot', 'status-text',
    'status-job', 'sel-from', 'progress-fill', 'progress-pct', 'progress-stage',
    'stage-rail', 'btn-run', 'btn-stop', 'error-box', 'error-text',
    'notice-box', 'notice-text',
    'log-section', 'log-list', 'log-empty', 'log-count', 'btn-clear-log',
    'artifacts-section', 'artifacts-body', 'btn-refresh', 'toast-layer',
  ].forEach((id) => { el[id] = $id(id); });
}

function bindStatic() {
  el['btn-new'].addEventListener('click', createProject);
  el['btn-new-empty'].addEventListener('click', createProject);
  el['inp-title'].addEventListener('input', scheduleSave);
  el['inp-script'].addEventListener('input', () => {
    updateStats();
    scheduleSave();
  });
  el['sel-style'].addEventListener('change', () => {
    applyStyleAccent(el['sel-style'].value);
    scheduleSave();
  });
  el['sel-platform'].addEventListener('change', scheduleSave);
  el['sel-voice'].addEventListener('change', scheduleSave);
  el['sel-rate'].addEventListener('change', scheduleSave);
  el['btn-preview'].addEventListener('click', previewVoice);
  el['btn-preview-close'].addEventListener('click', () => {
    el['preview-row'].hidden = true;
    el['preview-audio'].pause();
  });
  el['btn-run'].addEventListener('click', runPipeline);
  el['btn-stop'].addEventListener('click', stopPipeline);
  el['btn-refresh'].addEventListener('click', () => refreshDetail({ force: true }));
  el['btn-clear-log'].addEventListener('click', clearLog);
  el['artifacts-body'].addEventListener('click', onArtifactClick);

  document.addEventListener('keydown', (event) => {
    if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') {
      event.preventDefault();
      runPipeline();
    }
  });
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') flushSave();
  });
}

async function boot() {
  cacheEls();
  bindStatic();
  const tab = new URLSearchParams(location.search).get('tab');
  if (['video', 'cover', 'publish'].includes(tab)) state.artTab = tab;
  initStageRail();
  initRateSelect();
  initFromSelect();
  await loadMeta();
  await refreshProjects();
  const wanted = new URLSearchParams(location.search).get('pid');
  const first = wanted && state.projects.some((p) => p.id === wanted)
    ? wanted
    : (state.projects[0] && state.projects[0].id);
  if (first) await selectProject(first);
  else showNoProject();
}

async function loadMeta() {
  try {
    const [health, styles, platforms, voices] = await Promise.all([
      api('/api/health'),
      api('/api/styles'),
      api('/api/platforms'),
      api('/api/voices'),
    ]);
    state.health = health;
    if (Array.isArray(health.stages) && health.stages.length === 8) {
      state.stages = health.stages;
    }
    if (health.stage_labels) state.stageLabels = { ...STAGE_LABELS, ...health.stage_labels };
    state.styles = styles.styles || [];
    state.platforms = platforms.platforms || [];
    state.voices = voices.voices || [];
    state.voiceGroups = voices.groups || [];
    state.defaultVoice = voices.default || state.defaultVoice;
    renderHealth();
    renderStyleSelect();
    renderPlatformSelect();
    renderVoiceSelect();
    if (voices.source === 'fallback') {
      toast('音色列表来自内置兜底（edge-tts 在线列表不可用）', 'warn');
    }
    initStageRail();
    initFromSelect();
  } catch (error) {
    el.health.innerHTML = '<span class="health-row"><span class="dot err"></span> 服务未连接</span>' +
      '<span class="health-row">刷新页面重试</span>';
    toast(`后端连接失败：${error.message}`, 'error');
  }
}

/* ── 左侧：项目列表 ───────────────────────────────────────── */

async function refreshProjects(options = {}) {
  try {
    const data = await api('/api/projects');
    state.projects = data.projects || [];
    renderProjects();
  } catch (error) {
    if (!options.silent) {
      el['project-list'].innerHTML = `<div class="rail-loading">读取失败：${esc(error.message)}</div>`;
    }
  }
}

function renderHealth() {
  const h = state.health || {};
  const row = (label, ok) =>
    `<span class="health-row"><span class="dot ${ok ? 'ok' : 'err'}"></span>${esc(label)}</span>`;
  el.health.innerHTML = [
    row(h.ffmpeg ? 'ffmpeg 就绪' : 'ffmpeg 缺失', !!h.ffmpeg),
    row(h.chrome ? 'Chrome 就绪' : 'Chrome 缺失', !!h.chrome),
    row(h.edge_tts ? `edge-tts 就绪 · Python ${h.python}` : 'edge-tts 缺失', !!h.edge_tts),
  ].join('');
}

function renderProjects() {
  const list = el['project-list'];
  el['project-count'].textContent = String(state.projects.length);
  if (!state.projects.length) {
    list.innerHTML = '<div class="rail-loading">还没有项目，点上面「新建口播」。</div>';
    return;
  }
  list.innerHTML = '';
  state.projects.forEach((meta) => {
    const status = meta.status || 'created';
    const platform = platformMeta(meta.platform);
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'project-item' + (meta.id === state.pid ? ' is-active' : '');
    button.dataset.pid = meta.id;
    button.setAttribute('role', 'option');
    button.setAttribute('aria-selected', meta.id === state.pid ? 'true' : 'false');
    button.innerHTML = `
      <span class="pi-title">${esc(meta.title || '未命名口播')}</span>
      <span class="pi-meta">
        <span class="pi-status"><i class="pi-dot ${status === 'running' ? 'running' : status}"></i>${esc(STATUS_TEXT[status] || status)}</span>
        <span class="pi-sep">/</span>
        <span class="pi-platform">${esc(platform ? platform.name : (meta.platform || '抖音'))}</span>
        <span class="pi-sep">/</span>
        <span>${esc(fmtDate(meta.created))}</span>
      </span>`;
    button.addEventListener('click', () => selectProject(meta.id));
    list.appendChild(button);
  });
}

/* ── 中间：编辑器 ─────────────────────────────────────────── */

function renderStyleSelect() {
  const sel = el['sel-style'];
  sel.innerHTML = state.styles.map((s) =>
    `<option value="${esc(s.key)}">${esc(s.name)}</option>`).join('');
}

function renderPlatformSelect() {
  const sel = el['sel-platform'];
  sel.innerHTML = state.platforms.map((p) => {
    const hint = p.aspect_hint ? ` · ${p.aspect_hint}` : '';
    return `<option value="${esc(p.key)}">${esc(p.name + hint)}</option>`;
  }).join('');
}

function renderVoiceSelect() {
  const sel = el['sel-voice'];
  const byId = new Map(state.voices.map((v) => [v.id, v]));
  sel.innerHTML = '';
  const grouped = new Set();
  const addGroup = (label, ids) => {
    const usable = ids.filter((id) => byId.has(id) && !grouped.has(id));
    if (!usable.length) return;
    const group = document.createElement('optgroup');
    group.label = label;
    usable.forEach((id) => {
      grouped.add(id);
      const v = byId.get(id);
      const option = document.createElement('option');
      option.value = v.id;
      option.textContent = `${v.name} · ${v.style || '通用'}`;
      option.title = [
        v.id,
        v.recommended ? '推荐' : '',
        v.note || '',
      ].filter(Boolean).join(' · ');
      group.appendChild(option);
    });
    sel.appendChild(group);
  };
  (state.voiceGroups || []).forEach((g) => addGroup(g.label, g.voices || []));
  const leftovers = state.voices.filter((v) => !grouped.has(v.id)).map((v) => v.id);
  addGroup('其他音色', leftovers);
  if (!state.voices.length) {
    const option = document.createElement('option');
    option.value = state.defaultVoice;
    option.textContent = '默认音色';
    sel.appendChild(option);
  }
}

function initRateSelect() {
  const sel = el['sel-rate'];
  sel.innerHTML = RATE_OPTIONS.map(([value, label]) =>
    `<option value="${esc(value)}">${esc(label)}</option>`).join('');
}

function initStageRail() {
  if (!el['stage-rail']) return;
  el['stage-rail'].innerHTML = state.stages.map((stage) =>
    `<span class="stage-chip" data-stage="${esc(stage)}">${esc(state.stageLabels[stage] || stage)}</span>`
  ).join('');
}

function initFromSelect() {
  if (!el['sel-from']) return;
  const current = el['sel-from'].value || 'all';
  el['sel-from'].innerHTML = '<option value="all">全部阶段</option>' +
    state.stages.map((stage) =>
      `<option value="${esc(stage)}">从「${esc(state.stageLabels[stage] || stage)}」起</option>`).join('');
  el['sel-from'].value = [...state.stages].includes(current) || current === 'all' ? current : 'all';
}

function setSelectValue(select, value, fallback) {
  const target = value || fallback;
  if (target == null) return;
  if (![...select.options].some((o) => o.value === target)) {
    const option = document.createElement('option');
    option.value = target;
    option.textContent = target;
    select.appendChild(option);
  }
  select.value = target;
}

function applyStyleAccent(key) {
  const style = styleMeta(key) || state.styles[0];
  if (!style) return;
  let accent = style.accent || '#64D2FF';
  let rgb = hexToRgb(accent) || hexToRgb('#64D2FF');
  if (luminance(rgb) < 0.24) {           // 深色主色在暗色工作台上不可读，退回工作台蓝
    accent = '#64D2FF';
    rgb = hexToRgb(accent);
  }
  const ink = luminance(rgb) > 0.42 ? '#04131a' : '#ffffff';
  const root = document.documentElement.style;
  root.setProperty('--accent', accent);
  root.setProperty('--accent-ink', ink);
  root.setProperty('--accent-soft', `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0.10)`);
  root.setProperty('--accent-line', `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0.40)`);
  el['style-swatch'].style.background =
    `linear-gradient(135deg, ${esc(style.bg_from || '#0B1120')}, ${esc(style.bg_to || '#243B6B')})`;
}

function mountEditor(detail) {
  const meta = detail.meta || {};
  el['empty-editor'].hidden = true;
  el['editor'].hidden = false;
  el['inp-title'].value = meta.title || '';
  el['inp-script'].value = detail.script || '';
  if (el['inp-rec']) el['inp-rec'].value = (meta.options && meta.options.recorded_audio) || '';
  if (el['inp-rec']) el['inp-rec'].addEventListener('change', () => { state.dirty = true; scheduleSave(); });
  setSelectValue(el['sel-style'], meta.style, state.styles[0] && state.styles[0].key);
  setSelectValue(el['sel-platform'], meta.platform, state.platforms[0] && state.platforms[0].key);
  setSelectValue(el['sel-voice'], meta.voice, state.defaultVoice);
  setSelectValue(el['sel-rate'], meta.rate, '+0%');
  applyStyleAccent(meta.style);
  updateStats();
  setSaveState('saved', '');
}

function updateStats() {
  const text = el['inp-script'].value || '';
  const compact = text.replace(/\s+/g, '');
  const sentences = compact.split(/[。！？!?；;…]+/).filter((s) => s.trim().length > 0).length;
  el['stat-chars'].textContent = String(compact.length);
  el['stat-dur'].textContent = fmtDuration(compact.length / CHARS_PER_SECOND);
  el['stat-sentences'].textContent = `${sentences} 句`;
}

function setSaveState(kind, text) {
  const node = el['save-state'];
  node.classList.remove('is-saving', 'is-saved', 'is-error');
  if (kind === 'saving') {
    node.classList.add('is-saving');
    node.textContent = '保存中…';
  } else if (kind === 'error') {
    node.classList.add('is-error');
    node.textContent = '保存失败';
  } else {
    node.classList.add('is-saved');
    node.textContent = text || '已保存';
  }
}

function scheduleSave() {
  if (!state.pid) return;
  state.dirty = true;
  setSaveState('saving');
  clearTimeout(state.saveTimer);
  state.saveTimer = setTimeout(saveNow, 550);
}

function currentForm() {
  const rec = (el['inp-rec'] && el['inp-rec'].value || '').trim();
  return {
    title: el['inp-title'].value,
    script: el['inp-script'].value,
    voice: el['sel-voice'].value,
    style: el['sel-style'].value,
    platform: el['sel-platform'].value,
    rate: el['sel-rate'].value,
    options: rec ? { recorded_audio: rec } : {},
  };
}

async function saveNow() {
  if (!state.pid || !state.dirty) return;
  const pid = state.pid;
  const form = currentForm();
  state.dirty = false;
  try {
    const res = await api(`/api/projects/${enc(pid)}`, {
      method: 'PATCH',
      body: JSON.stringify(form),
    });
    if (state.pid !== pid) return;
    if (state.detail) state.detail.meta = { ...state.detail.meta, ...(res.meta || {}) };
    setSaveState('saved', `已保存 ${fmtClock(Date.now() / 1000)}`);
    const project = state.projects.find((p) => p.id === pid);
    if (project) project.title = form.title;
    renderProjects();
    updatePanelSub();
  } catch (error) {
    state.dirty = true;
    setSaveState('error');
    toast(`保存失败：${error.message}`, 'error');
  }
}

async function flushSave() {
  clearTimeout(state.saveTimer);
  if (state.dirty) await saveNow();
}

/* ── 选项目 ───────────────────────────────────────────────── */

async function selectProject(pid) {
  if (!pid) return showNoProject();
  if (pid === state.pid) return;
  await flushSave();
  closeSSE();
  closePreview();
  state.pid = pid;
  state.detail = null;
  state.publish = null;
  state.job = null;
  state.external = null;
  state.externalNotified = null;
  clearTimeout(state.externalTimer);
  state.externalTimer = null;
  state.progress = { pct: 0, stage: null };
  state.logs = [];
  state.artSig = null;
  state.lastError = '';
  state.offsets[pid] = 0;
  history.replaceState(null, '', `?pid=${enc(pid)}`);
  renderProjects();
  showPanelLoading();
  try {
    const [detail, publish] = await Promise.all([
      api(`/api/projects/${enc(pid)}`),
      api(`/api/projects/${enc(pid)}/publish`).catch(() => null),
    ]);
    if (state.pid !== pid) return;
    state.detail = detail;
    state.publish = publish;
    state.job = detail.job || null;
    state.external = detail.external || null;
    state.progress = {
      pct: Number(detail.meta && detail.meta.pct) || 0,
      stage: (detail.meta && detail.meta.stage) || null,
    };
    mountEditor(detail);
    hidePanelEmpty();
    updatePanelSub();
    renderRunCard();
    renderArtifacts(true);
    connectSSE(pid);
  } catch (error) {
    if (state.pid !== pid) return;
    toast(`读取项目失败：${error.message}`, 'error');
    showPanelEmpty('项目读取失败，刷新重试。');
  }
}

async function refreshDetail(options = {}) {
  const pid = state.pid;
  if (!pid) return;
  try {
    const [detail, publish] = await Promise.all([
      api(`/api/projects/${enc(pid)}`),
      api(`/api/projects/${enc(pid)}/publish`).catch(() => null),
    ]);
    if (state.pid !== pid) return;
    state.detail = detail;
    state.publish = publish;
    state.job = detail.job || state.job;
    state.external = detail.external || null;
    if (!options.keepProgress) {
      state.progress.pct = Number(detail.meta && detail.meta.pct) || 0;
      state.progress.stage = (detail.meta && detail.meta.stage) || state.progress.stage;
    }
    renderRunCard();
    renderArtifacts(!!options.force);
    updatePanelSub();
    refreshProjects({ silent: true });
  } catch (error) {
    if (!options.quiet) toast(`刷新失败：${error.message}`, 'error');
  }
}

function showNoProject() {
  state.pid = null;
  state.external = null;
  clearTimeout(state.externalTimer);
  state.externalTimer = null;
  closeSSE();
  el['editor'].hidden = true;
  el['empty-editor'].hidden = false;
  el['panel-sub'].textContent = '未选择项目';
  setConn('idle');
  showPanelEmpty('还没有选中项目。左侧新建一条口播，出片进度、日志和产物会出现在这里。');
  renderProjects();
}

function setPanelVisibility(visible) {
  [el['run-card'], el['log-section'], el['artifacts-section']]
    .forEach((node) => { if (node) node.hidden = !visible; });
  el['panel-empty'].hidden = visible;
  if (visible) {
    const mark = el['panel-empty'].querySelector('.empty-mark');
    if (mark) mark.classList.remove('is-loading');
  }
}

function showPanelEmpty(message) {
  setPanelVisibility(false);
  const p = el['panel-empty'].querySelector('p');
  if (p) p.innerHTML = message.replace(/\n/g, '<br>');
}

function hidePanelEmpty() {
  setPanelVisibility(true);
}

function showPanelLoading() {
  showPanelEmpty('读取项目…');
  const mark = el['panel-empty'].querySelector('.empty-mark');
  if (mark) mark.classList.add('is-loading');
}

function updatePanelSub() {
  const meta = state.detail && state.detail.meta;
  if (!meta) { el['panel-sub'].textContent = '未选择项目'; return; }
  const platform = platformMeta(meta.platform);
  const voice = voiceMeta(meta.voice);
  const parts = [meta.title || '未命名口播'];
  if (platform) parts.push(platform.name);
  if (voice) parts.push(voice.name);
  el['panel-sub'].textContent = parts.join(' · ');
}

/* ── 试听 ─────────────────────────────────────────────────── */

async function previewVoice() {
  if (!state.pid) return;
  await flushSave();
  const text = (el['inp-script'].value || '').trim().slice(0, 60) || SAMPLE_PREVIEW;
  const voice = el['sel-voice'].value;
  const button = el['btn-preview'];
  button.disabled = true;
  button.classList.add('is-loading');
  try {
    const res = await api(`/api/projects/${enc(state.pid)}/preview-voice`, {
      method: 'POST',
      body: JSON.stringify({ text, voice, rate: el['sel-rate'].value }),
    });
    el['preview-row'].hidden = false;
    el['preview-audio'].src = res.url;
    const v = voiceMeta(res.voice) || voiceMeta(voice);
    el['preview-name'].textContent =
      `${v ? v.name : res.voice} · ${fmtBytes(res.bytes)} · ${res.text}`;
    el['preview-audio'].play().catch(() => {});
    toast('试听已生成', 'success');
  } catch (error) {
    toast(`试听失败：${error.message}`, 'error');
  } finally {
    button.disabled = false;
    button.classList.remove('is-loading');
  }
}

function closePreview() {
  clearTimeout(state.previewTimer);
  if (!el['preview-audio']) return;
  el['preview-audio'].pause();
  el['preview-audio'].removeAttribute('src');
  el['preview-row'].hidden = true;
}

/* ── 出片 / 停止 ──────────────────────────────────────────── */

function isLocalRunning() {
  return !!(state.job && state.job.status === 'running');
}

function isExternalRunning() {
  return !!(state.external && state.external.running);
}

function isRunning() {
  return isLocalRunning() || isExternalRunning();
}

async function runPipeline() {
  if (!state.pid) return;
  if (isExternalRunning()) {
    toast('该项目正在被另一个入口渲染，等它结束再出片', 'warn');
    return;
  }
  if (isRunning()) return;
  await flushSave();
  const from = el['sel-from'].value || 'all';
  el['btn-run'].disabled = true;
  el['btn-run'].textContent = '启动中…';
  try {
    const res = await api(`/api/projects/${enc(state.pid)}/run`, {
      method: 'POST',
      body: JSON.stringify({ from }),
    });
    state.job = res.job || null;
    if (state.detail) {
      state.detail.meta = { ...state.detail.meta, status: 'running', error: null };
    }
    state.progress = { pct: 0, stage: from === 'all' ? state.stages[0] : from };
    toast(`开始渲染（${stageLabel(from)}）`, 'info');
    renderRunCard();
    refreshProjects({ silent: true });
  } catch (error) {
    toast(`启动失败：${error.message}`, 'error');
    renderRunCard();
  }
}

async function stopPipeline() {
  if (!state.pid) return;
  if (isExternalRunning()) {
    toast('任务由另一个入口运行，请在对应窗口停止', 'warn');
    return;
  }
  el['btn-stop'].disabled = true;
  try {
    const res = await api(`/api/projects/${enc(state.pid)}/stop`, { method: 'POST' });
    if (res.ok) toast('已发送停止请求，等待当前阶段结束', 'warn');
    else toast(res.error || '当前没有可停止的任务', 'warn');
    if (res.job) state.job = res.job;
    renderRunCard();
  } catch (error) {
    toast(`停止失败：${error.message}`, 'error');
  } finally {
    el['btn-stop'].disabled = false;
  }
}

/* ── SSE ──────────────────────────────────────────────────── */

function setConn(kind) {
  state.conn = kind;
  const pill = el['conn-pill'];
  pill.classList.remove('pill-live', 'pill-reconnect', 'pill-idle');
  const map = {
    live: ['pill-live', '实时'],
    reconnect: ['pill-reconnect', '重连中'],
    connecting: ['pill-reconnect', '连接中'],
    idle: ['pill-idle', '未连接'],
  };
  const [cls, text] = map[kind] || map.idle;
  pill.classList.add(cls);
  pill.textContent = text;
}

function closeSSE() {
  if (state.es) {
    try { state.es.close(); } catch { /* noop */ }
  }
  state.es = null;
  state.esPid = null;
  setConn('idle');
}

function connectSSE(pid) {
  closeSSE();
  const offset = state.offsets[pid] || 0;
  const source = new EventSource(
    `/api/projects/${enc(pid)}/events?offset=${encodeURIComponent(offset)}`);
  state.es = source;
  state.esPid = pid;
  setConn('connecting');

  source.onopen = () => {
    if (state.esPid === pid) setConn('live');
  };
  source.onerror = () => {
    if (state.esPid !== pid) return;
    setConn(source.readyState === EventSource.CLOSED ? 'idle' : 'reconnect');
  };
  source.onmessage = (event) => {
    if (state.esPid !== pid) return;
    if (event.lastEventId) {
      const parsed = Number(event.lastEventId);
      if (Number.isFinite(parsed)) state.offsets[pid] = parsed;
    }
    let data = null;
    try { data = JSON.parse(event.data); } catch { return; }
    handleEvent(pid, data);
  };
  source.addEventListener('hello', (event) => {
    if (state.esPid !== pid) return;
    setConn('live');
    let hello = null;
    try { hello = JSON.parse(event.data); } catch { return; }
    if (state.detail && hello && hello.status && state.detail.meta.status !== hello.status) {
      state.detail.meta.status = hello.status;
      state.detail.meta.stage = hello.stage;
      state.detail.meta.pct = hello.pct;
      state.detail.meta.error = hello.error;
      state.progress.pct = Number(hello.pct) || 0;
      state.progress.stage = hello.stage || null;
      renderRunCard();
    }
    // 重连后补一次详情：可能期间出现了外部任务锁（CLI）或任务已经结束
    refreshDetail({ quiet: true, keepProgress: true });
  });
  source.addEventListener('state', (event) => {
    if (state.esPid !== pid) return;
    let payload = null;
    try { payload = JSON.parse(event.data); } catch { return; }
    handleState(pid, payload);
  });
}

function handleEvent(pid, ev) {
  if (!ev || typeof ev !== 'object') return;
  state.logs.push(ev);
  if (state.logs.length > 600) state.logs.shift();
  const pct = Number(ev.pct);
  if (Number.isFinite(pct)) state.progress.pct = clamp(pct, 0, 100);
  if (ev.stage) state.progress.stage = ev.stage;
  if (ev.level === 'error') state.lastError = ev.msg || '';
  appendLogRow(ev);
  renderRunCard();
}

function handleState(pid, payload) {
  if (!payload) return;
  if (state.detail) {
    state.detail.meta = {
      ...state.detail.meta,
      status: payload.status || state.detail.meta.status,
      stage: payload.stage || state.detail.meta.stage,
      pct: payload.pct != null ? payload.pct : state.detail.meta.pct,
      error: payload.error || null,
    };
  }
  if (payload.job !== undefined) state.job = payload.job;
  if (payload.pct != null) state.progress.pct = Number(payload.pct) || 0;
  if (payload.stage) state.progress.stage = payload.stage;
  renderRunCard();
  refreshProjects({ silent: true });
  if (payload.status) {
    // running 也要刷新：可能不是本进程起的任务（CLI），需要拿到 .lock / external
    refreshDetail({
      force: payload.status !== 'running',
      keepProgress: payload.status === 'running',
      quiet: true,
    });
  }
}

/* ── 进度与状态渲染 ───────────────────────────────────────── */

function renderRunCard() {
  const meta = (state.detail && state.detail.meta) || {};
  const status = meta.status || 'created';
  const localRunning = isLocalRunning();
  const external = state.external || null;
  const externalRunning = !!(external && external.running) && !localRunning;
  const running = localRunning || externalRunning;
  state.running = running;

  let statusText = STATUS_TEXT[status] || STATUS_TEXT.created;
  if (externalRunning) statusText = '其他入口渲染中';
  else if (status === 'running' && !localRunning) statusText = '状态待确认';
  el['status-text'].textContent = statusText;

  let dotClass = STATUS_DOT[status] || '';
  if (externalRunning) dotClass = 'is-external';
  else if (status === 'running' && !localRunning) dotClass = '';
  el['status-dot'].className = `status-dot ${dotClass}`.trim();

  if (externalRunning) {
    const who = external.pid ? `PID ${external.pid}` : '另一个入口';
    el['status-job'].textContent = external.owner ? `${who} · ${external.owner}` : who;
  } else if (state.job) {
    const bits = [`自「${stageLabel(state.job.from_stage)}」`];
    if (state.job.stop_requested) bits.push('停止中');
    el['status-job'].textContent = bits.join(' · ');
  } else {
    el['status-job'].textContent = '';
  }

  const metaPct = Number(meta.pct);
  const eventPct = Number(state.progress.pct) || 0;
  let pct = 0;
  if (localRunning) {
    pct = eventPct;
  } else if (externalRunning) {
    pct = Number.isFinite(metaPct) ? metaPct : eventPct;
  } else {
    pct = Math.max(Number.isFinite(metaPct) ? metaPct : 0, eventPct);
  }
  pct = clamp(pct, 0, 100);
  el['progress-fill'].style.width = `${pct}%`;
  el['progress-pct'].textContent = `${Math.round(pct)}%`;
  el['progress-stage'].textContent = state.progress.stage
    ? stageLabel(state.progress.stage)
    : (status === 'done' ? '全部完成' : '—');
  const progress = el['progress-fill'].closest('.progress');
  if (progress) progress.setAttribute('aria-valuenow', String(Math.round(pct)));

  renderStageChips(status, state.progress.stage || meta.stage);

  el['btn-run'].disabled = !state.pid || running;
  let runText;
  if (externalRunning) runText = '其他入口渲染中';
  else if (localRunning) runText = state.job && state.job.stop_requested ? '停止中…' : '渲染中…';
  else runText = status === 'done' ? '重新出片' : '一键出片';
  el['btn-run'].textContent = runText;
  el['btn-run'].title = externalRunning
    ? '该项目正在被另一个入口（命令行/其他窗口）渲染，等它结束再出片'
    : '';
  el['btn-stop'].hidden = !localRunning;
  el['btn-stop'].disabled = !!(state.job && state.job.stop_requested);
  el['btn-stop'].textContent = state.job && state.job.stop_requested ? '停止中…' : '停止';
  el['sel-from'].disabled = running;

  renderExternalNotice(externalRunning, localRunning);

  const error = meta.error;
  const showError = !!(error && (status === 'failed' || status === 'stopped'));
  el['error-box'].hidden = !showError;
  if (showError) {
    el['error-box'].querySelector('.error-title').textContent =
      status === 'stopped' ? '已停止' : '渲染失败';
    el['error-text'].textContent = error;
  }

  syncExternalPoll();
}

function renderExternalNotice(externalRunning, localRunning) {
  const box = el['notice-box'];
  if (!box) return;
  const show = externalRunning && !localRunning;
  box.hidden = !show;
  if (!show) return;
  const external = state.external || {};
  let text;
  if (external.reason === 'lock') {
    const parts = [];
    if (external.pid) parts.push(`PID ${external.pid}`);
    if (external.owner) parts.push(external.owner);
    text = `该项目正在被命令行进程渲染${parts.length ? `（${parts.join(' · ')}）` : ''}。` +
      '这里只读展示进度，等它结束会自动恢复出片按钮。';
  } else if (external.reason === 'lock-unknown') {
    text = '检测到任务锁，但锁文件里没有可识别的进程号；为避免冲突，暂时禁用出片。';
  } else {
    const age = Math.max(0, Math.round(Number(external.updated_age) || 0));
    text = `该项目 ${age} 秒前还有进度更新，可能在另一个入口渲染；` +
      '为避免两个入口打架，暂时禁用出片。';
  }
  el['notice-text'].textContent = text;
  if (state.externalNotified !== state.pid) {
    state.externalNotified = state.pid;
    toast('该项目正在被另一个入口渲染，出片已禁用', 'warn');
  }
}

function syncExternalPoll() {
  clearTimeout(state.externalTimer);
  state.externalTimer = null;
  if (!state.pid || !isExternalRunning()) return;
  state.externalTimer = setTimeout(() => {
    state.externalTimer = null;
    if (!state.pid) return;
    refreshDetail({ quiet: true, keepProgress: false });
  }, 5000);
}

function renderStageChips(status, stage) {
  const chips = el['stage-rail'].querySelectorAll('.stage-chip');
  if (!chips.length) return;
  const activeIndex = stage ? state.stages.indexOf(stage) : -1;
  const allDone = status === 'done';
  const failed = status === 'failed';
  chips.forEach((chip, index) => {
    chip.classList.remove('is-active', 'is-done', 'is-error');
    if (allDone) { chip.classList.add('is-done'); return; }
    if (index < activeIndex) chip.classList.add('is-done');
    else if (index === activeIndex) {
      chip.classList.add(failed ? 'is-error' : (status === 'running' ? 'is-active' : 'is-active'));
    }
  });
}

/* ── 日志 ─────────────────────────────────────────────────── */

function logRow(ev) {
  const row = document.createElement('li');
  const level = ev.level === 'warn' || ev.level === 'error' ? ev.level : 'info';
  row.className = `log-row level-${level}`;
  const time = document.createElement('span');
  time.className = 'log-time';
  time.textContent = fmtClock(ev.at || Date.now() / 1000);
  const stage = document.createElement('span');
  stage.className = 'log-stage';
  stage.textContent = ev.stage || '—';
  const msg = document.createElement('span');
  msg.className = 'log-msg';
  msg.textContent = ev.msg || '';
  const pct = document.createElement('span');
  pct.className = 'log-pct';
  pct.textContent = Number.isFinite(Number(ev.pct)) ? `${Math.round(Number(ev.pct))}%` : '';
  row.append(time, stage, msg, pct);
  return row;
}

function appendLogRow(ev) {
  const list = el['log-list'];
  const nearBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 48;
  el['log-empty'].hidden = true;
  list.appendChild(logRow(ev));
  while (list.children.length > 400) list.removeChild(list.firstElementChild);
  el['log-count'].textContent = String(state.logs.length);
  if (nearBottom) list.scrollTop = list.scrollHeight;
}

function clearLog() {
  state.logs = [];
  el['log-list'].innerHTML = '';
  el['log-count'].textContent = '0';
  el['log-empty'].hidden = false;
}

/* ── 产物 ─────────────────────────────────────────────────── */

function renderArtifacts(force = false) {
  const body = el['artifacts-body'];
  const detail = state.detail;
  if (!detail) {
    body.innerHTML = '<div class="loading-line"><span class="spinner"></span> 读取产物…</div>';
    return;
  }
  const artifacts = detail.artifacts || { videos: [], covers: [], audios: [], publish: null };
  const publish = state.publish || artifacts.publish || null;
  const videos = artifacts.videos || [];
  const covers = artifacts.covers || [];
  const hasPublish = !!(publish && publish.exists);
  const data = hasPublish ? normalizePublishData(publish) : {};
  const keys = Object.keys(data);
  const sig = JSON.stringify({
    v: videos.map((v) => v.url),
    c: covers.map((c) => c.url),
    p: [hasPublish, (publish && publish.files || []).map((f) => f.name), keys],
    s: detail.meta && detail.meta.status,
  });
  if (!force && sig === state.artSig) return;
  state.artSig = sig;

  const hasAny = !!(videos.length || covers.length || hasPublish);
  body.classList.toggle('is-empty', !hasAny);
  body.innerHTML = '';
  if (!hasAny) {
    body.appendChild(artifactsEmpty());
    return;
  }

  if (!['video', 'cover', 'publish'].includes(state.artTab)) state.artTab = 'video';
  const counts = {
    video: videos.length,
    cover: covers.length,
    publish: keys.length || (hasPublish ? 1 : 0),
  };
  const tabBar = document.createElement('div');
  tabBar.className = 'artifact-tabs';
  [['video', '成片'], ['cover', '封面'], ['publish', '发布']].forEach(([key, label]) => {
    const tab = document.createElement('button');
    tab.type = 'button';
    tab.className = 'art-tab' + (state.artTab === key ? ' is-active' : '');
    tab.dataset.action = 'art-tab';
    tab.dataset.tab = key;
    tab.innerHTML = `${label}<span class="art-tab-count">${counts[key]}</span>`;
    tabBar.appendChild(tab);
  });
  body.appendChild(tabBar);

  const pane = document.createElement('div');
  pane.className = 'artifact-pane';
  if (state.artTab === 'video') {
    pane.appendChild(videos.length
      ? videoBlock(videos, covers)
      : paneEmpty('还没有成片', '跑一次「一键出片」，这里会出现可播放的成片。'));
  } else if (state.artTab === 'cover') {
    pane.appendChild(covers.length
      ? coverBlock(covers)
      : paneEmpty('还没有封面', 'cover 阶段会出三版封面：3:4 / 9:16 / 16:9。'));
  } else {
    pane.appendChild(publishBlock(publish, keys, data));
  }
  body.appendChild(pane);
}

function paneEmpty(title, hint) {
  const wrap = document.createElement('div');
  wrap.className = 'empty-state';
  wrap.innerHTML = `<strong>${esc(title)}</strong><br>${esc(hint)}`;
  return wrap;
}

function artifactsEmpty() {
  const wrap = document.createElement('div');
  wrap.className = 'empty-state';
  wrap.innerHTML = '<strong>还没有产物</strong><br>写稿、选音色，然后点「一键出片」。<br>' +
    '<button class="btn btn-mini" type="button" data-action="run">开始出片</button>';
  return wrap;
}

function videoBlock(videos, covers) {
  const block = document.createElement('div');
  block.className = 'artifact-block';

  const frame = document.createElement('div');
  frame.className = 'video-frame';
  const video = document.createElement('video');
  video.controls = true;
  video.playsInline = true;
  video.preload = 'metadata';
  video.dataset.current = videos[0].url;
  video.src = videos[0].url;
  if (covers && covers.length) {
    // 竖屏成片优先用 9:16 封面当海报，避免横版封面被裁
    const poster = covers.find((c) => /9x16/.test(c.name)) || covers[0];
    video.poster = poster.url;
  }
  frame.appendChild(video);
  block.appendChild(frame);

  const meta = document.createElement('div');
  meta.className = 'video-meta';
  const platform = platformMeta(videos[0].platform || '');
  meta.innerHTML = `<span class="mono" data-video-name>${esc(videos[0].name)}</span>` +
    `<span>${esc([platform && platform.name, fmtBytes(videos[0].size)].filter(Boolean).join(' · '))}</span>`;
  block.appendChild(meta);

  if (videos.length > 1) {
    const tabs = document.createElement('div');
    tabs.className = 'video-tabs';
    videos.forEach((item, index) => {
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'file-chip' + (index === 0 ? ' is-active' : '');
      chip.dataset.action = 'video-tab';
      chip.dataset.url = item.url;
      chip.dataset.name = item.name;
      chip.textContent = item.name;
      tabs.appendChild(chip);
    });
    block.appendChild(tabs);
  }

  if (covers && covers.length) {
    const strip = document.createElement('div');
    strip.className = 'cover-strip';
    const label = document.createElement('span');
    label.className = 'cover-strip-label';
    label.textContent = '封面';
    strip.appendChild(label);
    covers.forEach((cover) => {
      const img = document.createElement('img');
      img.src = cover.url;
      img.alt = cover.name;
      img.title = `${cover.name}（点击查看封面）`;
      img.dataset.action = 'art-tab';
      img.dataset.tab = 'cover';
      strip.appendChild(img);
    });
    block.appendChild(strip);
  }
  return block;
}

function coverBlock(covers) {
  const block = document.createElement('div');
  block.className = 'artifact-block';
  const grid = document.createElement('div');
  grid.className = 'cover-grid';
  covers.forEach((cover) => {
    const cell = document.createElement('div');
    cell.className = 'cover-cell';
    const img = document.createElement('img');
    img.src = cover.url;
    img.alt = cover.name;
    img.loading = 'lazy';
    img.dataset.action = 'open-image';
    img.dataset.url = cover.url;
    img.title = `${cover.name} · ${fmtBytes(cover.size)}（点击看大图）`;
    const name = document.createElement('span');
    name.textContent = cover.name;
    cell.append(img, name);
    grid.appendChild(cell);
  });
  block.appendChild(grid);
  const hint = document.createElement('p');
  hint.className = 'artifact-hint';
  hint.textContent = '点击封面看大图 · 三版分别适配竖屏 / 3:4 / 横屏';
  block.appendChild(hint);
  return block;
}

function normalizePublishData(publish) {
  const data = publish && publish.data;
  if (!data || typeof data !== 'object') return {};
  const inner = data.platforms && typeof data.platforms === 'object' ? data.platforms : data;
  const out = {};
  Object.entries(inner).forEach(([key, value]) => {
    if (value && typeof value === 'object' && !key.startsWith('_')) out[key] = value;
  });
  return out;
}

function publishTextFor(key, data) {
  const publish = state.publish || {};
  if (publish.texts && typeof publish.texts[key] === 'string' && publish.texts[key].trim()) {
    return publish.texts[key];
  }
  const item = data[key] || {};
  const tags = (Array.isArray(item.tags) ? item.tags : []).map((tag) => {
    const value = String(tag);
    return value.startsWith('#') ? value : `#${value}`;
  }).join(' ');
  return [item.title || '', item.desc || '', tags].filter((x) => String(x).trim()).join('\n\n');
}

function publishBlock(publish, keys, data) {
  const block = document.createElement('div');
  block.className = 'artifact-block';

  const toolbar = document.createElement('div');
  toolbar.className = 'artifact-toolbar';
  toolbar.innerHTML =
    '<button class="btn btn-mini" type="button" data-action="rebuild">重建发布包</button>' +
    (publish && publish.exists && keys.length
      ? '<button class="btn btn-mini" type="button" data-action="copy-all">复制全部文案</button>'
      : '');
  block.appendChild(toolbar);

  if (!publish || !publish.exists) {
    block.appendChild(paneEmpty('还没有发布包',
      '出片完成后自动生成各平台标题、正文与标签；也可以手动重建。'));
    return block;
  }
  if (!keys.length) {
    const file = (publish.files || []).find((f) => f.name.endsWith('.json'));
    const wrap = document.createElement('div');
    wrap.className = 'empty-state';
    wrap.innerHTML = '<strong>publish.json 已存在</strong><br>结构未识别，可打开原始文件查看。' +
      (file ? `<br><a class="link-btn" href="${esc(file.url)}" target="_blank" rel="noopener">打开 ${esc(file.name)}</a>` : '');
    block.appendChild(wrap);
    return block;
  }

  if (!keys.includes(state.pubPlatform)) state.pubPlatform = keys[0];
  const switcher = document.createElement('div');
  switcher.className = 'pub-switch';
  keys.forEach((key) => {
    const meta = platformMeta(key);
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'pub-chip' + (state.pubPlatform === key ? ' is-active' : '');
    chip.dataset.action = 'pub-switch';
    chip.dataset.platform = key;
    chip.textContent = meta ? meta.name : key;
    switcher.appendChild(chip);
  });
  block.appendChild(switcher);

  const key = state.pubPlatform;
  const item = data[key] || {};
  const meta = platformMeta(key);
  const card = document.createElement('div');
  card.className = 'pub-card';

  const cardHead = document.createElement('div');
  cardHead.className = 'pub-head';
  cardHead.innerHTML = `<span class="pub-name">${esc(meta ? meta.name : key)}</span>`;
  const actions = document.createElement('span');
  actions.className = 'pub-actions';
  const copyBtn = document.createElement('button');
  copyBtn.type = 'button';
  copyBtn.className = 'btn btn-mini';
  copyBtn.dataset.action = 'copy';
  copyBtn.dataset.platform = key;
  copyBtn.textContent = '复制文案';
  actions.appendChild(copyBtn);
  if (meta && meta.upload_url) {
    const openBtn = document.createElement('button');
    openBtn.type = 'button';
    openBtn.className = 'btn btn-mini';
    openBtn.dataset.action = 'open';
    openBtn.dataset.platform = key;
    openBtn.textContent = '打开发布页';
    actions.appendChild(openBtn);
  }
  cardHead.appendChild(actions);
  card.appendChild(cardHead);

  if (item.title) {
    const title = document.createElement('div');
    title.className = 'pub-title';
    title.textContent = item.title;
    card.appendChild(title);
  }
  if (item.desc) {
    const desc = document.createElement('div');
    desc.className = 'pub-desc';
    desc.textContent = item.desc;
    card.appendChild(desc);
  }
  const tags = Array.isArray(item.tags) ? item.tags : [];
  if (tags.length) {
    const tagRow = document.createElement('div');
    tagRow.className = 'tags';
    tags.forEach((tag) => {
      const chip = document.createElement('span');
      chip.className = 'tag';
      chip.textContent = String(tag).startsWith('#') ? String(tag) : `#${tag}`;
      tagRow.appendChild(chip);
    });
    card.appendChild(tagRow);
  }
  const checklist = Array.isArray(item.checklist) ? item.checklist : [];
  if (checklist.length) {
    const ul = document.createElement('ul');
    ul.className = 'checklist';
    checklist.forEach((line) => {
      const li = document.createElement('li');
      li.textContent = String(line);
      ul.appendChild(li);
    });
    card.appendChild(ul);
  }
  if (item.notes) {
    const note = document.createElement('div');
    note.className = 'pub-foot';
    note.textContent = String(item.notes);
    card.appendChild(note);
  }
  const files = [];
  if (item.video) files.push(`视频 ${String(item.video).split('/').pop()}`);
  if (item.cover) files.push(`封面 ${String(item.cover).split('/').pop()}`);
  if (meta) files.push(`标题 ≤${meta.title_limit} 字 · 标签 ${meta.tag_count} 个`);
  if (files.length) {
    const foot = document.createElement('div');
    foot.className = 'pub-foot';
    foot.textContent = files.join(' · ');
    card.appendChild(foot);
  }
  block.appendChild(card);

  if (publish.markdown) {
    const details = document.createElement('details');
    details.innerHTML = '<summary class="link-btn" style="cursor:pointer">查看发布清单.md</summary>';
    const pre = document.createElement('pre');
    pre.className = 'pub-desc';
    pre.style.marginTop = '8px';
    pre.style.fontFamily = 'var(--font-mono)';
    pre.textContent = publish.markdown;
    details.appendChild(pre);
    block.appendChild(details);
  }
  return block;
}

function onArtifactClick(event) {
  const target = event.target.closest('[data-action]');
  if (!target) return;
  const action = target.dataset.action;
  if (action === 'run') { runPipeline(); return; }
  if (action === 'art-tab') {
    state.artTab = target.dataset.tab;
    renderArtifacts(true);
    return;
  }
  if (action === 'pub-switch') {
    state.pubPlatform = target.dataset.platform;
    renderArtifacts(true);
    return;
  }
  if (action === 'rebuild') { rebuildPublish(); return; }
  if (action === 'copy') {
    const key = target.dataset.platform;
    const data = normalizePublishData(state.publish);
    copyText(publishTextFor(key, data), '已复制发布文案');
    return;
  }
  if (action === 'copy-all') {
    const text = (state.publish && state.publish.markdown) || collectAllPublishText();
    if (!text) { toast('没有可复制的发布文案', 'warn'); return; }
    copyText(text, '已复制全部发布文案');
    return;
  }
  if (action === 'open') { openUpload(target.dataset.platform); return; }
  if (action === 'video-tab') {
    const video = el['artifacts-body'].querySelector('.video-frame video');
    if (video) {
      video.src = target.dataset.url;
      video.dataset.current = target.dataset.url;
      video.play().catch(() => {});
      const nameNode = el['artifacts-body'].querySelector('[data-video-name]');
      if (nameNode) nameNode.textContent = target.dataset.name || '';
    }
    el['artifacts-body'].querySelectorAll('.file-chip').forEach((chip) => {
      chip.classList.toggle('is-active', chip === target);
    });
    return;
  }
  if (action === 'open-image') {
    window.open(target.dataset.url, '_blank', 'noopener');
  }
}

function collectAllPublishText() {
  const data = normalizePublishData(state.publish);
  const parts = [];
  Object.keys(data).forEach((key) => {
    const meta = platformMeta(key);
    parts.push(`【${meta ? meta.name : key}】\n${publishTextFor(key, data)}`);
  });
  return parts.join('\n\n');
}

async function copyText(text, successMessage) {
  const value = String(text || '');
  if (!value) { toast('没有可复制的内容', 'warn'); return; }
  try {
    await navigator.clipboard.writeText(value);
    toast(successMessage || '已复制', 'success');
    return;
  } catch { /* 回退到 execCommand */ }
  const area = document.createElement('textarea');
  area.value = value;
  area.style.position = 'fixed';
  area.style.opacity = '0';
  document.body.appendChild(area);
  area.select();
  try {
    document.execCommand('copy');
    toast(successMessage || '已复制', 'success');
  } catch {
    toast('复制失败，请手动选择文本', 'error');
  } finally {
    area.remove();
  }
}

async function openUpload(platformKey) {
  if (!state.pid) return;
  try {
    const res = await api(`/api/projects/${enc(state.pid)}/publish/open`, {
      method: 'POST',
      body: JSON.stringify({ platform: platformKey }),
    });
    if (res.ok) toast(`已在浏览器打开：${res.url}`, 'success');
    else toast(res.error || '打开上传页失败', 'error');
  } catch (error) {
    toast(`打开上传页失败：${error.message}`, 'error');
  }
}

async function rebuildPublish() {
  if (!state.pid) return;
  toast('正在重建发布包…', 'info');
  try {
    const res = await api(`/api/projects/${enc(state.pid)}/publish/rebuild`, { method: 'POST' });
    if (res.ok) {
      toast('发布包已重建', 'success');
      await refreshDetail({ force: true });
    } else {
      toast(res.error || '重建失败', 'error');
    }
  } catch (error) {
    toast(`重建失败：${error.message}`, 'error');
  }
}

/* ── 新建 ─────────────────────────────────────────────────── */

async function createProject() {
  if (state.savingProject) return;
  state.savingProject = true;
  try {
    const style = (state.styles[0] && state.styles[0].key) || 'knowledge';
    const platform = (state.platforms[0] && state.platforms[0].key) || 'douyin';
    const res = await api('/api/projects', {
      method: 'POST',
      body: JSON.stringify({
        title: '未命名口播',
        script: '',
        voice: state.defaultVoice,
        style,
        platform,
        rate: '+0%',
      }),
    });
    const meta = res.meta;
    state.offsets[meta.id] = 0;
    await refreshProjects();
    await selectProject(meta.id);
    toast('已新建口播，先写稿吧', 'success');
    el['inp-title'].focus();
    el['inp-title'].select();
  } catch (error) {
    toast(`新建失败：${error.message}`, 'error');
  } finally {
    state.savingProject = false;
  }
}

/* ── 启动 ─────────────────────────────────────────────────── */

document.addEventListener('DOMContentLoaded', boot);

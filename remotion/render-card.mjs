#!/usr/bin/env node
/**
 * 口播工坊 · Remotion 卡片动效渲染器（可选引擎）
 * ---------------------------------------------------------------------------
 *   node remotion/render-card.mjs --data /tmp/card.json --out /tmp/card.webm \
 *        --fps 30 --style knowledge --template steps --duration 4.0 [--format webm|png|mp4]
 *
 * 设计分工（有意为之，不是偷懒）：
 *   * 排版/配色/字体自适应仍然由 koubo/cards.py + assets/cards/cards.css 决定
 *     —— tools/build-html.py 只读调用它，输出 body + CSS 变量 + @font-face。
 *   * 本 CLI + src/Card.tsx 只负责"时间轴"：把 --data 里的 _schedule / partial
 *     插值成每一帧的 inline style，逐帧截图后编码成带 alpha 的 WebM。
 *   这样 Remotion 换掉的只是"动效 + 编码"，不是"视觉"。
 *
 * 退出码：0 成功 / 1 通用失败 / 2 超时 / 3 输入非法 / 4 环境缺失
 * 失败一定往 stderr 写原因（上游据此回退到现有 PNG 路径）。
 */
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import crypto from 'node:crypto';
import {spawnSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, '..');
const CACHE = path.join(HERE, '.cache');

class Fail extends Error {
  constructor(message, code = 1) {
    super(message);
    this.code = code;
  }
}

const log = (msg) => process.stderr.write(`[render-card] ${msg}\n`);
const t0 = Date.now();
const since = (from = t0) => Math.round(Date.now() - from) / 1000;

// ------------------------------------------------------------------ 参数
function parseArgs(argv) {
  const out = {_flags: new Set()};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (!a.startsWith('--')) throw new Fail(`看不懂的参数 ${a}`, 3);
    const key = a.slice(2);
    if (['json', 'keep-cache', 'no-cache', 'verbose'].includes(key)) {
      out._flags.add(key);
      continue;
    }
    const val = argv[i + 1];
    if (val === undefined || val.startsWith('--')) throw new Fail(`--${key} 缺值`, 3);
    out[key] = val;
    i++;
  }
  return out;
}

// ------------------------------------------------------------------ 输入
function readInput(args) {
  let input = {};
  if (args.data) {
    const p = path.resolve(args.data);
    if (!fs.existsSync(p)) throw new Fail(`--data 不存在：${p}`, 3);
    try {
      input = JSON.parse(fs.readFileSync(p, 'utf8'));
    } catch (e) {
      throw new Fail(`--data 不是合法 JSON：${e.message}`, 3);
    }
  } else if (!args.html) {
    throw new Fail('缺 --data（或 --html）', 3);
  }

  const template = String(args.template || input.template || '').trim();
  if (!template) throw new Fail('缺 --template（或 data JSON 里的 template）', 3);
  const style = String(args.style || input.style || 'knowledge').trim();
  const width = Number(args.width || input.width || 880);
  if (!Number.isFinite(width) || width < 320 || width > 2000) {
    throw new Fail(`width 必须在 320~2000，拿到 ${args.width || input.width}`, 3);
  }
  const duration = Number(args.duration || input.duration || 4);
  if (!Number.isFinite(duration) || duration <= 0.2 || duration > 60) {
    throw new Fail(`duration 必须在 0.2~60 秒，拿到 ${args.duration || input.duration}`, 3);
  }
  const fps = Number(args.fps || input.fps || 30);
  if (!Number.isFinite(fps) || fps < 5 || fps > 120) throw new Fail(`fps 不合法：${args.fps}`, 3);

  const data = (input.data || input) && typeof input.data === 'object' ? input.data : {};
  return {template, style, width: Math.round(width), duration, fps: Math.round(fps), data};
}

// ------------------------------------------------------------------ HTML（复用 cards.py 的排版层）
function pythonBin() {
  const cands = [
    process.env.KOUBO_PYTHON,
    path.join(REPO, '.venv', 'bin', 'python'),
    path.join(REPO, '.venv', 'bin', 'python3'),
    'python3',
  ].filter(Boolean);
  for (const c of cands) {
    if (c.includes(path.sep) && !fs.existsSync(c)) continue;
    const r = spawnSync(c, ['-c', 'import sys; print(sys.version_info[0])'], {encoding: 'utf8'});
    if (r.status === 0) return c;
  }
  throw new Fail('找不到可用的 python（需要仓库 .venv 里的 python 或 python3）', 4);
}

function buildHtmlViaPython({template, style, width, data}) {
  const py = pythonBin();
  const started = Date.now();
  const r = spawnSync(py, [path.join(HERE, 'tools', 'build-html.py')], {
    cwd: REPO,
    input: JSON.stringify({template, style, width, data}),
    encoding: 'utf8',
    maxBuffer: 64 << 20,
    env: {...process.env, PYTHONPATH: REPO},
  });
  if (r.error) throw new Fail(`调 python 失败：${r.error.message}`, 4);
  if (r.status !== 0) {
    throw new Fail(`build-html.py 失败（rc=${r.status}）：${(r.stderr || '').trim().slice(0, 800)}`, 4);
  }
  try {
    const parsed = JSON.parse(r.stdout);
    parsed.__ms = Date.now() - started;
    return parsed;
  } catch (e) {
    throw new Fail(`build-html.py 输出不是 JSON：${e.message}`, 4);
  }
}

function loadHtml(args, spec) {
  if (args.html) {
    const p = path.resolve(args.html);
    if (!fs.existsSync(p)) throw new Fail(`--html 不存在：${p}`, 3);
    const raw = fs.readFileSync(p, 'utf8');
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (e) {
      throw new Fail(`--html 必须是 build-html.py 的 JSON 输出：${e.message}`, 3);
    }
    if (!parsed.body || !parsed.vars) throw new Fail('--html 里缺 body / vars', 3);
    parsed.__ms = 0;
    return parsed;
  }
  return buildHtmlViaPython(spec);
}

// ------------------------------------------------------------------ 环境
function findChrome(args) {
  const cands = [
    args.chrome,
    process.env.KOUBO_CHROME,
    process.env.CHROME_PATH,
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/Applications/Chromium.app/Contents/MacOS/Chromium',
    '/usr/bin/google-chrome',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
  ].filter(Boolean);
  for (const c of cands) if (fs.existsSync(c)) return c;
  return null; // 交给 Remotion 自己的浏览器（可能要下载）
}

function findFfmpeg() {
  const cands = [process.env.FFMPEG, 'ffmpeg'].filter(Boolean);
  for (const c of cands) {
    const r = spawnSync(c, ['-version'], {encoding: 'utf8'});
    if (r.status === 0) return c;
  }
  throw new Fail('找不到 ffmpeg（量 alpha 边框要用它）', 4);
}

function ensureFontsLink() {
  const pub = path.join(HERE, 'public');
  const link = path.join(pub, 'fonts');
  fs.mkdirSync(pub, {recursive: true});
  const src = path.join(REPO, 'assets', 'fonts');
  try {
    const st = fs.lstatSync(link);
    if (st.isSymbolicLink()) {
      if (path.resolve(pub, fs.readlinkSync(link)) === src) return;
      fs.unlinkSync(link);
    } else {
      return; // 已经是真目录（有人拷了字体进来）就用它
    }
  } catch {
    /* 不存在 → 建 */
  }
  fs.symlinkSync(path.relative(pub, src), link, 'dir');
}

// ------------------------------------------------------------------ bundle（带缓存）
function bundleHash() {
  const h = crypto.createHash('sha256');
  const add = (p) => {
    try {
      const st = fs.statSync(p);
      h.update(p);
      h.update(String(st.size));
      h.update(String(st.mtimeMs));
      if (fs.statSync(p).isFile() && st.size < 200_000) h.update(fs.readFileSync(p));
    } catch {
      /* ignore */
    }
  };
  const walk = (dir) => {
    for (const e of fs.readdirSync(dir, {withFileTypes: true})) {
      const p = path.join(dir, e.name);
      if (e.isDirectory()) walk(p);
      else add(p);
    }
  };
  walk(path.join(HERE, 'src'));
  add(path.join(HERE, 'package.json'));
  add(path.join(REPO, 'assets', 'cards', 'cards.css'));
  add(path.join(REPO, 'assets', 'cards', 'cards.js'));
  for (const f of fs.readdirSync(path.join(REPO, 'assets', 'fonts'))) {
    add(path.join(REPO, 'assets', 'fonts', f));
  }
  try {
    add(path.join(HERE, 'node_modules', 'remotion', 'package.json'));
  } catch {
    /* ignore */
  }
  return h.digest('hex').slice(0, 16);
}

async function ensureBundle(noCache) {
  const {bundle} = await import('@remotion/bundler');
  const hash = bundleHash();
  const dir = path.join(CACHE, 'bundle', hash);
  if (!noCache && fs.existsSync(path.join(dir, 'index.html'))) {
    log(`bundle 命中缓存 ${hash}`);
    return {serveUrl: dir, cached: true, hash};
  }
  const started = Date.now();
  fs.mkdirSync(path.join(CACHE, 'bundle'), {recursive: true});
  const tmp = `${dir}.tmp-${process.pid}`;
  fs.rmSync(tmp, {recursive: true, force: true});
  await bundle({
    entryPoint: path.join(HERE, 'src', 'index.ts'),
    publicDir: path.join(HERE, 'public'),
    outDir: tmp,
    onProgress: () => {},
  });
  fs.rmSync(dir, {recursive: true, force: true});
  fs.renameSync(tmp, dir);
  log(`bundle 完成 ${hash}（${since(started)}s）`);
  return {serveUrl: dir, cached: false, hash};
}

// ------------------------------------------------------------------ 量尺寸
/** 用 ffmpeg 把 alpha 通道导成 gray raw，在 Node 里量不透明包围盒（不需要图像库） */
function alphaBox(ffmpeg, png) {
  const probe = spawnSync(ffmpeg, ['-v', 'error', '-i', png, '-vf', 'alphaextract', '-f', 'rawvideo', '-pix_fmt', 'gray', '-'], {
    maxBuffer: 256 << 20,
  });
  if (probe.status !== 0) {
    throw new Fail(`读 alpha 失败：${(probe.stderr || '').toString().slice(0, 400)}`, 1);
  }
  const info = spawnSync(ffmpeg, ['-hide_banner', '-i', png], {encoding: 'utf8'});
  const dim = /Video:[^\n]*?(\d{2,5})x(\d{2,5})/.exec(`${info.stderr || ''}`);
  if (!dim) return null;
  const W = Number(dim[1]);
  const H = Number(dim[2]);
  const buf = probe.stdout;
  if (!buf || buf.length < W * H) return null;
  let x0 = W, y0 = H, x1 = -1, y1 = -1;
  for (let y = 0; y < H; y++) {
    const row = y * W;
    for (let x = 0; x < W; x++) {
      if (buf[row + x] > 0) {
        if (x < x0) x0 = x;
        if (x > x1) x1 = x;
        if (y < y0) y0 = y;
        if (y > y1) y1 = y;
      }
    }
  }
  if (x1 < 0) return null;
  return {x: x0, y: y0, w: x1 - x0 + 1, h: y1 - y0 + 1};
}

function geomKey(spec, html, out) {
  const h = crypto.createHash('sha256');
  h.update(JSON.stringify({t: spec.template, s: spec.style, w: spec.width, d: spec.data}));
  h.update(html.body);
  h.update(out);
  return h.digest('hex').slice(0, 16);
}

// ------------------------------------------------------------------ 主流程
async function main() {
  const args = parseArgs(process.argv.slice(2));
  const flags = args._flags;
  const timeoutMs = Math.max(5, Number(args.timeout || 60)) * 1000;
  const spec = readInput(args);
  const format = String(args.format || 'webm').toLowerCase();
  if (!['webm', 'png', 'mp4'].includes(format)) throw new Fail(`--format 只支持 webm|png|mp4，拿到 ${format}`, 3);
  if (!args.out) throw new Fail('缺 --out', 3);
  const outPath = path.resolve(args.out);

  const timings = {};
  let timedOut = false;
  let cancel = null;

  // 数字滚动：partial 若给了就滚到 partial*目标值
  const partialRaw = Number(spec.data.partial);
  const partial = Number.isFinite(partialRaw) ? Math.max(0, Math.min(1, partialRaw)) : 1;

  const ffmpeg = findFfmpeg();
  ensureFontsLink();

  {
    // 数字卡：让 cards.py 按 partial=0 出「隐形宽度尺 + 中间值槽」的 DOM，
    // 否则它会渲成最终值、没有 .cu-live 可写（视觉同选，只是少了滚动槽）
    const STEPS_TPLS0 = ['steps', 'bullets', 'flow', 'timeline', 'proscons'];
    const COUNT_TPLS0 = ['stat', 'metric'];
    const motionKind = args.motion || (STEPS_TPLS0.includes(spec.template) ? 'steps' : COUNT_TPLS0.includes(spec.template) ? 'count' : 'none');
    const htmlSpec = motionKind === 'count' && COUNT_TPLS0.includes(spec.template)
      ? {...spec, data: {...spec.data, partial: 0}}
      : spec;
    const html = loadHtml(args, htmlSpec);
    timings.html = html.__ms ? html.__ms / 1000 : 0;
    if (html.warnings && html.warnings.length) for (const w of html.warnings.slice(0, 3)) log(`warn: ${w}`);
    if (!html.body) throw new Fail('排版结果为空（body 缺失）', 1);

    const cssText = fs.readFileSync(path.join(REPO, 'assets', 'cards', 'cards.css'), 'utf8');
    const motionCss = fs.readFileSync(path.join(HERE, 'src', 'motion.css'), 'utf8');
    const fitJs = fs.readFileSync(path.join(REPO, 'assets', 'cards', 'cards.js'), 'utf8');

    // ---------------------------------------------------------------- 动效参数
    const STEPS_TPLS = ['steps', 'bullets', 'flow', 'timeline', 'proscons'];
    const COUNT_TPLS = ['stat', 'metric'];
    let kind = args.motion || (STEPS_TPLS.includes(spec.template) ? 'steps' : COUNT_TPLS.includes(spec.template) ? 'count' : 'none');
    if (!['steps', 'count', 'none'].includes(kind)) throw new Fail(`--motion 只支持 steps|count|none，拿到 ${kind}`, 3);

    const itemsOf = (d) => {
      const arr = (v) => (Array.isArray(v) ? v.length : v ? 1 : 0);
      if (spec.template === 'proscons') return arr(d.left) + arr(d.right);
      if (spec.template === 'steps' || spec.template === 'bullets' || spec.template === 'flow' || spec.template === 'timeline')
        return arr(d.items);
      return 0;
    };
    const n = kind === 'steps' ? itemsOf(spec.data) : 0;
    const rawSched = Array.isArray(spec.data._schedule) ? spec.data._schedule : [];
    const schedule = [];
    const span = Math.max(0.6, spec.duration - 0.35);
    for (let i = 0; i < n; i++) {
      let v = Number(rawSched[i]);
      if (!Number.isFinite(v)) v = (span * i) / Math.max(1, n - 1);
      schedule.push(Math.max(0, Math.min(spec.duration - 0.06, v)));
    }
    for (let i = 1; i < schedule.length; i++) schedule[i] = Math.max(schedule[i], schedule[i - 1] + (i > 1 ? 0.12 : 0));

    const anim = {
      kind,
      ramp: Number(args.ramp || 0.26),
      shift: 8,
      schedule: schedule.map((v) => Math.round(v * 1000) / 1000),
      rollStart: Number(args['roll-start'] || 0.12),
      rollDur: Number(spec.data.duration_roll || Math.min(1.2, Math.max(0.55, spec.duration * 0.5))),
      rollScale: partial,
      stagger: kind === 'count' && spec.template === 'stat' ? 0.09 : 0,
      enter: Number(args.enter || 0.42),
      enterScale: Number(args['enter-scale'] || 0.92),
      exit: Number(args.exit || 0.26),
    };

    const baseProps = {
      tpl: spec.template,
      cssText,
      motionCss,
      fontCss: html.font_css || '',
      vars: html.vars || {},
      body: html.body,
      fitJs,
      anim,
      canvasW: Math.round(html.canvas_w),
      outW: 0,
      outH: 0,
      offX: 0,
      offY: 0,
      scale: spec.width / 880,
      duration: spec.duration,
      fps: spec.fps,
      mode: 'render',
      // 量尺寸那张必须留 alpha 才能读到包围盒；mp4 的底色只在正片里铺
      bg: 'transparent',
    };

    // ---------------------------------------------------------------- Remotion
    let renderer;
    try {
      renderer = await import('@remotion/renderer');
    } catch (e) {
      throw new Fail(`@remotion/renderer 不可用：${e.message}（在 remotion/ 下 npm install）`, 4);
    }
    const {selectComposition, renderFrames, renderStill, makeCancelSignal, ensureBrowser, openBrowser} = renderer;
    const browserExecutable = findChrome(args);
    const {cancelSignal, cancel: cancelRender} = makeCancelSignal();
    cancel = cancelRender;
    const deadline = t0 + timeoutMs;
    const watchdog = setTimeout(() => {
      timedOut = true;
      log(`超时：超过 ${timeoutMs / 1000}s，中止渲染`);
      try {
        cancelRender();
      } catch {
        /* ignore */
      }
    }, timeoutMs);
    // Remotion 的 timeoutInMilliseconds 下限是 7000；真正的截止时间由看门狗负责
    const remaining = () => Math.max(7000, deadline - Date.now());

    try {
      if (browserExecutable) {
        log(`浏览器：${browserExecutable}`);
        await ensureBrowser({browserExecutable, logLevel: 'error'});
      } else {
        log('没找到本机 Chrome，交给 Remotion 自动准备浏览器（会下载 Chrome Headless Shell）');
        await ensureBrowser({logLevel: 'error'});
      }
      const bundleInfo = await ensureBundle(flags.has('no-cache'));
      timings.bundle = since();
      if (timedOut) throw new Fail('超时', 2);

      // --- 1) 量卡片包围盒（画满整张画布渲一张静帧，再用 alpha 边框裁）
      const gkey = geomKey(spec, html, outPath);
      const geomFile = path.join(CACHE, 'geom', `${gkey}.json`);
      let geom = null;
      if (!flags.has('no-cache') && fs.existsSync(geomFile)) {
        try {
          geom = JSON.parse(fs.readFileSync(geomFile, 'utf8'));
          log(`尺寸命中缓存 ${geom.w}x${geom.h} @${geom.x},${geom.y}`);
        } catch {
          geom = null;
        }
      }
      if (!geom) {
        const measureProps = {...baseProps, mode: 'measure'};
        const started = Date.now();
        const mComp = await selectComposition({
          serveUrl: bundleInfo.serveUrl,
          id: 'Card',
          inputProps: measureProps,
          browserExecutable: browserExecutable || undefined,
          logLevel: 'error',
        });
        const tmpPng = path.join(os.tmpdir(), `koubo-rm-measure-${process.pid}.png`);
        await renderStill({
          composition: mComp,
          serveUrl: bundleInfo.serveUrl,
          output: tmpPng,
          frame: 0,
          imageFormat: 'png',
          inputProps: measureProps,
          browserExecutable: browserExecutable || undefined,
          logLevel: 'error',
          timeoutInMilliseconds: Math.min(20000, remaining()),
        });
        const box = alphaBox(ffmpeg, tmpPng);
        fs.rmSync(tmpPng, {force: true});
        if (!box) throw new Fail('量尺寸失败：静帧里没有不透明像素（字体/HTML 没渲染出来？）', 1);
        // 留 2px 余量，避免 spring 过冲/阴影正好卡在边界；宽高取偶数（VP9 yuv420 要求）
        const pad = 2;
        const x = Math.max(0, box.x - pad);
        const y = Math.max(0, box.y - pad);
        geom = {
          x,
          y,
          w: Math.min(baseProps.canvasW - x, box.w + pad * 2) & ~1,
          h: (box.h + pad * 2) & ~1,
        };
        fs.mkdirSync(path.dirname(geomFile), {recursive: true});
        fs.writeFileSync(geomFile, JSON.stringify(geom));
        timings.measure = since(started);
        log(`量尺寸 ${geom.w}x${geom.h} @${geom.x},${geom.y}（${since(started)}s）`);
      } else {
        timings.measure = 0;
      }
      if (timedOut) throw new Fail('超时', 2);

      // 输出宽度与现有 PNG 对齐：Python 出的是 width 宽，这里用 Remotion 的 scale 直接出同宽度
      const targetW = Math.max(2, Math.round(Number(args['out-width'] || spec.width)));
      const g = {...geom};
      let scale = targetW / g.w;
      let guard = 4;
      while (Math.round(g.h * scale) % 2 !== 0 && guard-- > 0 && g.h > 2) g.h -= 1;
      scale = (targetW / g.w) * Number(args.scale || 1);
      const props = {
        ...baseProps,
        outW: g.w,
        outH: g.h,
        offX: g.x,
        offY: g.y,
        bg: format === 'mp4' ? String(args.bg || '#0B1120') : 'transparent',
      };
      timings.outW = Math.round(g.w * scale);
      timings.outH = Math.round(g.h * scale);
      const concurrency = Math.max(
        1,
        Math.min(8, Number(args.concurrency || Math.max(2, Math.floor(os.cpus().length / 3)))),
      );

      const started = Date.now();
      fs.mkdirSync(path.dirname(outPath), {recursive: true});

      if (format === 'png') {
        const settled = Math.max(0, Math.round((spec.duration - anim.exit - 1 / spec.fps) * spec.fps));
        const last = Math.max(0, Math.round(spec.duration * spec.fps) - 1);
        const frameNo = Math.max(0, Math.min(last, Number(args.frame ?? settled)));
        const comp = await selectComposition({
          serveUrl: bundleInfo.serveUrl,
          id: 'Card',
          inputProps: props,
          browserExecutable: browserExecutable || undefined,
          logLevel: 'error',
        });
        await renderStill({
          composition: comp,
          serveUrl: bundleInfo.serveUrl,
          output: outPath,
          frame: frameNo,
          imageFormat: 'png',
          inputProps: props,
          browserExecutable: browserExecutable || undefined,
          logLevel: 'error',
          timeoutInMilliseconds: Math.min(20000, remaining()),
          scale,
        });
        timings.render = since(started);
        emit({out: outPath, format, width: timings.outW, height: timings.outH, frame: frameNo, fps: spec.fps, timings});
        return;
      }

      const comp = await selectComposition({
        serveUrl: bundleInfo.serveUrl,
        id: 'Card',
        inputProps: props,
        browserExecutable: browserExecutable || undefined,
        logLevel: 'error',
        timeoutInMilliseconds: remaining(),
      });
      timings.select = since(started);
      if (timedOut) throw new Fail('渲染超时（selectComposition 之后）', 2);

      // --- 2) 逐帧出图：Remotion 常驻一个 Chrome、多 tab 并发截当前帧
      const codec = format === 'mp4' ? 'h264' : String(args.codec || 'vp9');
      const ss = Math.max(1, Math.min(3, Number(args.supersample || 1)));
      const framesDir = path.join(os.tmpdir(), `koubo-rm-frames-${process.pid}`);
      fs.rmSync(framesDir, {recursive: true, force: true});
      fs.mkdirSync(framesDir, {recursive: true});
      let lastPct = -1;
      const frameStart = Date.now();
      // 注意：renderFrames 内部不看 browserExecutable，会去下载 Chrome Headless Shell（140MB）。
      // 这里自己 openBrowser 再传 puppeteerInstance，才能用本机 Chrome。
      const browserInstance = await openBrowser('chrome', {
        browserExecutable: browserExecutable || null,
        logLevel: 'error',
      });
      let framesInfo;
      try {
        framesInfo = await renderFrames({
        composition: comp,
        serveUrl: bundleInfo.serveUrl,
        inputProps: props,
        outputDir: framesDir,
        imageFormat: 'png',
        scale: ss,
        concurrency,
        muted: true,
        logLevel: flags.has('verbose') ? 'verbose' : 'error',
        puppeteerInstance: browserInstance,
        cancelSignal,
        timeoutInMilliseconds: Math.min(25000, remaining()),
        onStart: ({frameCount}) => log(`逐帧出图 ${frameCount} 帧${ss > 1 ? `（${ss}x 超采样）` : ''}，并发 ${concurrency}`),
        onFrameUpdate: (done, idx) => {
          const pct = Math.floor((done / Math.max(1, comp.durationInFrames)) * 100);
          if (pct >= lastPct + 20) {
            lastPct = pct;
            log(`逐帧 ${pct}%（${since(frameStart)}s）`);
          }
        },
        onBrowserLog: (l) => {
          if (flags.has('verbose')) log(`browser: ${l.text}`);
        },
        });
      } finally {
        try {
          await browserInstance.close({silent: true});
        } catch {
          /* ignore */
        }
      }
      timings.frames = since(frameStart);
      if (timedOut) throw new Fail('超时', 2);

      // --- 3) ffmpeg 编码：一张 PNG 不丢，按 lanczos 缩到目标宽度（= 现有 PNG 的 width）
      const files = fs
        .readdirSync(framesDir)
        .filter((f) => /^element-\d+\.png$/.test(f))
        .sort();
      if (!files.length) throw new Fail(`${framesInfo.frameCount || '?'} 帧渲染完成但没写出 PNG`, 1);
      const first = /^element-(\d+)\.png$/.exec(files[0]);
      const padLen = first[1].length;
      const startNo = Number(first[1]);
      const outW = Math.round(g.w * scale);
      const outH = Math.round(g.h * scale);
      const vf = `scale=${outW}:${outH}:flags=lanczos,format=${format === 'mp4' ? 'yuv420p' : 'yuva420p'}`;
      const ffArgs = [
        '-y', '-v', 'error',
        '-framerate', String(spec.fps),
        '-start_number', String(startNo),
        '-i', path.join(framesDir, `element-%0${padLen}d.png`),
        '-vf', vf,
      ];
      if (format === 'mp4') {
        ffArgs.push('-c:v', 'libx264', '-preset', 'veryfast', '-crf', String(Number(args.crf || 18)), '-pix_fmt', 'yuv420p', '-movflags', '+faststart');
      } else if (codec === 'vp8') {
        ffArgs.push('-c:v', 'libvpx', '-b:v', '0', '-crf', String(Number(args.crf || 28)), '-pix_fmt', 'yuva420p', '-auto-alt-ref', '0', '-deadline', 'good', '-cpu-used', '2');
      } else {
        ffArgs.push('-c:v', 'libvpx-vp9', '-b:v', '0', '-crf', String(Number(args.crf || 28)), '-pix_fmt', 'yuva420p', '-auto-alt-ref', '0', '-row-mt', '1', '-deadline', 'good', '-cpu-used', '2');
      }
      ffArgs.push('-an', '-f', format === 'mp4' ? 'mp4' : 'webm', '-t', spec.duration.toFixed(3), outPath);
      const encStart = Date.now();
      const enc = spawnSync(ffmpeg, ffArgs, {encoding: 'utf8', maxBuffer: 32 << 20});
      if (enc.status !== 0) {
        throw new Fail(`ffmpeg 编码失败：${(enc.stderr || '').trim().slice(0, 600)}`, 1);
      }
      timings.encode = since(encStart);
      timings.frames_dir = framesDir;
      if (!flags.has('keep-cache')) fs.rmSync(framesDir, {recursive: true, force: true});

      timings.render = since(started);
      log(`完成 ${path.basename(outPath)}（${outW}x${outH}, ${codec}, 出图 ${timings.frames}s + 编码 ${timings.encode}s）`);
      emit({
        out: outPath,
        format,
        codec,
        pixelFormat: format === 'mp4' ? 'yuv420p' : 'yuva420p',
        width: outW,
        height: outH,
        supersample: ss,
        fps: spec.fps,
        frames: files.length,
        duration: spec.duration,
        motion: anim.kind,
        schedule: anim.schedule,
        timings,
      });
    } finally {
      clearTimeout(watchdog);
      if (timedOut) {
        const e = new Fail(`渲染超时（>${timeoutMs / 1000}s），已中止`, 2);
        throw e;
      }
    }
  }
}

function emit(payload) {
  const body = {...payload, ok: true, total: since()};
  process.stdout.write(`${JSON.stringify(body)}\n`);
}

main().catch((e) => {
  const code = typeof e?.code === 'number' ? e.code : 1;
  process.stderr.write(`[render-card] 失败：${e?.message || e}\n`);
  if (code !== 2) process.stderr.write('[render-card] 提示：上游可据此回退到现有 PNG/ffmpeg 路径\n');
  process.exit(code);
});

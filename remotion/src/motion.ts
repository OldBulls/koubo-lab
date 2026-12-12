/**
 * 口播工坊 · Remotion 动效数学（纯函数，只依赖 frame/fps）
 *
 * 这里只做"时间 → 状态"的换算：把现有 3 帧离散方案里的三种态
 * （未到 42% / 已过 78% / 当前 100% + 高亮）变成连续插值。
 * 所有常量都与 koubo/cards.py + assets/cards/cards.css 的语义对齐：
 *   - cards.css：.is-todo{opacity:.42} .is-past{opacity:.78}，当前条 100%
 *   - 点亮时刻 = data._schedule[k]（秒），与 pipeline 传给 render_frames 的一致
 *
 * 铁律：同一 frame 必须算出同一结果（无 Date.now / Math.random）。
 */

export type AnimKind = 'steps' | 'count' | 'none';

export interface AnimSpec {
  kind: AnimKind;
  /** 一次"点亮/变暗"的过渡时长（秒）。0.24~0.3 最像"手指点过去" */
  ramp: number;
  /** 当前条位移（CSS px，880 宽基准下的值，运行时按 scale 缩放） */
  shift: number;
  /** 每一条的点亮时刻（秒，升序）。缺省时按均分生成 */
  schedule: number[];
  /** 数字滚动：开始时刻 / 时长 / 目标值系数（partial） */
  rollStart: number;
  rollDur: number;
  rollScale: number;
  /** 多列 stat 的错峰（秒/列） */
  stagger: number;
  /** 进场：spring 时长与起始缩放；退场：淡出时长 */
  enter: number;
  enterScale: number;
  exit: number;
}

export const clamp01 = (v: number): number => (v < 0 ? 0 : v > 1 ? 1 : v);

export const easeOutCubic = (t: number): number => 1 - Math.pow(1 - clamp01(t), 3);

export const easeInOutCubic = (t: number): number =>
  t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;

/** 均分点亮时刻：没有 _schedule 时的兜底（和 pipeline.build_frames 的同款思路） */
export function evenSchedule(n: number, duration: number, duration_roll = 0): number[] {
  if (n <= 0) return [];
  const start = Math.min(0.35, duration * 0.08);
  const span = Math.max(0.5, duration * 0.62 - duration_roll);
  if (n === 1) return [start];
  return Array.from({ length: n }, (_, i) => round3(start + (span * i) / (n - 1)));
}

export const round3 = (v: number): number => Math.round(v * 1000) / 1000;

/**
 * 一条的连续状态。
 *
 * a      = 这条"到达"的进度 0→1（到达后不再退回）
 * on     = "当前条"浓度 0→1→0（下一条到达时被顶掉）
 * opacity= 0.42 →(到达) 1.0 →(被顶掉) 0.78，与 cards.css 的三态一一对上
 */
export interface ItemState {
  a: number;
  on: number;
  opacity: number;
  shift: number;
  /** 当前条索引（-1 = 还没开始） */
  active: number;
  cls: '' | 'is-todo' | 'is-past' | 'is-on';
}

export function itemStates(t: number, schedule: number[], ramp: number, shift: number): ItemState[] {
  const n = schedule.length;
  const r = Math.max(1 / 240, ramp);
  let active = -1;
  for (let i = 0; i < n; i++) if (t >= schedule[i]) active = i;
  return schedule.map((s, i) => {
    const a = easeInOutCubic(clamp01((t - s) / r));
    const next = i + 1 < n ? easeInOutCubic(clamp01((t - schedule[i + 1]) / r)) : 0;
    const on = a * (1 - next);
    const opacity = 0.42 + 0.36 * a + 0.22 * on;
    const cls: ItemState['cls'] =
      active < 0 ? 'is-todo' : i < active ? 'is-past' : i === active ? 'is-on' : 'is-todo';
    return { a: round3(a), on: round3(on), opacity: round3(opacity), shift: -shift * on, active, cls };
  });
}

/**
 * 数字中间值。easeOutCubic 收尾平滑且不冲过头 —— 数字卡冲过头会被读成"数据是假的"。
 * target 已经乘过 partial / 起始值，这里只负责曲线。
 */
export function rollValue(t: number, start: number, dur: number, target: number): number {
  if (t <= start) return 0;
  const p = clamp01((t - start) / Math.max(1 / 240, dur));
  return target * easeOutCubic(p);
}

/** "3.2" / "1,284.6" / "87" 的格式风格，用于中间值保持小数位与千分位 */
export interface NumStyle {
  decimals: number;
  grouped: boolean;
  sign: string;
  prefix: string;
  suffix: string;
  value: number;
}

const NUM_RE = /^([+\-\u2212]?)(\d[\d,]*(?:\.\d+)?)(.*)$/s;

export function parseNumStyle(raw: string): NumStyle | null {
  const m = NUM_RE.exec((raw || '').trim());
  if (!m) return null;
  const digits = m[2];
  const plain = digits.replace(/,/g, '');
  const value = Number(plain);
  if (!Number.isFinite(value)) return null;
  return {
    sign: m[1] === '\u2212' ? '-' : m[1],
    decimals: plain.includes('.') ? plain.split('.')[1].length : 0,
    grouped: digits.includes(','),
    value,
    prefix: '',
    suffix: m[3] || '',
  };
}

/** 与 koubo.cards.scale_num 同款：小数位不变，整数 ≥1000 才补千分位 */
export function formatLike(style: NumStyle, value: number): string {
  const v = Math.abs(value);
  const body =
    style.decimals > 0
      ? style.grouped
        ? v.toLocaleString('en-US', {
            minimumFractionDigits: style.decimals,
            maximumFractionDigits: style.decimals,
          })
        : v.toFixed(style.decimals)
      : (style.grouped ? Math.round(v).toLocaleString('en-US') : String(Math.round(v)));
  return `${style.sign}${body}`;
}

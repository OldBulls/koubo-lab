import React, {useEffect, useLayoutEffect, useMemo, useRef, useState} from 'react';
import {
  AbsoluteFill,
  continueRender,
  delayRender,
  spring,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';
import {
  type AnimSpec,
  clamp01,
  easeInOutCubic,
  formatLike,
  itemStates,
  parseNumStyle,
  rollValue,
} from './motion';

export interface CardProps {
  /** 模板名（steps / stat / …），只用于挑选择器与调试 */
  tpl: string;
  /** assets/cards/cards.css 原文（同一份文件，不复制不改写） */
  cssText: string;
  /** remotion/src/motion.css 原文：只加"浓度"钩子 */
  motionCss: string;
  /** cards.py 的 @font-face 规则（file:// 会被改写成 staticFile 路径） */
  fontCss: string;
  /** cards.py style_tokens() 的 CSS 变量，原样落到容器上 */
  vars: Record<string, string>;
  /** cards.py 渲染出的卡片 HTML 片段（.card 一棵树） */
  body: string;
  /** assets/cards/cards.js 原文：文本自适应 / 中文断词，跑的是同一份代码 */
  fitJs: string;
  anim: AnimSpec;
  /** 画布宽（= 卡片宽 + 2*bleed），量尺寸时用 */
  canvasW: number;
  /** 输出画幅：从画布上裁出来的卡片框 */
  outW: number;
  outH: number;
  offX: number;
  offY: number;
  /** 880 → 当前宽度的缩放比，位移量按这个放缩 */
  scale: number;
  duration: number;
  fps: number;
  /** 'measure' = 关掉动画只量尺寸；'render' = 正常出片 */
  mode: 'measure' | 'render';
  /** mp4 等没有 alpha 的场景铺底色；webm 保持 transparent */
  bg: string;
}

const AXIS: Record<string, {sel: string; axis: 'X' | 'Y'; shift: number}> = {
  steps: {sel: '.tpl-steps .step', axis: 'X', shift: 8},
  bullets: {sel: '.tpl-bullets .bul-item', axis: 'X', shift: 8},
  timeline: {sel: '.tpl-timeline .tl-item', axis: 'X', shift: 6},
  proscons: {sel: '.tpl-proscons .pc-item', axis: 'X', shift: 6},
  flow: {sel: '.tpl-flow .fl-node', axis: 'X', shift: 8},
};

const set = (el: HTMLElement, prop: string, value: string) => {
  if (el.style.getPropertyValue(prop) !== value) el.style.setProperty(prop, value);
};

export const Card: React.FC<CardProps> = (props) => {
  const frame = useCurrentFrame();
  const {fps, durationInFrames} = useVideoConfig();
  const host = useRef<HTMLDivElement>(null);
  const done = useRef(false);
  const [handle] = useState(() => delayRender('koubo-card-fit', {timeoutInMilliseconds: 25000}));

  const fontCss = useMemo(
    () =>
      props.fontCss.replace(/url\("file:[^"]*?\/([^/"?]+)"\)/g, (_m, file: string) => {
        try {
          return `url("${staticFile(`fonts/${file}`)}")`;
        } catch {
          return `url("${file}")`;
        }
      }),
    [props.fontCss],
  );

  // 文本自适应 / 中文断词：跑仓库里那份 cards.js（异步，等 __fits.ready）
  useEffect(() => {
    if (done.current) return;
    done.current = true;
    try {
      (0, eval)(props.fitJs);
    } catch {
      continueRender(handle);
      return;
    }
    const started = Date.now();
    const tick = () => {
      const w = window as unknown as {__fits?: {ready?: boolean}};
      if (w.__fits?.ready || Date.now() - started > 20000) {
        continueRender(handle);
        return;
      }
      setTimeout(tick, 8);
    };
    tick();
  }, [handle, props.fitJs]);

  const t = props.mode === 'measure' ? props.duration : frame / fps;
  const total = durationInFrames / fps;

  useLayoutEffect(() => {
    const root = host.current;
    if (!root) return;
    const card = root.querySelector<HTMLElement>('.card');
    if (!card) return;

    // ---------------------------------------------------------------- 进场 / 出场
    let cardScale = 1;
    let cardOpacity = 1;
    if (props.mode !== 'measure') {
      const enterFrames = Math.max(2, Math.round(props.anim.enter * fps));
      const s = spring({
        frame,
        fps,
        config: {damping: 13, mass: 0.6, stiffness: 110},
        durationInFrames: enterFrames,
      });
      cardScale = props.anim.enterScale + (1 - props.anim.enterScale) * s;
      cardOpacity = clamp01(s * 2.6);
      if (props.anim.exit > 0 && total > props.anim.exit) {
        const p = clamp01((t - (total - props.anim.exit)) / props.anim.exit);
        cardOpacity *= 1 - easeInOutCubic(p);
        cardScale *= 1 - 0.015 * easeInOutCubic(p);
      }
    }
    set(card, 'transform-origin', '50% 50%');
    set(card, 'transform', `scale(${cardScale.toFixed(5)})`);
    set(card, 'opacity', cardOpacity.toFixed(4));

    // ---------------------------------------------------------------- 逐条点亮
    const spec = props.anim;
    if (spec.kind === 'steps') {
      const target = AXIS[props.tpl] ?? AXIS.steps;
      const vertical =
        props.tpl === 'flow' && card.classList.contains('is-v')
          ? true
          : props.tpl === 'timeline' && !card.classList.contains('is-h');
      const axis: 'X' | 'Y' = props.tpl === 'flow' ? (vertical ? 'X' : 'Y') : target.axis;
      const shift = (props.tpl === 'flow' ? (vertical ? 8 : 6) : target.shift) * props.scale;
      card.classList.add('is-live');
      const els = Array.from(card.querySelectorAll<HTMLElement>(target.sel));
      const states = itemStates(t, spec.schedule, spec.ramp, shift);
      els.forEach((el, i) => {
        const st = states[i];
        if (!st) return;
        el.dataset.hl = '';
        set(el, 'opacity', st.opacity.toFixed(4));
        set(el, 'transform', `translate${axis}(${st.shift.toFixed(2)}px)`);
        set(el, '--hl', st.on.toFixed(4));
        const want = st.cls;
        if (want && !el.classList.contains(want)) {
          el.classList.remove('is-on', 'is-past', 'is-todo');
          el.classList.add(want);
        }
      });
      // flow 的箭头：讲过的亮、没到的暗（cards.css 的两个离散态，这里同样只翻 class）
      if (props.tpl === 'flow') {
        const arrows = Array.from(card.querySelectorAll<HTMLElement>('.tpl-flow .fl-arrow'));
        arrows.forEach((el, i) => {
          const cls = i < (states[i]?.active ?? -1) ? 'is-past' : 'is-todo';
          if (!el.classList.contains(cls)) {
            el.classList.remove('is-past', 'is-todo');
            el.classList.add(cls);
          }
        });
      }
    }

    // ---------------------------------------------------------------- 数字滚动
    if (spec.kind === 'count') {
      const lives = Array.from(card.querySelectorAll<HTMLElement>('.cu-live'));
      lives.forEach((el, j) => {
        const ghost = el.parentElement?.querySelector<HTMLElement>('.cu-ghost');
        const style = parseNumStyle(ghost?.textContent ?? '');
        if (!style) return;
        const target = style.value * spec.rollScale;
        const start = spec.rollStart + j * spec.stagger;
        const text = formatLike(style, rollValue(t, start, spec.rollDur, target));
        if (el.textContent !== text) el.textContent = text;
      });
    }
  }, [frame, fps, t, total, props.anim, props.mode, props.scale, props.tpl]);

  return (
    <AbsoluteFill style={{backgroundColor: props.bg}}>
      <style dangerouslySetInnerHTML={{__html: fontCss}} />
      <style dangerouslySetInnerHTML={{__html: props.cssText}} />
      <style dangerouslySetInnerHTML={{__html: props.motionCss}} />
      <div
        ref={host}
        style={{
          position: 'absolute',
          left: -props.offX,
          top: -props.offY,
          width: props.canvasW,
          ...(props.vars as React.CSSProperties),
        }}
      >
        <div className="stage" dangerouslySetInnerHTML={{__html: props.body}} />
      </div>
    </AbsoluteFill>
  );
};

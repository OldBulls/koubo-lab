import React from 'react';
import {Composition} from 'remotion';
import {Card, type CardProps} from './Card';
import type {AnimSpec} from './motion';

const NO_ANIM: AnimSpec = {
  kind: 'none',
  ramp: 0.26,
  shift: 8,
  schedule: [],
  rollStart: 0.1,
  rollDur: 1.1,
  rollScale: 1,
  stagger: 0,
  enter: 0.42,
  enterScale: 0.92,
  exit: 0.26,
};

export const DEFAULT_PROPS: CardProps = {
  tpl: 'steps',
  cssText: '',
  motionCss: '',
  fontCss: '',
  vars: {},
  body: '',
  fitJs: '',
  anim: NO_ANIM,
  canvasW: 1120,
  outW: 1120,
  outH: 1200,
  offX: 0,
  offY: 0,
  scale: 1,
  duration: 4,
  fps: 30,
  mode: 'render',
  bg: 'transparent',
};

export const Root: React.FC = () => (
  <Composition
    id="Card"
    component={Card}
    durationInFrames={120}
    fps={30}
    width={1120}
    height={1200}
    defaultProps={DEFAULT_PROPS}
    calculateMetadata={({props}) => {
      const fps = Math.max(1, Math.round(props.fps || 30));
      const durationInFrames = Math.max(1, Math.round((props.duration || 4) * fps));
      if (props.mode === 'measure') {
        // 量尺寸时用"宽 = 整张画布、高 = 足够高"的画幅，让卡片完整落到画布里
        return {width: Math.round(props.canvasW), height: 1920, fps, durationInFrames: 1};
      }
      return {
        width: Math.max(2, Math.round(props.outW)),
        height: Math.max(2, Math.round(props.outH)),
        fps,
        durationInFrames,
      };
    }}
  />
);

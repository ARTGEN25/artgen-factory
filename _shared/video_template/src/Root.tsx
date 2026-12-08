import React from 'react';
import {Composition} from 'remotion';
import {calculateMainVideoMetadata, MainVideo} from './MainVideo';
import type {MainVideoProps} from './MainVideo';
import {HudOverlay, hudCardMetadata} from './HudOverlay';
import type {HudCardProps} from './HudOverlay';

const defaultProps: MainVideoProps = {
  format: '9:16',
};

const defaultHudProps: HudCardProps = {
  badge: 'THE SCALE',
  title: 'One teaspoon weighs six billion tons',
  statValue: 6000000000,
  statUnit: 'tons',
  icon: 'atom',
  accent: '#22d3ee',
  accent2: '#a78bfa',
  width: 1080,
  height: 1920,
};

export const RemotionRoot: React.FC = () => {
  return (
    <>
      <Composition
        id="MainVideo"
        component={MainVideo}
        durationInFrames={180}
        fps={30}
        width={1080}
        height={1920}
        defaultProps={defaultProps}
        calculateMetadata={calculateMainVideoMetadata}
      />
      {/* Transparent HUD still: `remotion still ... HudCard --omit-background` */}
      <Composition
        id="HudCard"
        component={HudOverlay}
        durationInFrames={1}
        fps={30}
        width={1080}
        height={1920}
        defaultProps={defaultHudProps}
        calculateMetadata={hudCardMetadata}
      />
    </>
  );
};

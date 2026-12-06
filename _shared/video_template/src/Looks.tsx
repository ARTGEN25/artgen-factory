import React from 'react';
import {AbsoluteFill} from 'remotion';

// A tiny inline SVG noise tile: deterministic, dependency-free film grain.
const GRAIN_SVG =
  '<svg xmlns="http://www.w3.org/2000/svg" width="180" height="180">' +
  '<filter id="g"><feTurbulence type="fractalNoise" baseFrequency="0.82" numOctaves="3" stitchTiles="stitch"/>' +
  '<feColorMatrix type="saturate" values="0"/></filter>' +
  '<rect width="180" height="180" filter="url(#g)" opacity="0.55"/></svg>';
const GRAIN_URL = 'url("data:image/svg+xml;utf8,' + encodeURIComponent(GRAIN_SVG) + '")';

/**
 * Film grain. Real footage is never perfectly clean; 5-8% grain is the single
 * cheapest way to stop a render looking "AI generated".
 *
 * The tile is deliberately static: an animated full-frame blend forces Chrome
 * to repaint the whole 1080x1920 layer every frame, which was one of the biggest
 * CPU costs during render.
 */
export const Grain: React.FC<{opacity?: number}> = ({opacity = 0.06}) => (
    <AbsoluteFill
      style={{
        backgroundImage: GRAIN_URL,
        opacity,
        mixBlendMode: 'overlay',
        pointerEvents: 'none',
      }}
    />
);

/**
 * Vignette. Keeps the eye in the middle of frame and hides flat backgrounds.
 */
export const Vignette: React.FC<{strength?: number}> = ({strength = 0.55}) => (
  <AbsoluteFill
    style={{
      background: `radial-gradient(ellipse at 50% 45%, rgba(0,0,0,0) 42%, rgba(0,0,0,${strength}) 100%)`,
      pointerEvents: 'none',
    }}
  />
);

/**
 * Subtle top/bottom falloff so captions and UI never sit on a bright edge.
 */
export const EdgeShade: React.FC<{height?: number}> = ({height = 220}) => (
  <AbsoluteFill style={{pointerEvents: 'none'}}>
    <div
      style={{
        position: 'absolute',
        left: 0,
        right: 0,
        bottom: 0,
        height,
        background: 'linear-gradient(to top, rgba(0,0,0,0.55), rgba(0,0,0,0))',
      }}
    />
  </AbsoluteFill>
);

/**
 * Hairline + corner marks: the small "pro edit" cues that read as craft.
 */
export const FrameMarks: React.FC<{color?: string; inset?: number}> = ({color = 'rgba(255,255,255,0.22)', inset = 36}) => (
  <AbsoluteFill style={{pointerEvents: 'none'}}>
    {(['topLeft', 'topRight', 'bottomLeft', 'bottomRight'] as const).map((corner) => {
      const top = corner.startsWith('top');
      const left = corner.endsWith('Left');
      return (
        <div
          key={corner}
          style={{
            position: 'absolute',
            top: top ? inset : undefined,
            bottom: top ? undefined : inset,
            left: left ? inset : undefined,
            right: left ? undefined : inset,
            width: 18,
            height: 18,
            borderTop: top ? `2px solid ${color}` : undefined,
            borderBottom: top ? undefined : `2px solid ${color}`,
            borderLeft: left ? `2px solid ${color}` : undefined,
            borderRight: left ? undefined : `2px solid ${color}`,
          }}
        />
      );
    })}
  </AbsoluteFill>
);

import React from 'react';
import {AbsoluteFill} from 'remotion';
import type {LucideIcon} from 'lucide-react';
import {
  Atom,
  Brain,
  Clock,
  Cpu,
  Flame,
  Globe,
  Layers,
  Rocket,
  Shield,
  Sparkles,
  Star,
  TrendingUp,
  Trophy,
  Zap,
} from 'lucide-react';

/**
 * HudOverlay.tsx
 *
 * A single compact glass HUD card that lives in the upper third of the frame.
 * It is rendered as a transparent PNG (`remotion still ... --omit-background`)
 * and composited over the FFmpeg master, so the fast path never needs a full
 * Remotion video render.
 *
 * Deliberately NOT a dark full-screen box: no background on the root, just a
 * small translucent pill/card over the footage.
 */

const ICONS: Record<string, LucideIcon> = {
  rocket: Rocket,
  star: Star,
  brain: Brain,
  cpu: Cpu,
  globe: Globe,
  zap: Zap,
  flame: Flame,
  trophy: Trophy,
  clock: Clock,
  sparkles: Sparkles,
  trending: TrendingUp,
  shield: Shield,
  atom: Atom,
  layers: Layers,
};

export type HudCardProps = {
  badge?: string;
  title?: string;
  statValue?: number | string;
  statUnit?: string;
  icon?: string;
  accent?: string;
  accent2?: string;
  /** Composition size; the still is rendered at the video's resolution. */
  width?: number;
  height?: number;
};

export const hudCardMetadata = ({
  props,
}: {
  props: HudCardProps;
}): {durationInFrames: number; fps: number; width: number; height: number} => ({
  durationInFrames: 1,
  fps: 30,
  width: Math.round(props.width ?? 1080),
  height: Math.round(props.height ?? 1920),
});

const formatStat = (value: number | string | undefined): string => {
  if (value === undefined || value === null || value === '') return '';
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) return '';
    if (Math.abs(value) >= 1000) {
      return value.toLocaleString('en-US', {maximumFractionDigits: 1});
    }
    return String(value);
  }
  return String(value).slice(0, 18);
};

export const HudOverlay: React.FC<HudCardProps> = ({
  badge,
  title,
  statValue,
  statUnit,
  icon,
  accent = '#22d3ee',
  accent2 = '#a78bfa',
  width = 1080,
  height = 1920,
}) => {
  const Icon = ICONS[(icon ?? '').trim().toLowerCase()] ?? Sparkles;
  const isPortrait = height >= width;
  const pad = isPortrait ? 64 : 72;
  const cardMax = isPortrait ? width - pad * 2 : Math.round(width * 0.62);
  const titleSize = isPortrait ? 46 : 40;
  const stat = formatStat(statValue);

  return (
    <AbsoluteFill style={{backgroundColor: 'transparent'}}>
      {/* Soft accent glow behind the card — a radial gradient, no blur filter. */}
      <div
        style={{
          position: 'absolute',
          top: isPortrait ? 40 : 20,
          left: pad - 40,
          width: cardMax + 80,
          height: 280,
          borderRadius: 200,
          background: `radial-gradient(ellipse at 30% 40%, ${accent}33, transparent 70%)`,
        }}
      />

      <div
        style={{
          position: 'absolute',
          top: isPortrait ? 108 : 44,
          left: pad,
          width: cardMax,
          display: 'flex',
          flexDirection: 'row',
          alignItems: 'center',
          gap: 22,
          padding: '22px 26px',
          borderRadius: 30,
          border: '1.5px solid rgba(255,255,255,0.34)',
          background:
            'linear-gradient(135deg, rgba(255,255,255,0.20) 0%, rgba(255,255,255,0.07) 60%, rgba(255,255,255,0.13) 100%)',
          boxShadow: '0 18px 48px rgba(0,0,0,0.38), inset 0 1px 0 rgba(255,255,255,0.35)',
        }}
      >
        <div
          style={{
            width: isPortrait ? 74 : 64,
            height: isPortrait ? 74 : 64,
            flex: '0 0 auto',
            borderRadius: 22,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            background: `linear-gradient(145deg, ${accent}, ${accent2})`,
            boxShadow: `0 10px 26px ${accent}55`,
          }}
        >
          <Icon
            size={isPortrait ? 40 : 34}
            color="#05070c"
            strokeWidth={2.4}
            aria-hidden
          />
        </div>

        <div style={{display: 'flex', flexDirection: 'column', gap: 8, minWidth: 0}}>
          {badge ? (
            <div
              style={{
                fontFamily: 'Inter, DejaVu Sans, Liberation Sans, sans-serif',
                fontSize: isPortrait ? 21 : 18,
                fontWeight: 700,
                letterSpacing: 3.2,
                textTransform: 'uppercase',
                color: accent,
                textShadow: `0 0 18px ${accent}88`,
              }}
            >
              {badge.slice(0, 22)}
            </div>
          ) : null}

          {title ? (
            <div
              style={{
                fontFamily: 'Inter, DejaVu Sans, Liberation Sans, sans-serif',
                fontSize: titleSize,
                lineHeight: 1.16,
                fontWeight: 800,
                color: '#ffffff',
                textShadow: '0 3px 14px rgba(0,0,0,0.55)',
              }}
            >
              {title.slice(0, 46)}
            </div>
          ) : null}

          {stat ? (
            <div style={{display: 'flex', alignItems: 'baseline', gap: 10}}>
              <span
                style={{
                  fontFamily: 'Inter, DejaVu Sans, Liberation Sans, sans-serif',
                  fontSize: isPortrait ? 62 : 52,
                  fontWeight: 900,
                  letterSpacing: -1.5,
                  color: '#ffffff',
                  textShadow: `0 0 26px ${accent}66`,
                }}
              >
                {stat}
              </span>
              {statUnit ? (
                <span
                  style={{
                    fontFamily: 'Inter, DejaVu Sans, Liberation Sans, sans-serif',
                    fontSize: isPortrait ? 28 : 24,
                    fontWeight: 700,
                    letterSpacing: 1.5,
                    textTransform: 'uppercase',
                    color: accent,
                  }}
                >
                  {statUnit.slice(0, 14)}
                </span>
              ) : null}
            </div>
          ) : null}
        </div>
      </div>
    </AbsoluteFill>
  );
};

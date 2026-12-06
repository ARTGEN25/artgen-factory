import React from 'react';
import type {Word} from './CaptionTrack';
import {
  AbsoluteFill,
  Audio,
  continueRender,
  delayRender,
  Img,
  interpolate,
  OffthreadVideo,
  spring,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';
import {CaptionTrack} from './CaptionTrack';
import {EdgeShade, Grain, Vignette} from './Looks';
import {enter, punch} from './motion';
import {
  AnimatedObject,
  hasAnimatedObject,
  hasIcon,
  NarratorCharacter,
  SceneIconBadge,
  useSpeaking,
} from './VisualElements';

export type VideoFormat = '9:16' | '16:9';

export type SceneMedia = {
  type: 'video' | 'image';
  /** Path under public/, e.g. "assets/shot-01.mp4". */
  src: string;
};

export type SceneBar = {
  label: string;
  value: number;
  highlight?: boolean;
};

/** Extra layouts are additive: the default stays the original text card. */
export type SceneLayout = 'card' | 'stat_counter' | 'versus_split' | 'bar_chart' | 'callout';

export type Scene = {
  text: string;
  highlight?: string[];
  kicker?: string;
  /** Optional real footage/still behind the text (Ken Burns drift). */
  media?: SceneMedia;
  /** Rich creator layout. Omitted means the classic card. */
  layout?: SceneLayout;
  /** stat_counter */
  stat_value?: number;
  stat_unit?: string;
  stat_label?: string;
  subtext?: string;
  /** versus_split */
  left_label?: string;
  left_value?: string;
  right_label?: string;
  right_value?: string;
  vs_badge?: string;
  /** bar_chart (up to four bars) */
  bars?: SceneBar[];
  /** callout */
  badge?: string;
  bullets?: string[];
  /** Large animated SVG object, e.g. "solar_planets" or "rocket". */
  visual?: string;
  /** Lucide icon key for a small badge, e.g. "rocket" or "brain". */
  icon?: string;
  /** Narrator bot visibility + expression for this scene. */
  character?: {enabled?: boolean; mood?: string};
  /** stock_media.py hint: ignored by the renderer. */
  broll_query?: string;
};

export type Storyboard = {
  title: string;
  hook: string;
  cta?: string;
  palette?: string[];
  scenes: Scene[];
};

export type MainVideoProps = {
  format?: VideoFormat;
  storyboard?: Storyboard | null;
  durationInFrames?: number | null;
};

export const DEFAULT_STORYBOARD: Storyboard = {
  title: 'Cloud coding wins',
  hook: 'Your laptop is the bottleneck.',
  cta: 'Build in the cloud.',
  palette: ['#070b18', '#12203c', '#22d3ee', '#a78bfa'],
  scenes: [
    {kicker: '01', text: 'Boots in seconds, not minutes', highlight: ['seconds']},
    {kicker: '02', text: '16 GB runners do the heavy work', highlight: ['16 GB']},
    {kicker: '03', text: 'Same repo, same tools, zero setup', highlight: ['zero setup']},
  ],
};

/**
 * Duration, size and fps all come from props/audio, so a 6s voice track and a
 * 40s one both render correctly without touching the composition.
 */
export const calculateMainVideoMetadata = async ({
  props,
}: {
  props: MainVideoProps;
}): Promise<{durationInFrames: number; fps: number; width: number; height: number}> => {
  const fps = 30;
  const isPortrait = (props.format ?? '9:16') !== '16:9';
  const width = isPortrait ? 1080 : 1920;
  const height = isPortrait ? 1920 : 1080;

  const fixed = props.durationInFrames;
  if (typeof fixed === 'number' && Number.isFinite(fixed) && fixed > 0) {
    return {durationInFrames: Math.round(fixed), fps, width, height};
  }

  let seconds = 0;
  try {
    const {getAudioDurationInSeconds} = await import('@remotion/media-utils');
    seconds = await getAudioDurationInSeconds(staticFile('voice.mp3'));
  } catch (err) {
    // fall through to words.json, then to a safe default
  }

  if (!Number.isFinite(seconds) || seconds <= 0) {
    try {
      const response = await fetch(staticFile('words.json'));
      const words = (await response.json()) as Word[];
      if (Array.isArray(words) && words.length > 0) {
        seconds = (words[words.length - 1].endMs + 500) / 1000;
      }
    } catch (err) {
      // keep the default
    }
  }

  if (!Number.isFinite(seconds) || seconds <= 0) {
    seconds = 6;
  }

  return {
    durationInFrames: Math.max(30, Math.ceil(seconds * fps) + 8),
    fps,
    width,
    height,
  };
};

const useStoryboard = (provided: Storyboard | null | undefined): Storyboard => {
  const [story, setStory] = React.useState<Storyboard | null>(provided ?? null);
  const [handle] = React.useState(() => delayRender('storyboard'));

  React.useEffect(() => {
    if (provided) {
      setStory(provided);
      continueRender(handle);
      return;
    }
    let alive = true;
    fetch(staticFile('storyboard.json'))
      .then((res) => (res.ok ? res.json() : Promise.reject(new Error('no storyboard'))))
      .then((data: Storyboard) => {
        if (alive) setStory(data && Array.isArray(data.scenes) && data.scenes.length > 0 ? data : DEFAULT_STORYBOARD);
      })
      .catch(() => {
        if (alive) setStory(DEFAULT_STORYBOARD);
      })
      .finally(() => continueRender(handle));
    return () => {
      alive = false;
    };
  }, [provided, handle]);

  return story ?? provided ?? DEFAULT_STORYBOARD;
};

const splitHighlighted = (text: string, highlight: string[] | undefined, accent: string) => {
  const needles = (highlight ?? []).map((h) => h.trim()).filter((h) => h.length > 0);
  if (needles.length === 0) {
    return <>{text}</>;
  }
  const pattern = new RegExp(`(${needles.map((n) => n.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})`, 'gi');
  const parts = text.split(pattern);
  return (
    <>
      {parts.map((part, index) => {
        const isHit = needles.some((n) => n.toLowerCase() === part.toLowerCase());
        return (
          <span key={`${part}-${index}`} style={isHit ? {color: accent} : undefined}>
            {part}
          </span>
        );
      })}
    </>
  );
};

/** Coerce storyboard JSON (numbers or numeric strings) without ever throwing. */
const asFinite = (value: unknown): number | null => {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value.replace(/[, ]/g, ''));
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
};

const textOf = (value: unknown): string => (typeof value === 'string' ? value.trim() : '');

const groupDigits = (value: number): string => {
  const rounded = Math.abs(value) >= 100 ? Math.round(value) : Math.round(value * 10) / 10;
  const [whole, decimal] = String(rounded).split('.');
  const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  return decimal ? `${grouped}.${decimal}` : grouped;
};

/**
 * Scene-level motion graphics: one large animated SVG object plus an optional
 * Lucide badge. Positioned clear of the caption zone and the text layouts, and
 * animated with springs only (no blur, no filters) so it stays cheap on CPU.
 */
const SceneVisualStage: React.FC<{
  scene: Scene;
  local: number;
  fps: number;
  isPortrait: boolean;
  width: number;
  accent: string;
  accent2: string;
}> = ({scene, local, fps, isPortrait, width, accent, accent2}) => {
  const visual = textOf(scene.visual);
  const icon = textOf(scene.icon);
  const showObject = hasAnimatedObject(visual);
  const showIcon = hasIcon(icon);
  if (!showObject && !showIcon) return null;

  const entry = spring({frame: local - 1, fps, config: {damping: 18, mass: 0.7, stiffness: 95}});
  const pop = Math.max(0, Math.min(1, entry));
  const floatY = Math.sin((local / fps) * 1.3) * (isPortrait ? 7 : 5);
  const objectSize = Math.round(width * (isPortrait ? 0.46 : 0.235));
  const iconSize = Math.round(width * (isPortrait ? 0.08 : 0.05));

  return (
    <div
      style={{
        position: 'absolute',
        display: 'flex',
        flexDirection: 'column',
        alignItems: 'center',
        gap: Math.round(width * 0.012),
        ...(isPortrait
          ? {top: Math.round(width * 0.055), left: 0, right: 0}
          : {top: '16%', right: Math.round(width * 0.03)}),
        opacity: pop,
        transform: `translateY(${(1 - pop) * (isPortrait ? 34 : 22) + floatY}px) scale(${0.86 + pop * 0.14})`,
        pointerEvents: 'none',
      }}
    >
      {showObject ? (
        <div style={{position: 'relative', display: 'flex', alignItems: 'center', justifyContent: 'center'}}>
          <div
            style={{
              position: 'absolute',
              width: objectSize * 1.2,
              height: objectSize * 0.94,
              borderRadius: '50%',
              background: `radial-gradient(circle, ${accent}1f 0%, ${accent2}0f 45%, transparent 70%)`,
            }}
          />
          <AnimatedObject visual={visual} size={objectSize} accent={accent} accent2={accent2} />
          {showIcon ? (
            <div style={{position: 'absolute', right: -iconSize * 0.18, top: -iconSize * 0.12}}>
              <SceneIconBadge icon={icon} size={iconSize} accent={accent} accent2={accent2} />
            </div>
          ) : null}
        </div>
      ) : (
        <SceneIconBadge
          icon={icon}
          size={Math.round(width * (isPortrait ? 0.15 : 0.08))}
          accent={accent}
          accent2={accent2}
        />
      )}
    </div>
  );
};

/** Corner explainer bot that blinks, bobs and lip-syncs to words.json. */
const NarratorBadge: React.FC<{
  mood?: string;
  speaking: boolean;
  isPortrait: boolean;
  width: number;
  accent: string;
  accent2: string;
}> = ({mood, speaking, isPortrait, width, accent, accent2}) => {
  const size = Math.round(width * (isPortrait ? 0.14 : 0.075));
  return (
    <div
      style={{
        position: 'absolute',
        left: Math.round(width * 0.04),
        top: Math.round(width * 0.035),
        display: 'flex',
        alignItems: 'center',
        gap: Math.round(width * 0.012),
        pointerEvents: 'none',
      }}
    >
      <div
        style={{
          position: 'relative',
          width: size,
          height: size,
          borderRadius: '50%',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          background: `radial-gradient(circle at 50% 35%, ${accent}26 0%, rgba(6,12,24,0.72) 68%, rgba(6,12,24,0.86) 100%)`,
          border: `2px solid ${accent}66`,
          boxShadow: `0 ${Math.round(size * 0.05)}px ${Math.round(size * 0.12)}px rgba(0,0,0,0.35)`,
          overflow: 'hidden',
        }}
      >
        <div style={{width: size * 0.92, display: 'flex', justifyContent: 'center'}}>
          <NarratorCharacter mood={mood} speaking={speaking} size={Math.round(size * 0.92)} accent={accent} accent2={accent2} />
        </div>
      </div>
    </div>
  );
};

type LayoutProps = {
  scene: Scene;
  local: number;
  fps: number;
  isPortrait: boolean;
  width: number;
  accent: string;
  accent2: string;
};

const StatCounter: React.FC<LayoutProps> = ({scene, local, fps, isPortrait, width, accent, accent2}) => {
  const target = asFinite(scene.stat_value);
  if (target === null) return null;
  const grow = spring({
    frame: local - 2,
    fps,
    config: {damping: 24, mass: 0.9, stiffness: 80},
  });
  const progress = Math.max(0, Math.min(1, grow));
  const shown = Math.max(0, Math.min(Math.abs(target), Math.abs(target) * progress));
  const unit = textOf(scene.stat_unit);
  const label = textOf(scene.stat_label) || scene.text;
  const subtext = textOf(scene.subtext);

  return (
    <AbsoluteFill
      style={{
        alignItems: isPortrait ? 'flex-start' : 'center',
        justifyContent: 'center',
        padding: width * 0.09,
        transform: `translateY(${(1 - progress) * 34}px)`,
      }}
    >
      <div
        style={{
          fontSize: Math.round(width * (isPortrait ? 0.032 : 0.022)),
          letterSpacing: Math.round(width * 0.006),
          color: accent,
          fontWeight: 700,
          textTransform: 'uppercase',
          marginBottom: width * 0.018,
        }}
      >
        {scene.kicker ?? 'BY THE NUMBERS'}
      </div>
      <div style={{display: 'flex', alignItems: 'baseline', gap: width * 0.02}}>
        <div
          style={{
            fontSize: Math.round(width * (isPortrait ? 0.21 : 0.125)),
            lineHeight: 0.95,
            fontWeight: 900,
            color: '#f8fbff',
            letterSpacing: -Math.round(width * 0.006),
            textShadow: `0 ${width * 0.006}px ${width * 0.018}px rgba(0,0,0,0.6)`,
          }}
        >
          {groupDigits(shown)}
        </div>
        {unit ? (
          <div
            style={{
              fontSize: Math.round(width * (isPortrait ? 0.062 : 0.04)),
              fontWeight: 800,
              color: accent2,
              paddingBottom: width * 0.012,
            }}
          >
            {unit}
          </div>
        ) : null}
      </div>
      <div
        style={{
          marginTop: width * 0.028,
          fontSize: Math.round(width * (isPortrait ? 0.056 : 0.036)),
          lineHeight: 1.12,
          fontWeight: 800,
          color: '#eaf4ff',
          maxWidth: width * 0.82,
          textShadow: `0 ${width * 0.004}px ${width * 0.014}px rgba(0,0,0,0.6)`,
        }}
      >
        {splitHighlighted(label, scene.highlight, accent2)}
      </div>
      {subtext ? (
        <div
          style={{
            marginTop: width * 0.016,
            fontSize: Math.round(width * (isPortrait ? 0.036 : 0.024)),
            lineHeight: 1.34,
            fontWeight: 500,
            color: 'rgba(234,244,255,0.72)',
            maxWidth: width * 0.8,
          }}
        >
          {subtext}
        </div>
      ) : null}
      <div
        style={{
          marginTop: width * 0.04,
          width: width * (isPortrait ? 0.7 : 0.46),
          height: Math.max(6, Math.round(width * 0.008)),
          borderRadius: 999,
          background: 'rgba(255,255,255,0.14)',
          overflow: 'hidden',
        }}
      >
        <div
          style={{
            width: `${progress * 100}%`,
            height: '100%',
            borderRadius: 999,
            background: `linear-gradient(90deg, ${accent2}, ${accent})`,
          }}
        />
      </div>
    </AbsoluteFill>
  );
};

const VersusSplit: React.FC<LayoutProps> = ({scene, local, fps, isPortrait, width, accent, accent2}) => {
  const leftValue = textOf(scene.left_value);
  const rightValue = textOf(scene.right_value);
  const leftLabel = textOf(scene.left_label) || 'This';
  const rightLabel = textOf(scene.right_label) || 'That';
  if (!leftValue && !rightValue && textOf(scene.left_label) === '' && textOf(scene.right_label) === '') return null;
  const badge = textOf(scene.vs_badge) || 'VS';
  const cardGap = width * (isPortrait ? 0.03 : 0.035);
  const cardRadius = width * 0.04;

  const card = (label: string, value: string, color: string, index: number) => {
    const pop = spring({
      frame: local - 2 - index * 4,
      fps,
      config: {damping: 18, mass: 0.7, stiffness: 130},
    });
    const clamped = Math.max(0, Math.min(1.08, pop));
    return (
      <div
        style={{
          flex: 1,
          minWidth: 0,
          padding: `${width * 0.045}px ${width * 0.035}px`,
          borderRadius: cardRadius,
          background: `linear-gradient(160deg, ${color}24, rgba(8,16,30,0.82))`,
          border: `${Math.max(2, Math.round(width * 0.003))}px solid ${color}66`,
          boxShadow: `0 ${width * 0.01}px ${width * 0.022}px rgba(0,0,0,0.4)`,
          transform: `scale(${0.86 + clamped * 0.14})`,
          opacity: Math.max(0, Math.min(1, pop)),
        }}
      >
        <div
          style={{
            fontSize: Math.round(width * (isPortrait ? 0.03 : 0.02)),
            letterSpacing: Math.round(width * 0.004),
            textTransform: 'uppercase',
            fontWeight: 700,
            color: color,
            marginBottom: width * 0.012,
          }}
        >
          {label}
        </div>
        <div
          style={{
            fontSize: Math.round(width * (isPortrait ? 0.082 : 0.052)),
            fontWeight: 900,
            lineHeight: 1.02,
            color: '#f8fbff',
            wordBreak: 'break-word',
          }}
        >
          {value}
        </div>
      </div>
    );
  };

  return (
    <AbsoluteFill
      style={{
        alignItems: 'center',
        justifyContent: 'center',
        padding: width * (isPortrait ? 0.08 : 0.07),
      }}
    >
      <div
        style={{
          display: 'flex',
          flexDirection: isPortrait ? 'column' : 'row',
          alignItems: 'stretch',
          justifyContent: 'center',
          width: '100%',
          gap: cardGap,
        }}
      >
        {card(leftLabel, leftValue || leftLabel, accent2, 0)}
        <div
          style={{
            alignSelf: 'center',
            padding: `${width * 0.014}px ${width * 0.024}px`,
            borderRadius: 999,
            background: `linear-gradient(90deg, ${accent}, ${accent2})`,
            color: '#05070c',
            fontWeight: 900,
            fontSize: Math.round(width * (isPortrait ? 0.034 : 0.022)),
            letterSpacing: Math.round(width * 0.003),
            boxShadow: `0 0 ${width * 0.02}px ${accent}66`,
            transform: `scale(${0.8 + Math.max(0, Math.min(1, punch(local - 14, fps))) * 0.2})`,
          }}
        >
          {badge}
        </div>
        {card(rightLabel, rightValue || rightLabel, accent, 1)}
      </div>
      <div
        style={{
          marginTop: width * 0.045,
          fontSize: Math.round(width * (isPortrait ? 0.044 : 0.028)),
          fontWeight: 700,
          lineHeight: 1.2,
          color: '#eaf4ff',
          textAlign: 'center',
          maxWidth: width * 0.86,
        }}
      >
        {splitHighlighted(scene.text, scene.highlight, accent)}
      </div>
    </AbsoluteFill>
  );
};

const BarChart: React.FC<LayoutProps> = ({scene, local, fps, isPortrait, width, accent, accent2}) => {
  const raw = Array.isArray(scene.bars) ? scene.bars : [];
  const bars = raw
    .map((bar) => {
      const value = asFinite(bar?.value as unknown);
      const label = textOf(bar?.label);
      return value === null || value < 0 || !label ? null : {label, value, highlight: bar?.highlight === true};
    })
    .filter((bar): bar is {label: string; value: number; highlight: boolean} => bar !== null)
    .slice(0, 4);
  if (bars.length < 2) return null;

  const max = Math.max(...bars.map((bar) => bar.value), 1);
  const chartWidth = width * (isPortrait ? 0.78 : 0.6);

  return (
    <AbsoluteFill
      style={{
        alignItems: isPortrait ? 'flex-start' : 'center',
        justifyContent: 'center',
        padding: width * 0.09,
      }}
    >
      <div
        style={{
          fontSize: Math.round(width * (isPortrait ? 0.032 : 0.022)),
          letterSpacing: Math.round(width * 0.005),
          color: accent,
          fontWeight: 700,
          textTransform: 'uppercase',
          marginBottom: width * 0.02,
        }}
      >
        {scene.kicker ?? 'SIZE COMPARISON'}
      </div>
      <div
        style={{
          fontSize: Math.round(width * (isPortrait ? 0.058 : 0.038)),
          fontWeight: 900,
          lineHeight: 1.08,
          color: '#f8fbff',
          marginBottom: width * 0.03,
          maxWidth: width * 0.86,
        }}
      >
        {splitHighlighted(scene.text, scene.highlight, accent2)}
      </div>
      <div style={{display: 'flex', flexDirection: 'column', gap: width * 0.022, width: chartWidth}}>
        {bars.map((bar, index) => {
          const grow = spring({
            frame: local - 4 - index * 3,
            fps,
            config: {damping: 20, mass: 0.8, stiffness: 90},
          });
          const ratio = Math.max(0, Math.min(1, grow)) * (bar.value / max);
          const color = bar.highlight ? accent : accent2;
          return (
            <div key={`${bar.label}-${index}`}>
              <div
                style={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'baseline',
                  marginBottom: width * 0.008,
                  fontSize: Math.round(width * (isPortrait ? 0.034 : 0.023)),
                  fontWeight: 700,
                  color: '#eaf4ff',
                }}
              >
                <span>{bar.label}</span>
                <span style={{color, fontWeight: 900}}>{groupDigits(bar.value)}</span>
              </div>
              <div
                style={{
                  width: '100%',
                  height: Math.round(width * (isPortrait ? 0.032 : 0.022)),
                  borderRadius: 999,
                  background: 'rgba(255,255,255,0.1)',
                  overflow: 'hidden',
                }}
              >
                <div
                  style={{
                    width: `${Math.max(0.01, ratio) * 100}%`,
                    height: '100%',
                    borderRadius: 999,
                    background: `linear-gradient(90deg, ${color}, ${accent})`,
                    boxShadow: `0 0 ${width * 0.008}px ${color}55`,
                  }}
                />
              </div>
            </div>
          );
        })}
      </div>
    </AbsoluteFill>
  );
};

const Callout: React.FC<LayoutProps> = ({scene, local, fps, isPortrait, width, accent, accent2}) => {
  const badge = textOf(scene.badge) || textOf(scene.kicker) || 'KEY POINT';
  const bullets = (Array.isArray(scene.bullets) ? scene.bullets : [])
    .map((bullet) => textOf(bullet))
    .filter((bullet) => bullet.length > 0)
    .slice(0, 3);
  const headlinePop = spring({
    frame: local - 2,
    fps,
    config: {damping: 17, mass: 0.66, stiffness: 130},
  });

  return (
    <AbsoluteFill
      style={{
        alignItems: isPortrait ? 'flex-start' : 'center',
        justifyContent: 'center',
        padding: width * 0.09,
      }}
    >
      <div
        style={{
          display: 'inline-block',
          padding: `${width * 0.012}px ${width * 0.026}px`,
          borderRadius: 999,
          background: accent,
          color: '#05070c',
          fontSize: Math.round(width * (isPortrait ? 0.03 : 0.02)),
          fontWeight: 900,
          letterSpacing: Math.round(width * 0.004),
          textTransform: 'uppercase',
          marginBottom: width * 0.024,
          transform: `scale(${0.82 + Math.max(0, Math.min(1, headlinePop)) * 0.18})`,
        }}
      >
        {badge}
      </div>
      <div
        style={{
          fontSize: Math.round(width * (isPortrait ? 0.072 : 0.046)),
          fontWeight: 900,
          lineHeight: 1.08,
          color: '#f8fbff',
          marginBottom: width * 0.035,
          maxWidth: width * 0.86,
          textShadow: `0 ${width * 0.004}px ${width * 0.014}px rgba(0,0,0,0.6)`,
          transform: `translateY(${(1 - Math.max(0, Math.min(1, headlinePop))) * 26}px)`,
        }}
      >
        {splitHighlighted(scene.text, scene.highlight, accent2)}
      </div>
      <div style={{display: 'flex', flexDirection: 'column', gap: width * 0.016}}>
        {bullets.map((bullet, index) => {
          const pop = spring({
            frame: local - 10 - index * 6,
            fps,
            config: {damping: 15, mass: 0.5, stiffness: 150},
          });
          return (
            <div
              key={`${bullet}-${index}`}
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: width * 0.018,
                padding: `${width * 0.016}px ${width * 0.024}px`,
                borderRadius: 999,
                background: 'rgba(10,22,40,0.78)',
                border: `${Math.max(2, Math.round(width * 0.0025))}px solid ${index % 2 === 0 ? accent2 : accent}66`,
                maxWidth: width * 0.84,
                opacity: Math.max(0, Math.min(1, pop)),
                transform: `translateX(${(1 - Math.max(0, Math.min(1, pop))) * -28}px)`,
              }}
            >
              <div
                style={{
                  width: Math.round(width * 0.014),
                  height: Math.round(width * 0.014),
                  borderRadius: '50%',
                  background: index % 2 === 0 ? accent2 : accent,
                  flexShrink: 0,
                }}
              />
              <div
                style={{
                  fontSize: Math.round(width * (isPortrait ? 0.036 : 0.024)),
                  fontWeight: 700,
                  lineHeight: 1.25,
                  color: '#eaf4ff',
                }}
              >
                {bullet}
              </div>
            </div>
          );
        })}
      </div>
    </AbsoluteFill>
  );
};

export const MainVideo: React.FC<MainVideoProps> = ({format, storyboard}) => {
  const frame = useCurrentFrame();
  const {fps, durationInFrames, width} = useVideoConfig();
  const story = useStoryboard(storyboard);
  const isPortrait = (format ?? '9:16') !== '16:9';

  const palette = story.palette && story.palette.length >= 3
    ? story.palette
    : DEFAULT_STORYBOARD.palette as string[];
  const [base, deep, accent, accent2] = [
    palette[0] ?? '#070b18',
    palette[1] ?? '#12203c',
    palette[2] ?? '#22d3ee',
    palette[3] ?? '#a78bfa',
  ];

  const scenes = story.scenes.slice(0, 6);
  const hookFrames = Math.max(24, Math.round(durationInFrames * 0.22));
  const outroFrames = Math.max(18, Math.round(durationInFrames * 0.16));
  const sceneFrames = Math.max(scenes.length, durationInFrames - hookFrames - outroFrames);
  const perScene = sceneFrames / Math.max(1, scenes.length);

  // Narrator: lip-syncs to the same words.json the captions use and takes its
  // expression from the scene that is currently on screen.
  const speaking = useSpeaking();
  const showNarrator = scenes.some((scene) => scene.character && scene.character.enabled !== false);
  const activeIndex = Math.min(
    scenes.length - 1,
    Math.max(0, Math.floor((frame - hookFrames) / Math.max(1, perScene))),
  );
  const narratorMood = scenes[activeIndex]?.character?.mood ?? 'explaining';

  const drift = interpolate(frame, [0, durationInFrames], [0, 140], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const gridShift = ((frame / fps) * 26) % 96;

  const hookSpring = punch(frame, fps);
  const hookOpacity = interpolate(frame, [0, 12, hookFrames - 8, hookFrames], [0, 1, 1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  const ctaStart = durationInFrames - outroFrames;
  const ctaSpring = enter(frame, fps, ctaStart, {damping: 15, mass: 0.6, stiffness: 90});
  const ctaOpacity = interpolate(frame, [ctaStart, ctaStart + 10], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  const titleSize = Math.round(width * (isPortrait ? 0.108 : 0.072));
  const sceneSize = Math.round(width * (isPortrait ? 0.082 : 0.058));
  const kickerSize = Math.round(width * (isPortrait ? 0.036 : 0.026));

  const float = (offset: number) => Math.sin((frame / fps) * 1.1 + offset) * 18;

  return (
    <AbsoluteFill style={{backgroundColor: base, fontFamily: 'Inter, "Helvetica Neue", Arial, sans-serif'}}>
      {/* animated gradient field */}
      <AbsoluteFill
        style={{
          background: `radial-gradient(120% 90% at ${18 + drift * 0.08}% ${12 + drift * 0.03}%, ${deep} 0%, ${base} 62%, #02040a 100%)`,
        }}
      />
      {/* moving grid: transform-composited (no per-frame mask/background paint) */}
      <AbsoluteFill style={{overflow: 'hidden'}}>
        <div
          style={{
            position: 'absolute',
            left: 0,
            right: 0,
            top: -96,
            height: 'calc(100% + 192px)',
            opacity: 0.16,
            backgroundImage: `linear-gradient(${accent}55 1px, transparent 1px), linear-gradient(90deg, ${accent}55 1px, transparent 1px)`,
            backgroundSize: '96px 96px',
            transform: `translateY(${gridShift}px)`,
          }}
        />
        <AbsoluteFill
          style={{
            background: 'radial-gradient(75% 60% at 50% 40%, rgba(2,4,10,0) 34%, rgba(2,4,10,0.72) 100%)',
          }}
        />
      </AbsoluteFill>
      {/* soft motion blobs: pure radial gradients, no filter blur (CPU win) */}
      <div
        style={{
          position: 'absolute',
          width: width * 0.62,
          height: width * 0.62,
          borderRadius: '50%',
          left: -width * 0.18,
          top: width * 0.1 + float(0),
          background: `radial-gradient(circle, ${accent}3d 0%, ${accent}14 46%, transparent 72%)`,
        }}
      />
      <div
        style={{
          position: 'absolute',
          width: width * 0.5,
          height: width * 0.5,
          borderRadius: '50%',
          right: -width * 0.14,
          bottom: width * 0.16 + float(2.1),
          background: `radial-gradient(circle, ${accent2}3d 0%, ${accent2}14 46%, transparent 72%)`,
        }}
      />

      {/* hook / title card */}
      <AbsoluteFill
        style={{
          alignItems: 'center',
          justifyContent: 'center',
          opacity: hookOpacity,
          padding: width * 0.09,
          transform: `scale(${0.9 + hookSpring * 0.1})`,
        }}
      >
        <div
          style={{
            fontSize: kickerSize,
            letterSpacing: kickerSize * 0.28,
            color: accent,
            textTransform: 'uppercase',
            marginBottom: width * 0.03,
            fontWeight: 700,
          }}
        >
          {story.title}
        </div>
        <div
          style={{
            fontSize: titleSize,
            lineHeight: 1.04,
            fontWeight: 800,
            color: '#f8fbff',
            textAlign: 'center',
            textShadow: `0 ${width * 0.006}px ${width * 0.02}px rgba(0,0,0,0.55)`,
            transform: `translateY(${(1 - hookSpring) * 40}px)`,
          }}
        >
          {splitHighlighted(story.hook, [story.title], accent)}
        </div>
        <div
          style={{
            marginTop: width * 0.04,
            width: width * 0.18,
            height: 6,
            borderRadius: 999,
            background: `linear-gradient(90deg, ${accent}, ${accent2})`,
            transform: `scaleX(${hookSpring})`,
          }}
        />
      </AbsoluteFill>

      {/* scenes */}
      {scenes.map((scene, index) => {
        const start = hookFrames + index * perScene;
        const local = frame - start;
        if (local < -2 || local > perScene + 14) return null;
        const enterValue = enter(local, fps, 0, {damping: 16, mass: 0.7, stiffness: 120});
        const exit = interpolate(local, [perScene - 10, perScene], [1, 0], {
          extrapolateLeft: 'clamp',
          extrapolateRight: 'clamp',
        });
        const media = scene.media;
        // Ken Burns: a slow push + lateral drift keeps stills alive without
        // the "slideshow" look. Clamped so the layer never snaps.
        const kenBurns = interpolate(local, [0, Math.max(1, perScene)], [0, 1], {
          extrapolateLeft: 'clamp',
          extrapolateRight: 'clamp',
        });
        const mediaScale = 1.05 + kenBurns * 0.09;
        const mediaShift = (isPortrait ? -2.5 : -3.5) + kenBurns * (isPortrait ? 5 : 7);

        const layout = scene.layout ?? 'card';
        // Rich layouts only take over when they have usable data; otherwise the
        // original card renders, so a sparse storyboard never leaves a blank frame.
        const rich =
          (layout === 'stat_counter' && asFinite(scene.stat_value) !== null) ||
          (layout === 'versus_split' &&
            (textOf(scene.left_value) !== '' || textOf(scene.right_value) !== '' ||
              textOf(scene.left_label) !== '' || textOf(scene.right_label) !== '')) ||
          (layout === 'bar_chart' &&
            Array.isArray(scene.bars) &&
            scene.bars.filter((bar) => asFinite(bar?.value as unknown) !== null).length >= 2) ||
          layout === 'callout';

        const layoutProps: LayoutProps = {scene, local, fps, isPortrait, width, accent, accent2};

        return (
          <AbsoluteFill
            key={`${scene.text}-${index}`}
            style={{opacity: enterValue * exit}}
          >
            {media ? (
              <AbsoluteFill style={{overflow: 'hidden'}}>
                {media.type === 'video' ? (
                  <OffthreadVideo
                    src={staticFile(media.src)}
                    muted
                    style={{
                      width: '100%',
                      height: '100%',
                      objectFit: 'cover',
                      transform: `scale(${mediaScale}) translateX(${mediaShift}%)`,
                    }}
                  />
                ) : (
                  <Img
                    src={staticFile(media.src)}
                    style={{
                      width: '100%',
                      height: '100%',
                      objectFit: 'cover',
                      transform: `scale(${mediaScale}) translateX(${mediaShift}%)`,
                    }}
                  />
                )}
                {/* Scrim so the existing text overlay stays legible on any frame. */}
                <AbsoluteFill
                  style={{
                    background:
                      'linear-gradient(180deg, rgba(2,4,10,0.18) 0%, rgba(2,4,10,0.38) 42%, rgba(2,4,10,0.84) 100%)',
                  }}
                />
              </AbsoluteFill>
            ) : null}

            <SceneVisualStage
              scene={scene}
              local={local}
              fps={fps}
              isPortrait={isPortrait}
              width={width}
              accent={accent}
              accent2={accent2}
            />

            {rich ? (
              <>
                {layout === 'stat_counter' ? <StatCounter {...layoutProps} /> : null}
                {layout === 'versus_split' ? <VersusSplit {...layoutProps} /> : null}
                {layout === 'bar_chart' ? <BarChart {...layoutProps} /> : null}
                {layout === 'callout' ? <Callout {...layoutProps} /> : null}
              </>
            ) : (
              <AbsoluteFill
                style={{
                  alignItems: isPortrait ? 'flex-start' : 'center',
                  justifyContent: 'center',
                  padding: width * 0.1,
                  transform: `translateY(${(1 - enterValue) * 60}px)`,
                }}
              >
                <div
                  style={{
                    fontSize: kickerSize,
                    color: accent,
                    fontWeight: 700,
                    letterSpacing: kickerSize * 0.2,
                    marginBottom: width * 0.02,
                  }}
                >
                  {scene.kicker ?? String(index + 1).padStart(2, '0')}
                </div>
                <div
                  style={{
                    fontSize: sceneSize,
                    fontWeight: 800,
                    lineHeight: 1.1,
                    color: '#f8fbff',
                    maxWidth: width * 0.86,
                    textShadow: `0 ${width * 0.004}px ${width * 0.014}px rgba(0,0,0,0.6)`,
                  }}
                >
                  {splitHighlighted(scene.text, scene.highlight, accent2)}
                </div>
                <div
                  style={{
                    marginTop: width * 0.045,
                    width: width * 0.22 * enterValue,
                    height: 5,
                    borderRadius: 999,
                    background: `linear-gradient(90deg, ${accent2}, ${accent})`,
                  }}
                />
              </AbsoluteFill>
            )}
          </AbsoluteFill>
        );
      })}

      {/* outro / cta */}
      <AbsoluteFill
        style={{
          alignItems: 'center',
          justifyContent: 'center',
          opacity: ctaOpacity,
          padding: width * 0.1,
          transform: `scale(${0.94 + ctaSpring * 0.06})`,
        }}
      >
        <div
          style={{
            fontSize: sceneSize * 1.06,
            fontWeight: 800,
            color: '#ffffff',
            textAlign: 'center',
            textShadow: `0 0 ${width * 0.02}px ${accent}66`,
          }}
        >
          {splitHighlighted(story.cta ?? story.title, [story.title], accent)}
        </div>
      </AbsoluteFill>

      {/* progress hairline */}
      <div
        style={{
          position: 'absolute',
          left: 0,
          bottom: 0,
          height: 6,
          width: `${interpolate(frame, [0, durationInFrames - 1], [0, 100], {
            extrapolateLeft: 'clamp',
            extrapolateRight: 'clamp',
          })}%`,
          background: `linear-gradient(90deg, ${accent}, ${accent2})`,
          opacity: 0.85,
        }}
      />

      {/* grade: vignette + edge falloff, then narrator, captions, grain on top */}
      <Vignette strength={0.6} />
      <EdgeShade height={width * 0.3} />
      {showNarrator ? (
        <NarratorBadge
          mood={narratorMood}
          speaking={speaking}
          isPortrait={isPortrait}
          width={width}
          accent={accent}
          accent2={accent2}
        />
      ) : null}
      <CaptionTrack accent={accent} isPortrait={isPortrait} />
      <Grain opacity={0.07} />
      <Audio src={staticFile('voice.mp3')} />
    </AbsoluteFill>
  );
};

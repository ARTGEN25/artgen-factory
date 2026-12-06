import React from 'react';
import {
  continueRender,
  delayRender,
  interpolate,
  random,
  spring,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';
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
 * VisualElements.tsx
 *
 * Pure SVG / CSS motion graphics. Everything here is GPU-cheap on purpose:
 * no CSS `filter: blur()`, no `backdrop-filter`, no canvas, no per-frame
 * rasterisation beyond ordinary SVG compositing. Glows are radial gradients.
 */

const clamp01 = (value: number) => Math.max(0, Math.min(1, value));

/** Deterministic id suffix so two scenes can coexist with unique gradients. */
const useSvgId = (): string => {
  const raw = React.useId();
  return React.useMemo(() => 've' + raw.replace(/[^a-zA-Z0-9]/g, ''), [raw]);
};

/** Live speech state from words.json, used by the narrator's mouth. */
export const useSpeaking = (): boolean => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const [words, setWords] = React.useState<Array<{startMs: number; endMs: number}>>([]);
  const [handle] = React.useState(() => delayRender('narrator-words'));

  React.useEffect(() => {
    let alive = true;
    fetch(staticFile('words.json'))
      .then((res) => (res.ok ? res.json() : Promise.reject(new Error('missing words.json'))))
      .then((data: Array<{startMs: number; endMs: number}>) => {
        if (alive && Array.isArray(data)) setWords(data);
      })
      .catch(() => {
        // No captions is fine: the mouth simply stays closed.
      })
      .finally(() => continueRender(handle));
    return () => {
      alive = false;
    };
  }, [handle]);

  if (words.length === 0) return false;
  const nowMs = (frame / fps) * 1000;
  return words.some((word) => nowMs >= word.startMs - 40 && nowMs <= word.endMs + 40);
};

/* ------------------------------------------------------------------------- */
/* Narrator character                                                        */
/* ------------------------------------------------------------------------- */

export type NarratorMood = 'shocked' | 'explaining' | 'celebrating' | 'thinking';

type NarratorProps = {
  mood?: string;
  speaking?: boolean;
  size?: number;
  accent?: string;
  accent2?: string;
};

const moodOf = (mood?: string): NarratorMood => {
  switch (mood) {
    case 'shocked':
    case 'celebrating':
    case 'thinking':
    case 'explaining':
      return mood;
    default:
      return 'explaining';
  }
};

/**
 * A friendly explainer bot. Blinks on a fixed cadence, opens its mouth while
 * a word is being spoken, and changes pose/expression with `mood`.
 */
export const NarratorCharacter: React.FC<NarratorProps> = ({
  mood,
  speaking = false,
  size = 150,
  accent = '#22d3ee',
  accent2 = '#a78bfa',
}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const id = useSvgId();
  const mode = moodOf(mood);

  // 4-frame blink every ~3.6s, safe for any fps >= 24.
  const blink = interpolate(frame % Math.round(fps * 3.6), [0, Math.max(2, fps * 3), Math.max(3, fps * 3.1), Math.max(4, fps * 3.25)], [1, 1, 0.12, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const wave = Math.sin((frame / fps) * 2.6);
  const bob = Math.sin((frame / fps) * 1.6) * 3;
  const mouth = speaking ? 0.4 + 0.6 * Math.abs(Math.sin(frame * 0.7)) : 0.12;
  const entry = spring({frame, fps, config: {damping: 16, mass: 0.6, stiffness: 110}});
  const pop = clamp01(entry);

  const eyeY = mode === 'shocked' ? 1.28 : mode === 'thinking' ? 0.55 : 1;
  const pupil = mode === 'shocked' ? 2.2 : 3.4;
  const armRight = mode === 'celebrating' ? -58 - wave * 8 : mode === 'explaining' ? 22 : mode === 'shocked' ? -34 : 6;
  const armLeft = mode === 'celebrating' ? 58 + wave * 8 : mode === 'thinking' ? 8 : -4;
  const sparkle = mode === 'celebrating';

  return (
    <svg
      width={size}
      height={size * 1.18}
      viewBox="0 0 140 165"
      style={{transform: `translateY(${bob}px) scale(${0.86 + pop * 0.14})`, transformOrigin: '50% 90%'}}
      aria-hidden
    >
      <defs>
        <linearGradient id={`${id}-body`} x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" stopColor={accent} />
          <stop offset="100%" stopColor={accent2} />
        </linearGradient>
        <radialGradient id={`${id}-visor`} cx="35%" cy="30%" r="80%">
          <stop offset="0%" stopColor="#16324f" />
          <stop offset="100%" stopColor="#060c18" />
        </radialGradient>
      </defs>

      {/* soft floor shadow: a flat ellipse, not a blur */}
      <ellipse cx="70" cy="156" rx="34" ry="6" fill="rgba(0,0,0,0.38)" />

      {/* antenna */}
      <line x1="70" y1="18" x2="70" y2="9" stroke={accent2} strokeWidth="3" strokeLinecap="round" />
      <circle
        cx="70"
        cy="7"
        r="4.5"
        fill={accent}
        opacity={0.72 + 0.28 * Math.abs(Math.sin((frame / fps) * 1.9))}
      />

      {/* body */}
      <rect x="38" y="104" width="64" height="42" rx="14" fill={`url(#${id}-body)`} />
      <rect x="52" y="114" width="36" height="22" rx="6" fill="rgba(5,10,20,0.35)" />
      <circle cx="60" cy="125" r="3" fill={accent} />
      <circle cx="70" cy="125" r="3" fill={accent2} />
      <circle cx="80" cy="125" r="3" fill={accent} />

      {/* arms: left rests, right waves or points */}
      <g transform={`rotate(${armLeft} 40 112)`}>
        <rect x="20" y="108" width="24" height="8" rx="4" fill={accent2} />
        <circle cx="20" cy="112" r="5" fill={accent2} />
      </g>
      <g transform={`rotate(${armRight} 100 112)`}>
        <rect x="96" y="108" width="26" height="8" rx="4" fill={accent} />
        <circle cx="122" cy="112" r="5" fill={accent} />
      </g>

      {/* head */}
      <circle cx="70" cy="62" r="40" fill={`url(#${id}-body)`} opacity="0.18" />
      <rect x="34" y="26" width="72" height="70" rx="24" fill={`url(#${id}-body)`} />
      <rect x="41" y="34" width="58" height="46" rx="17" fill={`url(#${id}-visor)`} stroke="rgba(255,255,255,0.14)" strokeWidth="1.4" />

      {/* eyes */}
      <g transform={`translate(0 ${(1 - eyeY) * 2}) scale(1 ${eyeY})`} style={{transformOrigin: '70px 54px'}}>
        <ellipse cx="57" cy="54" rx="9" ry="9" fill="#f8fbff" opacity={0.92 * blink + 0.08} />
        <ellipse cx="83" cy="54" rx="9" ry="9" fill="#f8fbff" opacity={0.92 * blink + 0.08} />
        <circle cx={58} cy="55" r={pupil} fill="#07101f" opacity={blink} />
        <circle cx={84} cy="55" r={pupil} fill="#07101f" opacity={blink} />
        <circle cx={59.4} cy="53.4" r={pupil * 0.38} fill={accent} opacity={blink} />
        <circle cx={85.4} cy="53.4" r={pupil * 0.38} fill={accent} opacity={blink} />
      </g>

      {/* brows / mood marks */}
      {mode === 'shocked' ? (
        <>
          <line x1="48" y1="42" x2="64" y2="38" stroke={accent2} strokeWidth="2.6" strokeLinecap="round" />
          <line x1="76" y1="38" x2="92" y2="42" stroke={accent2} strokeWidth="2.6" strokeLinecap="round" />
        </>
      ) : null}
      {mode === 'thinking' ? (
        <>
          <line x1="48" y1="44" x2="64" y2="44" stroke={accent2} strokeWidth="2.4" strokeLinecap="round" />
          <line x1="76" y1="44" x2="92" y2="42" stroke={accent2} strokeWidth="2.4" strokeLinecap="round" />
          <circle cx="104" cy="30" r="3.4" fill={accent} opacity="0.8" />
          <circle cx="112" cy="22" r="4.4" fill={accent2} opacity="0.75" />
          <circle cx="121" cy="12" r="5.4" fill={accent} opacity="0.7" />
        </>
      ) : null}

      {/* mouth: pulses with the spoken word */}
      {mode === 'shocked' ? (
        <ellipse cx="70" cy="70" rx="6" ry="7.4" fill="#ff8fa3" />
      ) : mode === 'celebrating' ? (
        <path d="M58 68 Q70 80 82 68" fill="#0b1526" stroke="#f8fbff" strokeWidth="2.6" strokeLinecap="round" fillOpacity="0.35" />
      ) : (
        <ellipse
          cx="70"
          cy="70"
          rx={speaking ? 5.6 : 4.6}
          ry={2 + mouth * 5.6}
          fill="#ff8fa3"
          opacity={speaking ? 0.95 : 0.8}
        />
      )}

      {/* celebration sparkles */}
      {sparkle ? (
        <g fill={accent}>
          <path d="M18 46 l2.4 5.6 5.6 2.4 -5.6 2.4 -2.4 5.6 -2.4 -5.6 -5.6 -2.4 5.6 -2.4z" opacity={0.65 + 0.35 * Math.abs(wave)} />
          <path d="M120 74 l1.8 4.2 4.2 1.8 -4.2 1.8 -1.8 4.2 -1.8 -4.2 -4.2 -1.8 4.2 -1.8z" opacity={0.55 + 0.4 * Math.abs(wave)} />
        </g>
      ) : null}
    </svg>
  );
};

/* ------------------------------------------------------------------------- */
/* Large animated objects                                                    */
/* ------------------------------------------------------------------------- */

type ObjectProps = {
  visual?: string;
  size?: number;
  accent: string;
  accent2: string;
};

const PlanetEarth: React.FC<{cx: number; cy: number; r: number; id: string; drift: number}> = ({cx, cy, r, id, drift}) => (
  <g transform={`translate(${cx} ${cy})`}>
    <circle r={r} fill={`url(#${id}-earth)`} />
    <g transform={`rotate(${drift})`} clipPath={`url(#${id}-clip)`}>
      <path d="M-16 -8 q7 -7 14 -2 q6 4 2 10 q-5 5 -11 1 q-6 -4 -5 -9z" fill="#39c98a" opacity="0.9" />
      <path d="M-2 6 q8 -3 13 3 q3 5 -3 8 q-8 2 -12 -4 q-2 -4 2 -7z" fill="#39c98a" opacity="0.85" />
      <path d="M6 -15 q5 -2 8 2 q2 4 -3 5 q-6 1 -5 -7z" fill="#39c98a" opacity="0.8" />
    </g>
    <circle r={r} fill="none" stroke="rgba(255,255,255,0.25)" strokeWidth={1.2} />
  </g>
);

const SolarPlanets: React.FC<{accent: string; accent2: string}> = ({accent, accent2}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const id = useSvgId();
  const t = frame / fps;
  return (
    <svg viewBox="0 0 220 200" width="100%" height="100%" aria-hidden>
      <defs>
        <radialGradient id={`${id}-sun`} cx="42%" cy="38%" r="66%">
          <stop offset="0%" stopColor="#fff6c9" />
          <stop offset="45%" stopColor="#ffc247" />
          <stop offset="100%" stopColor="#ff7a2f" />
        </radialGradient>
        <linearGradient id={`${id}-jup`} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#f3d7b4" />
          <stop offset="35%" stopColor="#d9a06a" />
          <stop offset="70%" stopColor="#f0c89b" />
          <stop offset="100%" stopColor="#b87a4d" />
        </linearGradient>
        <radialGradient id={`${id}-earth`} cx="35%" cy="30%" r="75%">
          <stop offset="0%" stopColor="#5fc9ff" />
          <stop offset="65%" stopColor="#1f7fd6" />
          <stop offset="100%" stopColor="#0b3f78" />
        </radialGradient>
        <clipPath id={`${id}-clip`}>
          <circle r="22" />
        </clipPath>
        <clipPath id={`${id}-jclip`}>
          <ellipse cx="126" cy="92" rx="34" ry="30" />
        </clipPath>
      </defs>

      {/* orbit paths */}
      <ellipse cx="112" cy="104" rx="96" ry="58" fill="none" stroke={accent} strokeOpacity="0.22" strokeDasharray="4 7" />
      <ellipse cx="112" cy="104" rx="72" ry="40" fill="none" stroke={accent2} strokeOpacity="0.18" strokeDasharray="3 6" />

      {/* sun with pulsing rays */}
      <g transform={`translate(52 110) rotate(${t * 14})`}>
        {Array.from({length: 12}).map((_, index) => {
          const angle = (index / 12) * Math.PI * 2;
          const pulse = 1 + Math.sin(t * 2 + index) * 0.08;
          return (
            <line
              key={index}
              x1={Math.cos(angle) * 38}
              y1={Math.sin(angle) * 38}
              x2={Math.cos(angle) * 48 * pulse}
              y2={Math.sin(angle) * 48 * pulse}
              stroke="#ffcf5e"
              strokeWidth="3"
              strokeLinecap="round"
              opacity="0.75"
            />
          );
        })}
      </g>
      <circle cx="52" cy="110" r="36" fill={`url(#${id}-sun)`} />
      <circle cx="42" cy="100" r="12" fill="#fff6c9" opacity="0.5" />

      {/* Jupiter, banded and slowly spinning */}
      <g transform="translate(126 92)">
        <ellipse rx="34" ry="30" fill={`url(#${id}-jup)`} />
        <g clipPath={`url(#${id}-jclip)`} opacity="0.85">
          <rect x="90" y="70" width="72" height="5" fill="#a76a43" opacity="0.65" />
          <rect x="90" y="82" width="72" height="4" fill="#f7e2c8" opacity="0.55" />
          <rect x="90" y="94" width="72" height="6" fill="#a76a43" opacity="0.6" />
          <rect x="90" y="108" width="72" height="4" fill="#f7e2c8" opacity="0.45" />
        </g>
        <ellipse cx="10" cy="6" rx="7" ry="4" fill="#c14e3d" opacity="0.85" />
      </g>

      {/* Earth on a tilted orbit */}
      <g transform={`translate(${174 + Math.sin(t * 0.7) * 3} ${150 + Math.cos(t * 0.9) * 2})`}>
        <PlanetEarth cx={0} cy={0} r={20} id={id} drift={t * 12} />
      </g>
    </svg>
  );
};

const EarthGlobe: React.FC<{accent: string; accent2: string}> = ({accent, accent2}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const id = useSvgId();
  const t = frame / fps;
  return (
    <svg viewBox="0 0 200 200" width="100%" height="100%" aria-hidden>
      <defs>
        <radialGradient id={`${id}-earth`} cx="34%" cy="30%" r="72%">
          <stop offset="0%" stopColor="#67d3ff" />
          <stop offset="62%" stopColor="#1f7fd6" />
          <stop offset="100%" stopColor="#082f5c" />
        </radialGradient>
        <clipPath id={`${id}-clip`}>
          <circle cx="100" cy="100" r="58" />
        </clipPath>
      </defs>
      <g transform={`rotate(${-18 + t * 6} 100 100)`}>
        <ellipse cx="100" cy="100" rx="86" ry="34" fill="none" stroke={accent} strokeWidth="2.4" strokeOpacity="0.55" strokeDasharray="6 8" />
      </g>
      <circle cx="100" cy="100" r="58" fill={`url(#${id}-earth)`} />
      <g clipPath={`url(#${id}-clip)`} transform={`translate(100 100)`}>
        <g transform={`rotate(${t * 9})`}>
          <path d="M-44 -22 q16 -18 34 -6 q12 8 4 20 q-12 12 -26 6 q-14 -6 -12 -20z" fill="#3ecf8e" opacity="0.95" />
          <path d="M-6 20 q16 -10 30 0 q10 8 2 20 q-14 12 -28 2 q-10 -10 -4 -22z" fill="#35b97f" opacity="0.9" />
          <path d="M16 -46 q12 -4 18 6 q4 10 -8 12 q-14 0 -10 -18z" fill="#3ecf8e" opacity="0.85" />
          <path d="M-52 22 q10 -6 16 4 q4 10 -8 12 q-12 0 -8 -16z" fill="#2fa673" opacity="0.8" />
        </g>
      </g>
      <circle cx="100" cy="100" r="58" fill="none" stroke="rgba(255,255,255,0.28)" strokeWidth="1.6" />
      <circle cx="100" cy="100" r="66" fill="none" stroke={accent2} strokeWidth="1.4" strokeOpacity="0.35" strokeDasharray="2 6" />
      {Array.from({length: 5}).map((_, index) => {
        const angle = t * 0.5 + (index / 5) * Math.PI * 2;
        return (
          <circle
            key={index}
            cx={100 + Math.cos(angle) * 86}
            cy={100 + Math.sin(angle) * 34}
            r={2.4}
            fill={index % 2 === 0 ? accent : accent2}
            opacity="0.9"
          />
        );
      })}
    </svg>
  );
};

const RocketObject: React.FC<{accent: string; accent2: string}> = ({accent, accent2}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const t = frame / fps;
  const id = useSvgId();
  const flicker = 0.55 + 0.45 * random('flame-' + Math.floor(frame / 2));
  return (
    <svg viewBox="0 0 200 200" width="100%" height="100%" aria-hidden>
      <defs>
        <linearGradient id={`${id}-body`} x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" stopColor="#f8fbff" />
          <stop offset="55%" stopColor="#c9d6e6" />
          <stop offset="100%" stopColor="#8fa3bb" />
        </linearGradient>
        <linearGradient id={`${id}-flame`} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#fff3b0" />
          <stop offset="55%" stopColor="#ffb020" />
          <stop offset="100%" stopColor="#ff5a2f" stopOpacity="0" />
        </linearGradient>
      </defs>

      {/* deterministic starfield */}
      {Array.from({length: 22}).map((_, index) => {
        const x = 8 + random('star-x-' + index) * 184;
        const y = 8 + random('star-y-' + index) * 184;
        const twinkle = 0.35 + 0.65 * Math.abs(Math.sin(t * 2 + index));
        return <circle key={index} cx={x} cy={y} r={index % 4 === 0 ? 1.8 : 1.2} fill="#eaf4ff" opacity={twinkle * 0.8} />;
      })}

      <g transform={`translate(100 ${104 + Math.sin(t * 1.8) * 6}) rotate(${Math.sin(t * 1.1) * 4})`}>
        {/* exhaust */}
        <path
          d={`M-12 34 q12 ${26 * flicker} 24 0 q-12 ${10 * flicker} -24 0z`}
          fill={`url(#${id}-flame)`}
        />
        {/* fins */}
        <path d="M-16 22 l-18 24 18 -4z" fill={accent} />
        <path d="M16 22 l18 24 -18 -4z" fill={accent2} />
        {/* body */}
        <path d="M0 -52 q22 26 22 62 q0 22 -22 26 q-22 -4 -22 -26 q0 -36 22 -62z" fill={`url(#${id}-body)`} />
        <path d="M0 -52 q10 12 16 30 q-16 10 -32 0 q6 -18 16 -30z" fill={accent} opacity="0.85" />
        {/* window */}
        <circle cx="0" cy="-6" r="12" fill="#0b1a2e" stroke={accent2} strokeWidth="3" />
        <circle cx="-3.5" cy="-9" r="3.4" fill="#7fe6ff" opacity="0.9" />
        {/* seams */}
        <line x1="-20" y1="16" x2="20" y2="16" stroke="rgba(9,16,28,0.35)" strokeWidth="2" />
        <line x1="-22" y1="26" x2="22" y2="26" stroke="rgba(9,16,28,0.25)" strokeWidth="2" />
      </g>
    </svg>
  );
};

const BrainAi: React.FC<{accent: string; accent2: string}> = ({accent, accent2}) => {
  const frame = useCurrentFrame();
  const nodes = React.useMemo(
    () => Array.from({length: 9}).map((_, index) => {
      const angle = (index / 9) * Math.PI * 2;
      return {
        x: 100 + Math.cos(angle) * (44 + random('rad-' + index) * 14),
        y: 100 + Math.sin(angle) * (40 + random('rady-' + index) * 12),
      };
    }),
    [],
  );
  return (
    <svg viewBox="0 0 200 200" width="100%" height="100%" aria-hidden>
      {/* brain silhouette */}
      <path
        d="M100 34 q-40 -8 -54 26 q-12 30 12 50 q6 22 30 26 q18 3 28 -10 q16 12 30 2 q22 -14 18 -42 q14 -22 2 -38 q-16 -20 -38 -8 q-12 -8 -28 -6z"
        fill="rgba(90,169,255,0.1)"
        stroke={accent}
        strokeOpacity="0.4"
        strokeWidth="2"
      />
      {/* wiring */}
      {nodes.map((node, index) => {
        const next = nodes[(index + 3) % nodes.length];
        const pulse = 0.35 + 0.65 * Math.abs(Math.sin(frame * 0.08 + index));
        return (
          <line
            key={`l-${index}`}
            x1={node.x}
            y1={node.y}
            x2={next.x}
            y2={next.y}
            stroke={index % 2 === 0 ? accent : accent2}
            strokeWidth={1.4 + pulse * 1.4}
            strokeOpacity={0.3 + pulse * 0.5}
          />
        );
      })}
      {nodes.map((node, index) => {
        const pulse = 0.6 + 0.4 * Math.sin(frame * 0.11 + index * 1.7);
        return (
          <g key={`n-${index}`}>
            <circle cx={node.x} cy={node.y} r={7 + pulse * 2} fill={index % 2 === 0 ? accent : accent2} opacity="0.22" />
            <circle cx={node.x} cy={node.y} r={4.2} fill={index % 2 === 0 ? accent : accent2} />
          </g>
        );
      })}
      <circle cx="100" cy="100" r="9" fill={accent2} opacity="0.9" />
      <circle cx="100" cy="100" r="15" fill="none" stroke={accent2} strokeOpacity="0.4" strokeWidth="1.6" />
    </svg>
  );
};

const ScaleBalance: React.FC<{accent: string; accent2: string}> = ({accent, accent2}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const tilt = Math.sin((frame / fps) * 1.4) * 7;
  return (
    <svg viewBox="0 0 200 200" width="100%" height="100%" aria-hidden>
      <rect x="96" y="70" width="8" height="86" rx="4" fill="#8fa3bb" />
      <rect x="62" y="156" width="76" height="10" rx="5" fill="#55677d" />
      <g transform={`rotate(${tilt} 100 78)`}>
        <rect x="24" y="74" width="152" height="7" rx="3.5" fill={accent} />
        <circle cx="100" cy="78" r="7" fill={accent2} />
        {/* left pan */}
        <line x1="32" y1="80" x2="32" y2="104" stroke="#c9d6e6" strokeWidth="2" />
        <path d="M12 104 q20 20 40 0z" fill={accent2} opacity="0.85" />
        <circle cx="32" cy="100" r="6" fill="#eaf4ff" opacity="0.9" />
        {/* right pan */}
        <line x1="168" y1="80" x2="168" y2="104" stroke="#c9d6e6" strokeWidth="2" />
        <path d="M148 104 q20 20 40 0z" fill={accent} opacity="0.85" />
        <rect x="160" y="92" width="16" height="10" rx="2" fill="#f5b942" />
      </g>
    </svg>
  );
};

const TrophyObject: React.FC<{accent: string; accent2: string}> = ({accent, accent2}) => {
  const frame = useCurrentFrame();
  const shine = (frame % 90) / 90;
  return (
    <svg viewBox="0 0 200 200" width="100%" height="100%" aria-hidden>
      <defs>
        <linearGradient id="trophy-grad" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" stopColor="#ffe9a3" />
          <stop offset="55%" stopColor="#f5b942" />
          <stop offset="100%" stopColor="#c07c1c" />
        </linearGradient>
      </defs>
      <path d="M62 42 h76 v26 q0 37 -38 44 q-38 -7 -38 -44z" fill="url(#trophy-grad)" />
      <path d="M62 48 q-26 0 -26 22 q0 20 22 24" fill="none" stroke="#f5b942" strokeWidth="8" strokeLinecap="round" />
      <path d="M138 48 q26 0 26 22 q0 20 -22 24" fill="none" stroke="#f5b942" strokeWidth="8" strokeLinecap="round" />
      <rect x="92" y="112" width="16" height="26" fill="#d9952e" />
      <rect x="72" y="138" width="56" height="12" rx="4" fill="#b8781c" />
      <rect x="62" y="150" width="76" height="10" rx="5" fill="#8d5a13" />
      <path d="M100 58 l5 12 13 1 -10 9 3 13 -11 -7 -11 7 3 -13 -10 -9 13 -1z" fill="#fff6cf" opacity="0.95" />
      <rect x="58" y="40" width="14" height="60" fill="#ffffff" opacity={0.25 * (1 - Math.abs(shine - 0.5) * 2)} transform={`rotate(18 65 70)`} />
    </svg>
  );
};

const CpuChip: React.FC<{accent: string; accent2: string}> = ({accent, accent2}) => {
  const frame = useCurrentFrame();
  const pulse = 0.5 + 0.5 * Math.abs(Math.sin(frame * 0.09));
  return (
    <svg viewBox="0 0 200 200" width="100%" height="100%" aria-hidden>
      <rect x="54" y="54" width="92" height="92" rx="14" fill="#0d1a2b" stroke={accent} strokeWidth="2.4" />
      <rect x="66" y="66" width="68" height="68" rx="8" fill="rgba(56,232,255,0.08)" stroke={accent2} strokeWidth="1.4" />
      {Array.from({length: 4}).map((_, row) => (
        Array.from({length: 4}).map((__, col) => (
          <circle
            key={`${row}-${col}`}
            cx={76 + col * 16}
            cy={76 + row * 16}
            r={2.6}
            fill={(row + col) % 3 === 0 ? accent2 : accent}
            opacity={0.35 + pulse * 0.6}
          />
        ))
      ))}
      {Array.from({length: 7}).map((_, index) => {
        const offset = 60 + index * 12;
        return (
          <g key={index} stroke="#8fa3bb" strokeWidth="4" strokeLinecap="round">
            <line x1={offset} y1="44" x2={offset} y2="54" />
            <line x1={offset} y1="146" x2={offset} y2="156" />
            <line x1="44" y1={offset} x2="54" y2={offset} />
            <line x1="146" y1={offset} x2="156" y2={offset} />
          </g>
        );
      })}
      <rect x="88" y="88" width="24" height="24" rx="4" fill={accent} opacity={0.18 + pulse * 0.35} />
    </svg>
  );
};

const ClockTime: React.FC<{accent: string; accent2: string}> = ({accent, accent2}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const t = frame / fps;
  return (
    <svg viewBox="0 0 200 200" width="100%" height="100%" aria-hidden>
      <circle cx="100" cy="100" r="72" fill="rgba(10,22,40,0.55)" stroke={accent} strokeWidth="4" />
      <circle cx="100" cy="100" r="62" fill="none" stroke={accent2} strokeOpacity="0.35" strokeWidth="1.4" strokeDasharray="3 7" />
      {Array.from({length: 12}).map((_, index) => {
        const angle = (index / 12) * Math.PI * 2;
        const inner = index % 3 === 0 ? 50 : 56;
        return (
          <line
            key={index}
            x1={100 + Math.cos(angle) * inner}
            y1={100 + Math.sin(angle) * inner}
            x2={100 + Math.cos(angle) * 62}
            y2={100 + Math.sin(angle) * 62}
            stroke="#eaf4ff"
            strokeOpacity="0.8"
            strokeWidth={index % 3 === 0 ? 3 : 1.6}
            strokeLinecap="round"
          />
        );
      })}
      <line x1="100" y1="100" x2={100 + Math.cos(t * 0.35) * 32} y2={100 + Math.sin(t * 0.35) * 32} stroke="#f8fbff" strokeWidth="5" strokeLinecap="round" />
      <line x1="100" y1="100" x2={100 + Math.cos(t * 1.6) * 44} y2={100 + Math.sin(t * 1.6) * 44} stroke={accent} strokeWidth="3" strokeLinecap="round" />
      <circle cx="100" cy="100" r="6" fill={accent2} />
    </svg>
  );
};

const OBJECTS: Record<string, React.ComponentType<{accent: string; accent2: string}>> = {
  solar_planets: SolarPlanets,
  earth_globe: EarthGlobe,
  rocket: RocketObject,
  brain_ai: BrainAi,
  scale_balance: ScaleBalance,
  trophy: TrophyObject,
  cpu_chip: CpuChip,
  clock_time: ClockTime,
};

/** Multi-layer animated object selected by the storyboard `visual` key. */
export const ANIMATED_OBJECTS = ['solar_planets', 'earth_globe', 'rocket', 'brain_ai', 'scale_balance', 'trophy', 'cpu_chip', 'clock_time'] as const;

export const hasAnimatedObject = (visual?: string): boolean => {
  const key = (visual ?? '').trim().toLowerCase();
  return Object.prototype.hasOwnProperty.call(OBJECTS, key);
};

export const AnimatedObject: React.FC<ObjectProps> = ({visual, size = 340, accent, accent2}) => {
  const key = (visual ?? '').trim().toLowerCase();
  const Component = OBJECTS[key];
  if (!Component) return null;
  return (
    <div style={{width: size, height: size * 0.82, maxWidth: '100%'}}>
      <Component accent={accent} accent2={accent2} />
    </div>
  );
};

/* ------------------------------------------------------------------------- */
/* Icon badge                                                                */
/* ------------------------------------------------------------------------- */

type IconProps = {
  icon?: string;
  size?: number;
  accent?: string;
  accent2?: string;
};

type IconCmp = LucideIcon;

const ICONS: Record<string, IconCmp> = {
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

export const hasIcon = (icon?: string): boolean => {
  const key = (icon ?? '').trim().toLowerCase();
  return Object.prototype.hasOwnProperty.call(ICONS, key);
};

/** Small gradient badge with a lucide icon and a safe fallback. */
export const SceneIconBadge: React.FC<IconProps> = ({
  icon,
  size = 88,
  accent = '#22d3ee',
  accent2 = '#a78bfa',
}) => {
  const key = (icon ?? '').trim().toLowerCase();
  const Icon = ICONS[key] ?? Sparkles;
  const radius = Math.round(size * 0.3);
  return (
    <div
      style={{
        width: size,
        height: size,
        borderRadius: radius,
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        background: `linear-gradient(145deg, ${accent}, ${accent2})`,
        border: `${Math.max(2, Math.round(size * 0.03))}px solid rgba(255,255,255,0.28)`,
        boxShadow: `0 ${Math.round(size * 0.08)}px ${Math.round(size * 0.22)}px rgba(0,0,0,0.35)`,
      }}
    >
      <Icon size={Math.round(size * 0.58)} color="#05070c" strokeWidth={2.4} aria-hidden />
    </div>
  );
};

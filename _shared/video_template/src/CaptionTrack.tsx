import React from 'react';
import {
  AbsoluteFill,
  continueRender,
  delayRender,
  interpolate,
  spring,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';

export type Word = {word: string; startMs: number; endMs: number};

type Chunk = {words: Word[]; startMs: number; endMs: number};

const MAX_WORDS_PER_CHUNK = 4;
const CHUNK_GAP_MS = 360;
const TRAIL_MS = 220;

const buildChunks = (words: Word[]): Chunk[] => {
  const chunks: Chunk[] = [];
  let current: Word[] = [];

  const flush = () => {
    if (current.length === 0) return;
    chunks.push({
      words: current,
      startMs: current[0].startMs,
      endMs: current[current.length - 1].endMs,
    });
    current = [];
  };

  words.forEach((word) => {
    const previous = current[current.length - 1];
    const tooMany = current.length >= MAX_WORDS_PER_CHUNK;
    const bigGap = previous ? word.startMs - previous.endMs > CHUNK_GAP_MS : false;
    if (tooMany || bigGap) flush();
    current.push(word);
  });
  flush();
  return chunks;
};

const useWords = (): Word[] => {
  const [words, setWords] = React.useState<Word[]>([]);
  const [handle] = React.useState(() => delayRender('words.json'));

  React.useEffect(() => {
    let alive = true;
    fetch(staticFile('words.json'))
      .then((res) => (res.ok ? res.json() : Promise.reject(new Error('missing words.json'))))
      .then((data: Word[]) => {
        if (alive && Array.isArray(data)) setWords(data);
      })
      .catch(() => {
        // Captions are optional: a missing words.json must not kill the render.
      })
      .finally(() => continueRender(handle));
    return () => {
      alive = false;
    };
  }, [handle]);

  return words;
};

type CaptionTrackProps = {
  accent?: string;
  isPortrait?: boolean;
};

export const CaptionTrack: React.FC<CaptionTrackProps> = ({accent = '#22d3ee', isPortrait = true}) => {
  const frame = useCurrentFrame();
  const {fps, width, height} = useVideoConfig();
  const words = useWords();

  if (words.length === 0) return null;

  const nowMs = (frame / fps) * 1000;
  const chunks = buildChunks(words);
  const activeIndex = chunks.findIndex(
    (chunk) => nowMs >= chunk.startMs - 120 && nowMs <= chunk.endMs + TRAIL_MS,
  );

  if (activeIndex < 0) return null;
  const chunk = chunks[activeIndex];

  const font = Math.round(width * (isPortrait ? 0.052 : 0.034));
  const appear = spring({frame: frame - Math.round((chunk.startMs / 1000) * fps), fps, config: {damping: 18, mass: 0.5}});

  return (
    <AbsoluteFill
      style={{
        justifyContent: 'flex-end',
        alignItems: 'center',
        paddingBottom: height * (isPortrait ? 0.13 : 0.08),
        paddingLeft: width * 0.06,
        paddingRight: width * 0.06,
      }}
    >
      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          justifyContent: 'center',
          alignItems: 'baseline',
          gap: `${font * 0.34}px`,
          padding: `${font * 0.42}px ${font * 0.66}px`,
          borderRadius: font * 0.7,
          background: 'rgba(2, 6, 18, 0.72)',
          border: '1px solid rgba(255, 255, 255, 0.14)',
          boxShadow: `0 ${font * 0.14}px ${font * 0.5}px rgba(0,0,0,0.45)`,
          opacity: interpolate(appear, [0, 1], [0, 1], {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'}),
          transform: `translateY(${(1 - appear) * font * 0.5}px)`,
          maxWidth: width * 0.9,
        }}
      >
        {chunk.words.map((word, index) => {
          const spoken = nowMs >= word.endMs;
          const active = !spoken && nowMs >= word.startMs;
          const pop = active
            ? spring({
                frame: frame - Math.round((word.startMs / 1000) * fps),
                fps,
                config: {damping: 12, mass: 0.35, stiffness: 200},
              })
            : 0;
          const color = active ? accent : spoken ? '#ffffff' : 'rgba(255,255,255,0.42)';
          return (
            <span
              key={`${word.word}-${index}`}
              style={{
                fontSize: font,
                fontWeight: 800,
                lineHeight: 1.16,
                color,
                display: 'inline-block',
                textShadow: active ? `0 0 ${font * 0.5}px ${accent}77` : '0 2px 10px rgba(0,0,0,0.6)',
                transform: `scale(${active ? 1 + pop * 0.07 : 1})`,
                transition: 'none',
              }}
            >
              {word.word}
            </span>
          );
        })}
      </div>
    </AbsoluteFill>
  );
};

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
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';
import {CaptionTrack} from './CaptionTrack';
import {EdgeShade, Grain, Vignette} from './Looks';
import {enter, punch} from './motion';

export type VideoFormat = '9:16' | '16:9';

export type SceneMedia = {
  type: 'video' | 'image';
  /** Path under public/, e.g. "assets/shot-01.mp4". */
  src: string;
};

export type Scene = {
  text: string;
  highlight?: string[];
  kicker?: string;
  /** Optional real footage/still behind the text (Ken Burns drift). */
  media?: SceneMedia;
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
      {/* moving grid */}
      <AbsoluteFill
        style={{
          opacity: 0.18,
          backgroundImage: `linear-gradient(${accent}55 1px, transparent 1px), linear-gradient(90deg, ${accent}55 1px, transparent 1px)`,
          backgroundSize: '96px 96px',
          backgroundPosition: `0px ${gridShift}px`,
          maskImage: 'radial-gradient(75% 60% at 50% 40%, #000 40%, transparent 100%)',
          WebkitMaskImage: 'radial-gradient(75% 60% at 50% 40%, #000 40%, transparent 100%)',
        }}
      />
      {/* soft motion blobs */}
      <div
        style={{
          position: 'absolute',
          width: width * 0.55,
          height: width * 0.55,
          borderRadius: '50%',
          left: -width * 0.16,
          top: width * 0.12 + float(0),
          background: `radial-gradient(circle, ${accent}55 0%, transparent 70%)`,
          filter: 'blur(6px)',
        }}
      />
      <div
        style={{
          position: 'absolute',
          width: width * 0.42,
          height: width * 0.42,
          borderRadius: '50%',
          right: -width * 0.1,
          bottom: width * 0.18 + float(2.1),
          background: `radial-gradient(circle, ${accent2}55 0%, transparent 70%)`,
          filter: 'blur(6px)',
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
            textShadow: `0 ${width * 0.006}px ${width * 0.05}px rgba(0,0,0,0.55)`,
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
                  textShadow: `0 ${width * 0.005}px ${width * 0.04}px rgba(0,0,0,0.6)`,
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
            textShadow: `0 0 ${width * 0.06}px ${accent}66`,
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

      {/* grade: vignette + edge falloff, then captions, then grain on top */}
      <Vignette strength={0.6} />
      <EdgeShade height={width * 0.3} />
      <CaptionTrack accent={accent} isPortrait={isPortrait} />
      <Grain opacity={0.07} />
      <Audio src={staticFile('voice.mp3')} />
    </AbsoluteFill>
  );
};

import {spring} from 'remotion';

/**
 * Standard entrance curve for this project.
 *
 * `delay` is in frames and is measured from the caller's own start frame, so a
 * scene at frame 90 calls `enter(frame - 90, fps)` or passes delay explicitly.
 */
export const enter = (
  frame: number,
  fps: number,
  delay = 0,
  options: {damping?: number; mass?: number; stiffness?: number} = {},
): number => {
  const {damping = 18, mass = 0.62, stiffness = 120} = options;
  return spring({frame: frame - delay, fps, config: {damping, mass, stiffness}});
};

/** Snappier curve for hero text that must land fast (hook, CTA). */
export const punch = (frame: number, fps: number, delay = 0): number =>
  spring({frame: frame - delay, fps, config: {damping: 12, mass: 0.4, stiffness: 210}});

/** Soft curve for background/parallax drift - no bounce at all. */
export const drift = (frame: number, fps: number, delay = 0): number =>
  spring({frame: frame - delay, fps, config: {damping: 200, mass: 1, stiffness: 18}});

/** 2-4 frames of stagger is what separates a designed list from a dump. */
export const stagger = (index: number, step = 3): number => index * step;

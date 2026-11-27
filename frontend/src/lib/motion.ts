export type MotionState = Readonly<{ position: number; velocity: number }>;

type MotionOptions = {
  duration?: number;
  bounce?: number;
  restDistance?: number;
  restSpeed?: number;
  onRest?: (state: MotionState) => void;
};

export function createMotion(
  initial: number,
  render: (state: MotionState) => void,
  {
    duration = 0.5,
    bounce = 0.16,
    restDistance = 0.01,
    restSpeed = 0.05,
    onRest,
  }: MotionOptions = {},
) {
  const frequency = (2 * Math.PI) / duration;
  const omega =
    Number.isFinite(frequency) && frequency > 0 ? frequency : 4 * Math.PI;
  const zeta =
    1 - Math.min(0.9, Math.max(0, Number.isFinite(bounce) ? bounce : 0.16));
  const maxStep = Math.min(1 / 120, 0.25 / omega);
  const reduced = globalThis.matchMedia?.("(prefers-reduced-motion: reduce)");
  const state = { position: initial, velocity: 0 };
  let target = initial;
  let frame: number | undefined;
  let previous = 0;
  let sampleTime: number | undefined;
  let inertia: { deceleration: number; min: number; max: number } | undefined;

  function pause() {
    if (frame !== undefined) cancelAnimationFrame(frame);
    frame = undefined;
  }

  function settle(position: number) {
    pause();
    state.position = position;
    state.velocity = 0;
    render(state);
    onRest?.(state);
  }

  function tick(timestamp: number) {
    frame = undefined;
    // Ignore time spent suspended. Subdivide the remaining elapsed seconds
    // so semi-implicit Euler stays stable at high angular frequencies.
    const elapsed = Math.min(
      0.1,
      maxStep * 24,
      Math.max(0, timestamp / 1000 - previous),
    );
    previous = timestamp / 1000;
    if (reduced?.matches) {
      settle(inertia ? state.position : target);
      return;
    }
    if (inertia) {
      const { deceleration, min, max } = inertia;
      const velocity = state.velocity * Math.exp(-deceleration * elapsed);
      const position =
        state.position + (state.velocity - velocity) / deceleration;
      state.position = Math.max(min, Math.min(max, position));
      state.velocity = velocity;
      if (position !== state.position || Math.abs(velocity) <= restSpeed) {
        settle(state.position);
        return;
      }
    } else {
      const steps = Math.ceil(elapsed / maxStep);
      const dt = steps ? elapsed / steps : 0;
      for (let step = 0; step < steps; step++) {
        const acceleration =
          -2 * zeta * omega * state.velocity -
          omega * omega * (state.position - target);
        state.velocity += acceleration * dt;
        state.position += state.velocity * dt;
      }
      if (
        Math.abs(state.position - target) <= restDistance &&
        Math.abs(state.velocity) <= restSpeed
      ) {
        settle(target);
        return;
      }
    }
    frame = requestAnimationFrame(tick);
    render(state);
  }

  function start() {
    if (frame !== undefined) return;
    previous = performance.now() / 1000;
    frame = requestAnimationFrame(tick);
  }

  function springTo(position: number) {
    sampleTime = undefined;
    inertia = undefined;
    target = position;
    if (reduced?.matches || (state.position === target && state.velocity === 0))
      settle(target);
    else start();
  }

  function beginDrag(time: number) {
    pause();
    sampleTime = time;
  }

  function dragTo(position: number, time: number) {
    const elapsed = time - (sampleTime ?? time);
    if (elapsed > 0) {
      const weight = 1 - Math.exp(-elapsed / 0.035);
      const instantaneous = (position - state.position) / elapsed;
      state.velocity += weight * (instantaneous - state.velocity);
      sampleTime = time;
    }
    state.position = position;
    render(state);
  }

  function endDrag(time: number) {
    // A pointer held still before release has less residual velocity.
    if (sampleTime !== undefined)
      state.velocity *= Math.exp(-Math.max(0, time - sampleTime) / 0.05);
    sampleTime = undefined;
  }

  function coast({ deceleration = 7, min = -Infinity, max = Infinity } = {}) {
    inertia = { deceleration: deceleration > 0 ? deceleration : 7, min, max };
    sampleTime = undefined;
    if (reduced?.matches || Math.abs(state.velocity) <= restSpeed) {
      settle(Math.max(min, Math.min(max, state.position)));
    } else start();
  }

  return {
    state: state as MotionState,
    springTo,
    pause,
    beginDrag,
    dragTo,
    endDrag,
    coast,
  };
}

import { createMotion } from "./motion";

export function installInteractionMotion() {
  const motions = new WeakMap<HTMLElement, ReturnType<typeof createMotion>>();
  const listeners = new AbortController();
  const options = { signal: listeners.signal, capture: true };
  let pressed: HTMLElement | undefined;
  let hovered: HTMLElement | undefined;
  let pointer: number | undefined;
  let pressStart: number | undefined;

  function move(
    el: HTMLElement,
    property: string,
    initial: number,
    target: number,
    unit = "",
  ) {
    let motion = motions.get(el);
    if (!motion) {
      el.style.setProperty(property, initial + unit);
      motion = createMotion(
        initial,
        ({ position }) => {
          if (!el.isConnected) {
            motion?.pause();
            return;
          }
          if (property === "--button-scale" && position === 1) {
            el.style.removeProperty(property);
          } else el.style.setProperty(property, position + unit);
        },
        { duration: 0.32, restDistance: 0.0003, restSpeed: 0.003 },
      );
      motions.set(el, motion);
    }
    motion.springTo(target);
    return motion;
  }

  function control(event: Event) {
    return event.target instanceof Element
      ? event.target.closest<HTMLElement>(
          "button, a[href], summary, [data-spring-press]",
        )
      : null;
  }

  function disabled(el: HTMLElement) {
    return (
      el.matches(":disabled, [aria-disabled='true']") || !!el.closest("[inert]")
    );
  }

  function update(el?: HTMLElement) {
    if (!el) return;
    const scale = disabled(el)
      ? 1
      : el === pressed
        ? 0.975
        : el === hovered
          ? 1.04
          : 1;
    return move(el, "--button-scale", 1, scale);
  }

  function release(completeTap = false) {
    const el = pressed;
    const motion = el && motions.get(el);
    const quickTap =
      completeTap &&
      motion &&
      motion.state.position === pressStart &&
      motion.state.velocity === 0;
    pressed = undefined;
    pointer = undefined;
    pressStart = undefined;
    if (quickTap) {
      // An input that begins and ends between paints still gets a press frame.
      requestAnimationFrame(() => {
        if (!listeners.signal.aborted && el?.isConnected) update(el);
      });
    } else update(el);
  }

  function press(el: HTMLElement, pointerId?: number) {
    release();
    pressed = el;
    pointer = pointerId;
    pressStart = update(el)?.state.position;
  }

  document.addEventListener(
    "pointerdown",
    (event) => {
      const el = control(event);
      if (
        !el ||
        disabled(el) ||
        event.button !== 0 ||
        event.isPrimary === false
      )
        return;
      press(el, event.pointerId);
    },
    options,
  );
  for (const type of ["pointerup", "pointercancel"] as const) {
    document.addEventListener(
      type,
      (event) => {
        if (pointer === event.pointerId) release(type === "pointerup");
      },
      options,
    );
  }
  document.addEventListener(
    "pointerover",
    (event) => {
      const el = control(event);
      if (
        event.pointerType === "touch" ||
        !el?.classList.contains("send") ||
        hovered === el
      )
        return;
      hovered = el;
      update(el);
    },
    options,
  );
  document.addEventListener(
    "pointerout",
    (event) => {
      const el = hovered;
      if (
        !el ||
        control(event) !== el ||
        (event.relatedTarget instanceof Node &&
          el.contains(event.relatedTarget))
      )
        return;
      hovered = undefined;
      update(el);
    },
    options,
  );
  document.addEventListener(
    "keydown",
    (event) => {
      const el = control(event);
      if (
        !el ||
        disabled(el) ||
        event.repeat ||
        (event.key !== "Enter" && (event.key !== " " || el.matches("a")))
      )
        return;
      press(el);
    },
    options,
  );
  document.addEventListener(
    "keyup",
    (event) => {
      if (pointer === undefined && (event.key === " " || event.key === "Enter"))
        release(true);
    },
    options,
  );
  document.addEventListener(
    "focusout",
    (event) => {
      if (pressed && control(event) === pressed && pointer === undefined)
        release();
    },
    options,
  );
  window.addEventListener(
    "blur",
    () => {
      const el = hovered;
      hovered = undefined;
      release();
      update(el);
    },
    options,
  );
  document.addEventListener(
    "toggle",
    ({ target }) => {
      if (
        target instanceof HTMLDetailsElement &&
        target.classList.contains("plain-details")
      ) {
        move(
          target,
          "--disclosure-angle",
          target.open ? 0 : 90,
          target.open ? 90 : 0,
          "deg",
        );
      }
    },
    options,
  );

  return () => listeners.abort();
}

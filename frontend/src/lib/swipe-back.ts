import type { Router } from "vue-router";

const EDGE = 28;
const DISTANCE = 72;
const SLOP = 40;

function overHorizontalScroller(target: EventTarget | null) {
  let el = target instanceof Element ? target : null;
  while (el && el !== document.body) {
    if (el.hasAttribute("data-no-swipe-back")) return true;
    const style = getComputedStyle(el);
    if (
      (style.overflowX === "auto" || style.overflowX === "scroll") &&
      el.scrollWidth > el.clientWidth + 4
    )
      return true;
    el = el.parentElement;
  }
  return false;
}

/** Left-edge swipe to go back. Returns a cleanup function. */
export function installSwipeBack(router: Router) {
  if (
    typeof window === "undefined" ||
    !window.matchMedia?.("(pointer: coarse)").matches
  )
    return () => {};

  let start: { x: number; y: number } | null = null;
  let cancelled = false;

  const onStart = (event: TouchEvent) => {
    if (event.touches.length !== 1) return;
    const touch = event.touches[0];
    if (touch.clientX > EDGE || overHorizontalScroller(event.target)) {
      cancelled = true;
      return;
    }
    start = { x: touch.clientX, y: touch.clientY };
    cancelled = false;
  };

  const onMove = (event: TouchEvent) => {
    if (!start || cancelled || event.touches.length !== 1) return;
    if (Math.abs(event.touches[0].clientY - start.y) > SLOP) cancelled = true;
  };

  const onEnd = (event: TouchEvent) => {
    if (!start || cancelled) {
      start = null;
      return;
    }
    const touch = event.changedTouches[0];
    const dx = touch.clientX - start.x;
    const dy = Math.abs(touch.clientY - start.y);
    start = null;
    if (dx < DISTANCE || dy > SLOP) return;
    // Do not swipe the user out of the app when there is no previous route.
    if (router.options.history.state.back) router.back();
  };

  document.addEventListener("touchstart", onStart, { passive: true });
  document.addEventListener("touchmove", onMove, { passive: true });
  document.addEventListener("touchend", onEnd, { passive: true });

  return () => {
    document.removeEventListener("touchstart", onStart);
    document.removeEventListener("touchmove", onMove);
    document.removeEventListener("touchend", onEnd);
  };
}

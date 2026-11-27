// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import type { Router } from "vue-router";
import { installSwipeBack } from "../src/lib/swipe-back";

function routerWithHistory(back: unknown) {
  return {
    options: { history: { state: { back } } },
    back: vi.fn(),
  } as unknown as Router;
}

function touch(
  type: string,
  points: { x: number; y: number }[],
  target: EventTarget = document.body,
) {
  const event = new Event(type, { bubbles: true });
  const list = points.map((p) => ({ clientX: p.x, clientY: p.y }));
  Object.defineProperty(event, "touches", { value: list });
  Object.defineProperty(event, "changedTouches", { value: list });
  target.dispatchEvent(event);
}

afterEach(() => {
  document.body.innerHTML = "";
});

it("does nothing on pointer-fine devices", () => {
  vi.stubGlobal("matchMedia", () => ({
    matches: false,
    addEventListener: vi.fn(),
  }));
  const router = routerWithHistory("/chat");
  const stop = installSwipeBack(router);
  touch("touchstart", [{ x: 10, y: 200 }]);
  touch("touchend", [{ x: 180, y: 200 }]);
  expect(router.back).not.toHaveBeenCalled();
  stop();
});

it("goes back only for a left-edge horizontal swipe with history", () => {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query.includes("pointer: coarse"),
    addEventListener: vi.fn(),
  }));
  const router = routerWithHistory("/chat");
  const stop = installSwipeBack(router);

  touch("touchstart", [{ x: 12, y: 300 }]);
  touch("touchmove", [{ x: 60, y: 306 }]);
  touch("touchend", [{ x: 150, y: 308 }]);
  expect(router.back).toHaveBeenCalledOnce();

  touch("touchstart", [{ x: 140, y: 300 }]);
  touch("touchend", [{ x: 300, y: 300 }]);
  expect(router.back).toHaveBeenCalledOnce();

  touch("touchstart", [{ x: 12, y: 300 }]);
  touch("touchend", [{ x: 150, y: 380 }]);
  expect(router.back).toHaveBeenCalledOnce();
  stop();
});

it("skips horizontal scrollers and releases listeners on cleanup", () => {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query.includes("pointer: coarse"),
    addEventListener: vi.fn(),
  }));
  const scroller = document.createElement("div");
  scroller.setAttribute("data-no-swipe-back", "");
  document.body.appendChild(scroller);
  const router = routerWithHistory("/chat");
  const stop = installSwipeBack(router);

  touch("touchstart", [{ x: 10, y: 200 }], scroller);
  touch("touchend", [{ x: 150, y: 200 }], scroller);
  expect(router.back).not.toHaveBeenCalled();

  stop();
  touch("touchstart", [{ x: 10, y: 200 }]);
  touch("touchend", [{ x: 150, y: 200 }]);
  expect(router.back).not.toHaveBeenCalled();
});

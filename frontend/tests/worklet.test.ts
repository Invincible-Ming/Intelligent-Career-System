import { readFileSync } from "node:fs";
import vm from "node:vm";
import { expect, it } from "vitest";

function recorder(rate = 16000) {
  const events: any[] = [];
  let Processor: any;
  vm.runInNewContext(
    readFileSync(
      new URL("../public/audio-processor.worklet.js", import.meta.url),
      "utf8",
    ),
    {
      AudioWorkletProcessor: class {
        port = {
          postMessage(value: any, transfer: Transferable[] = []) {
            // Real transfer semantics are essential: the old bug disappears if a
            // test merely copies the frame and leaves its buffer attached.
            events.push(structuredClone(value, { transfer }));
          },
        };
      },
      sampleRate: rate,
      Float32Array,
      Math,
      registerProcessor(_name: string, constructor: any) {
        Processor = constructor;
      },
    },
  );
  const processor = new Processor();
  function feed(seconds: number, value: number) {
    for (let i = 0; i < Math.ceil((rate * seconds) / 128); i++)
      processor.process([[new Float32Array(128).fill(value)]]);
  }
  return { processor, events, feed };
}
it.each([16000, 48000])(
  "auto-stops after 1.8s silence following speech at %i Hz",
  (rate) => {
    const r = recorder(rate);
    r.feed(1, 0.1);
    r.feed(1, 0);
    expect(r.events.some((e) => e.type === "silence")).toBe(false);
    r.feed(1.2, 0);
    expect(r.events.filter((e) => e.type === "silence")).toHaveLength(1);
    expect(r.processor._quiet).toBeGreaterThanOrEqual(1.8);
    expect(r.processor._quiet).toBeLessThan(1.8 + 4096 / rate + 0.01);
    expect(r.events.find((e) => e.type === "frame").samples.length).toBe(4096);
    r.feed(3, 0);
    expect(r.events.filter((e) => e.type === "silence")).toHaveLength(1);
  },
);
it("waits for speech but keeps the 120s hard limit", () => {
  const r = recorder();
  r.feed(4, 0);
  expect(r.processor._done).toBe(false);
  r.feed(117, 0.1);
  expect(r.events.filter((e) => e.type === "silence")).toHaveLength(1);
  expect(r.processor._samples / 16000).toBeGreaterThanOrEqual(120);
});

// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { flushPromises } from "@vue/test-utils";
import {
  Capture,
  Speaker,
  preWarmAudio,
  takeWarmedSpeaker,
  discardWarmedAudio,
} from "../src/lib/audio";
import { stretchSpeech } from "../src/lib/speech-tempo";

function audioBuffer(channels: number, length: number, sampleRate: number) {
  const data = Array.from({ length: channels }, () => new Float32Array(length));
  return {
    length,
    sampleRate,
    duration: length / sampleRate,
    numberOfChannels: channels,
    getChannelData: (channel: number) => data[channel],
  } as AudioBuffer;
}

afterEach(() => {
  takeWarmedSpeaker().close();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});
it("releases a microphone grant arriving after the recording was cancelled", async () => {
  let grant!: (stream: MediaStream) => void;
  const stop = vi.fn();
  vi.stubGlobal("navigator", {
    mediaDevices: {
      getUserMedia: () =>
        new Promise<MediaStream>((resolve) => (grant = resolve)),
    },
  });
  const capture = new Capture();
  const pending = capture.start(
    () => {},
    () => {},
  );
  const assertion = expect(pending).rejects.toMatchObject({
    name: "AbortError",
  });
  capture.cancel();
  grant({ getTracks: () => [{ stop }] } as unknown as MediaStream);
  await assertion;
  expect(stop).toHaveBeenCalledTimes(1);
});
it("does not start speech synthesis after leaving while audio unlock was pending", async () => {
  let unlock!: () => void;
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  vi.stubGlobal(
    "AudioContext",
    class {
      resume() {
        return new Promise<void>((resolve) => (unlock = resolve));
      }
      close() {
        return Promise.resolve();
      }
    },
  );
  const speaker = new Speaker();
  const pending = speaker.speak(
    "/api/interview-sessions/test/speech",
    "题目",
    () => {},
  );
  speaker.close();
  unlock();
  expect(await pending).toBe(false);
  expect(fetch).not.toHaveBeenCalled();
});

function contexts() {
  const items: any[] = [];
  vi.stubGlobal(
    "AudioContext",
    class {
      state = "running";
      resume = vi.fn(async () => {});
      close = vi.fn(async () => {
        this.state = "closed";
      });
      constructor() {
        items.push(this);
      }
    },
  );
  return items;
}
it("hands off the exact unlocked speaker without creating a temporary audio context", async () => {
  const items = contexts(),
    owner = Symbol();
  await preWarmAudio(owner);
  expect(items).toHaveLength(1);
  const speaker = takeWarmedSpeaker();
  expect(speaker.context).toBe(items[0]);
  await speaker.unlock();
  expect(items).toHaveLength(1);
  discardWarmedAudio(owner);
  expect(items[0].state).toBe("running"); // The room now owns it.
  speaker.close();
  expect(items[0].close).toHaveBeenCalledTimes(1);
});
it("closes abandoned prewarming after 30 seconds", async () => {
  vi.useFakeTimers();
  const items = contexts();
  await preWarmAudio();
  await vi.advanceTimersByTimeAsync(30000);
  expect(items[0].state).toBe("closed");
  expect(takeWarmedSpeaker().context).toBeUndefined();
});
it("an old entry cannot discard a speaker reserved by a newer entry", async () => {
  const items = contexts(),
    old = Symbol(),
    latest = Symbol();
  await preWarmAudio(old);
  await preWarmAudio(latest);
  discardWarmedAudio(old);
  expect(items).toHaveLength(1);
  expect(items[0].state).toBe("running");
  discardWarmedAudio(latest);
  expect(items[0].state).toBe("closed");
});
it("late unlock completion cannot resurrect discarded audio", async () => {
  let release!: () => void;
  const items = contexts();
  const original = (globalThis as any).AudioContext;
  vi.stubGlobal(
    "AudioContext",
    class extends original {
      resume = vi.fn(() => new Promise<void>((r) => (release = r)));
    },
  );
  const owner = Symbol(),
    pending = preWarmAudio(owner);
  discardWarmedAudio(owner);
  release();
  await pending;
  expect(items[0].state).toBe("closed");
  expect(takeWarmedSpeaker().context).toBeUndefined();
});
it("bounds a blocked autoplay unlock so navigation cannot wait forever", async () => {
  vi.useFakeTimers();
  const items = contexts(),
    original = (globalThis as any).AudioContext;
  vi.stubGlobal(
    "AudioContext",
    class extends original {
      resume = vi.fn(() => new Promise<void>(() => {}));
    },
  );
  const pending = preWarmAudio();
  await vi.advanceTimersByTimeAsync(3000);
  await pending;
  expect(items[0].state).toBe("closed");
  expect(takeWarmedSpeaker().context).toBeUndefined();
});

it.each([0.85, 1.15, 1.5])("changes duration at %sx while preserving pitch and chunk endpoints", (rate) => {
  const sampleRate = 24000;
  const source = audioBuffer(1, sampleRate, sampleRate);
  const input = source.getChannelData(0);
  const pitch = 220;
  for (let i = 0; i < input.length; i++) {
    input[i] = Math.sin(2 * Math.PI * pitch * i / sampleRate);
  }
  const context = { createBuffer: audioBuffer } as unknown as AudioContext;
  const output = stretchSpeech(context, source, rate);
  const samples = output.getChannelData(0);
  expect(samples.length).toBe(Math.round(input.length / rate));
  expect(samples[0]).toBe(input[0]);
  expect(samples.at(-1)).toBe(input.at(-1));
  let cycles = 0;
  for (let i = 1; i < samples.length; i++) {
    if (samples[i - 1] <= 0 && samples[i] > 0) cycles++;
  }
  expect(Math.abs(cycles / output.duration - pitch)).toBeLessThan(5);
});

it("schedules tempo-adjusted segments at natural pitch and releases their buffers", async () => {
  vi.useFakeTimers();
  const sources: any[] = [];
  let context: any;
  vi.stubGlobal(
    "AudioContext",
    class {
      state = "running";
      currentTime = 0;
      destination = {};
      resume = vi.fn(async () => {});
      close = vi.fn(async () => {});
      decodeAudioData = vi.fn(async () => audioBuffer(1, 4800, 24000));
      createBuffer = audioBuffer;
      constructor() {
        context = this;
      }
      createBufferSource() {
        const source = {
          buffer: null as any,
          playbackRate: { value: 1 },
          onended: null as any,
          connect: vi.fn(),
          disconnect: vi.fn(),
          start: vi.fn(),
          stop: vi.fn(),
        };
        sources.push(source);
        return source;
      }
    },
  );
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(
          '{"type":"audio","data":"AAA="}\n{"type":"audio","data":"AAA="}\n{"type":"done"}\n',
          { headers: { "content-type": "application/x-ndjson" } },
        ),
    ),
  );
  const speaker = new Speaker();
  try {
    const done = speaker.play(() => fetch("/web-api/chat/speech"), vi.fn(), 1.5);
    await flushPromises();
    expect(sources).toHaveLength(2);
    expect(sources[0].playbackRate.value).toBe(1);
    expect(sources[1].playbackRate.value).toBe(1);
    expect(sources[1].start.mock.calls[0][0] - sources[0].start.mock.calls[0][0])
      .toBeCloseTo(0.2 / 1.5);
    sources.forEach((source) => source.onended());
    expect(sources.every((source) => source.buffer === null)).toBe(true);
    expect(
      sources.every((source) => source.disconnect.mock.calls.length === 1),
    ).toBe(true);
    context.currentTime = 100;
    await vi.advanceTimersByTimeAsync(100);
    expect(await done).toBe(true);
  } finally {
    speaker.close();
  }
});

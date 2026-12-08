// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { defineComponent } from "vue";
import { flushPromises, mount } from "@vue/test-utils";

const mocks = vi.hoisted(() => ({
  api: vi.fn(),
  request: vi.fn(),
  consumeSseFrames: vi.fn(),
}));

vi.mock("../src/composables/session", async () => {
  const { reactive } = await import("vue");
  return { session: reactive({ user: { id: "u1" } }), notify: vi.fn() };
});

vi.mock("../src/lib/api", () => ({
  api: mocks.api,
  request: mocks.request,
  consumeSseFrames: mocks.consumeSseFrames,
}));

import { useJob } from "../src/composables/job";
import { session, notify } from "../src/composables/session";
import { subscribeEvents } from "../src/lib/events";

let component: ReturnType<typeof mount>;

function mountJob(onComplete = vi.fn()) {
  let job!: ReturnType<typeof useJob>;
  component = mount(
    defineComponent({
      setup() {
        job = useJob(onComplete);
        return () => null;
      },
    }),
  );
  return job;
}

beforeEach(() => {
  vi.useFakeTimers();
  sessionStorage.clear();
  session.user!.id = "u1";
  Object.defineProperty(document, "visibilityState", {
    value: "visible",
    configurable: true,
  });
  mocks.api.mockReset();
  mocks.request.mockReset();
  mocks.consumeSseFrames.mockReset();
  vi.mocked(notify).mockClear();
  vi.stubGlobal("crypto", {
    subtle: { digest: async () => new ArrayBuffer(32) },
    randomUUID: () => "job-sse-1",
  });
});

afterEach(async () => {
  component?.unmount();
  await flushPromises();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("completes a job immediately via SSE events without interval polling", async () => {
  const done = vi.fn();
  const encoder = new TextEncoder();
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const stream = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c;
    },
  });

  mocks.api.mockResolvedValueOnce({ job_id: "job-sse-1", status: "queued" });
  mocks.request.mockResolvedValueOnce(new Response(stream, { status: 200 }));
  mocks.consumeSseFrames.mockImplementationOnce(async (resp: Response, onEvent: (e: any) => void) => {
    const reader = resp.body!.getReader();
    const decoder = new TextDecoder();
    while (true) {
      const { value, done: ended } = await reader.read();
      if (ended) break;
      const text = decoder.decode(value);
      for (const line of text.split("\n\n").filter(Boolean)) {
        const json = line.replace(/^data:\s*/, "");
        onEvent(JSON.parse(json));
      }
    }
  });

  const job = mountJob(done);
  await job.start("match", { resume_document_id: "r1" });
  expect(mocks.request).toHaveBeenCalledWith(
    "/mobile/jobs/job-sse-1/events",
    expect.objectContaining({ method: "GET" }),
  );
  // No GET /mobile/jobs/job-sse-1 polling call when SSE is driving updates.
  expect(mocks.api.mock.calls.filter(([, m]) => m === "GET")).toHaveLength(0);

  controller.enqueue(encoder.encode('data: {"job_id":"job-sse-1","status":"completed","result":{"ok":true}}\n\n'));
  controller.close();
  await flushPromises();

  expect(job.pending.value).toBe(false);
  expect(job.job.value?.status).toBe("completed");
  expect(done).toHaveBeenCalledWith(
    expect.objectContaining({ job_id: "job-sse-1", status: "completed" }),
  );
  // Advance past normal poll interval: still no redundant GET poll.
  await vi.advanceTimersByTimeAsync(10000);
  expect(mocks.api.mock.calls.filter(([, m]) => m === "GET")).toHaveLength(0);
});

it("falls back to GET polling if SSE disconnects before completion", async () => {
  const done = vi.fn();
  mocks.api
    .mockResolvedValueOnce({ job_id: "job-sse-1", status: "running" })
    .mockResolvedValueOnce({ job_id: "job-sse-1", status: "completed" });
  mocks.request.mockRejectedValueOnce(new Error("stream dropped"));

  const job = mountJob(done);
  await job.start("match", { resume_document_id: "r1" });
  await flushPromises();
  expect(job.pending.value).toBe(true);

  await vi.advanceTimersByTimeAsync(2500);
  await flushPromises();
  expect(mocks.api).toHaveBeenCalledWith(
    "/mobile/jobs/job-sse-1",
    "GET",
    undefined,
    expect.any(AbortSignal),
  );
  expect(done).toHaveBeenCalledWith(
    expect.objectContaining({ job_id: "job-sse-1", status: "completed" }),
  );
});

it("passes requireDoneEvent=false in subscribeEvents", async () => {
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      c.close();
    },
  });
  mocks.request.mockResolvedValueOnce(new Response(body, { status: 200 }));
  mocks.consumeSseFrames.mockResolvedValueOnce(undefined);

  const onEvent = vi.fn();
  await subscribeEvents("/preparations/p1/events", onEvent);
  expect(mocks.consumeSseFrames).toHaveBeenCalledWith(
    expect.any(Response),
    onEvent,
    { requireDoneEvent: false },
  );
});

// @vitest-environment jsdom
import { expect, it, vi, afterEach, beforeEach } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { defineComponent, nextTick } from "vue";
vi.mock("../src/composables/session", async () => {
  const { reactive } = await import("vue");
  return { session: reactive({ user: { id: "test" } }), notify: vi.fn() };
});
vi.mock("../src/lib/api", () => ({ api: vi.fn() }));
import { useJob } from "../src/composables/job";
import { session, notify } from "../src/composables/session";
import { api } from "../src/lib/api";
let component: ReturnType<typeof mount>;
function page(onComplete = vi.fn()) {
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
const running = { job_id: "job1", status: "running" };
const getCalls = () =>
  vi
    .mocked(api)
    .mock.calls.filter(
      ([path, method]) => path.startsWith("/mobile/jobs/") && method === "GET",
    );
function saved() {
  sessionStorage.setItem(
    "jmzs.job.test",
    JSON.stringify({ id: "job1", signature: "saved" }),
  );
}
function visible(state: string) {
  Object.defineProperty(document, "visibilityState", {
    value: state,
    configurable: true,
  });
}
beforeEach(() => {
  vi.useFakeTimers();
  sessionStorage.clear();
  session.user!.id = "test";
  visible("visible");
  vi.mocked(api)
    .mockReset()
    .mockImplementation(async (_path, method) =>
      method === "DELETE" ? { ...running, status: "cancelled" } : running,
    );
  vi.mocked(notify).mockClear();
  vi.stubGlobal("crypto", {
    subtle: { digest: async () => new ArrayBuffer(32) },
    randomUUID: () => "job1",
  });
});
afterEach(async () => {
  component?.unmount();
  await flushPromises();
  vi.runAllTicks();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});
it("does not start a paid job after leaving during preparation", async () => {
  let release!: (x: ArrayBuffer) => void;
  vi.stubGlobal("crypto", {
    subtle: { digest: () => new Promise<ArrayBuffer>((r) => (release = r)) },
    randomUUID: () => "new-id",
  });
  const job = page(),
    pending = job.start("match", { resume_document_id: "resume" });
  component.unmount();
  release(new ArrayBuffer(32));
  await pending;
  expect(api).not.toHaveBeenCalled();
});
it("repeated resume shares one status request and one timer", async () => {
  saved();
  let release!: (v: any) => void;
  vi.mocked(api).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        release = resolve;
      }),
  );
  const job = page();
  job.resume();
  job.resume();
  job.resume();
  expect(getCalls()).toHaveLength(1);
  release(running);
  await flushPromises();
  await vi.advanceTimersByTimeAsync(1800);
  expect(getCalls()).toHaveLength(2);
});
it("cancel aborts stale polling and consumes DELETE exactly once", async () => {
  saved();
  let release!: (v: any) => void;
  vi.mocked(api).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        release = resolve;
      }),
  );
  const complete = vi.fn(),
    job = page(complete);
  job.resume();
  const signal = getCalls()[0][3];
  await job.cancel();
  expect(signal?.aborted).toBe(true);
  expect(complete).toHaveBeenCalledTimes(1);
  expect(job.pending.value).toBe(false);
  release({ ...running, status: "completed" });
  await flushPromises();
  await vi.advanceTimersByTimeAsync(30000);
  expect(complete).toHaveBeenCalledTimes(1);
  expect(getCalls()).toHaveLength(1);
  expect(sessionStorage.getItem("jmzs.job.test")).toBeNull();
});
it("running cancellation keeps a single polling chain", async () => {
  saved();
  vi.mocked(api).mockResolvedValue(running);
  const job = page();
  job.resume();
  await flushPromises();
  await job.cancel();
  await vi.advanceTimersByTimeAsync(1800);
  expect(getCalls()).toHaveLength(2);
});
it("hidden pages poll every 30s and refresh on foreground", async () => {
  saved();
  const job = page();
  job.resume();
  await flushPromises();
  visible("hidden");
  document.dispatchEvent(new Event("visibilitychange"));
  await vi.advanceTimersByTimeAsync(29999);
  expect(getCalls()).toHaveLength(1);
  await vi.advanceTimersByTimeAsync(1);
  expect(getCalls()).toHaveLength(2);
  visible("visible");
  document.dispatchEvent(new Event("visibilitychange"));
  await flushPromises();
  expect(getCalls()).toHaveLength(3);
});
it("long foreground jobs slow to a five-second interval", async () => {
  saved();
  const job = page();
  job.resume();
  await flushPromises();
  vi.setSystemTime(Date.now() + 31000);
  await vi.advanceTimersByTimeAsync(1800);
  expect(getCalls()).toHaveLength(2);
  await vi.advanceTimersByTimeAsync(4999);
  expect(getCalls()).toHaveLength(2);
  await vi.advanceTimersByTimeAsync(1);
  expect(getCalls()).toHaveLength(3);
});
it("temporary failure backs off and preserves recovery identity", async () => {
  saved();
  vi.mocked(api).mockRejectedValue(
    Object.assign(new Error("temporary"), { status: 500 }),
  );
  const job = page();
  job.resume();
  await flushPromises();
  await vi.advanceTimersByTimeAsync(7500);
  expect(getCalls()).toHaveLength(3);
  expect(notify).toHaveBeenCalledTimes(1);
  expect(job.pending.value).toBe(false);
  expect(sessionStorage.getItem("jmzs.job.test")).not.toBeNull();
});
it("unmount aborts and ignores late responses", async () => {
  saved();
  let release!: (v: any) => void;
  vi.mocked(api).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        release = resolve;
      }),
  );
  const complete = vi.fn(),
    job = page(complete);
  job.resume();
  const signal = getCalls()[0][3];
  component.unmount();
  expect(signal?.aborted).toBe(true);
  release({ ...running, status: "completed" });
  await flushPromises();
  await vi.advanceTimersByTimeAsync(30000);
  expect(getCalls()).toHaveLength(1);
  expect(complete).not.toHaveBeenCalled();
});
it("account changes stop old polling without consuming old storage", async () => {
  saved();
  let release!: (v: any) => void;
  vi.mocked(api).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        release = resolve;
      }),
  );
  const complete = vi.fn(),
    job = page(complete);
  job.resume();
  const signal = getCalls()[0][3];
  session.user!.id = "other";
  await nextTick();
  expect(signal?.aborted).toBe(true);
  release({ ...running, status: "completed" });
  await flushPromises();
  expect(complete).not.toHaveBeenCalled();
  expect(job.job.value).toBeUndefined();
  expect(sessionStorage.getItem("jmzs.job.test")).not.toBeNull();
});
it("cancel during submission cancels the returned job without polling", async () => {
  let release!: (v: any) => void;
  vi.mocked(api).mockImplementation(async (_path, method) => {
    if (method === "POST")
      return new Promise((resolve) => {
        release = resolve;
      });
    return { ...running, status: "cancelled" };
  });
  const complete = vi.fn(),
    job = page(complete),
    starting = job.start("match", { resume_document_id: "resume" });
  await flushPromises();
  await job.cancel();
  release({ ...running, status: "queued" });
  await starting;
  expect(complete).toHaveBeenCalledTimes(1);
  expect(
    vi.mocked(api).mock.calls.filter(([, method]) => method === "DELETE"),
  ).toHaveLength(1);
  expect(getCalls()).toHaveLength(0);
});
it("corrupt saved identity does not break the page", () => {
  sessionStorage.setItem("jmzs.job.test", "{broken");
  const job = page();
  expect(() => job.resume()).not.toThrow();
  expect(job.pending.value).toBe(false);
  expect(api).not.toHaveBeenCalled();
});
it("times out hung requests, retries with backoff, and ignores a late response", async () => {
  saved();
  let release!: (value: any) => void;
  vi.mocked(api).mockImplementationOnce(
    () => new Promise((r) => (release = r)),
  );
  const complete = vi.fn(),
    job = page(complete);
  job.resume();
  await vi.advanceTimersByTimeAsync(15000);
  expect(getCalls()[0][3]?.aborted).toBe(true);
  expect(job.pending.value).toBe(true);
  expect(vi.getTimerCount()).toBe(1);
  await vi.advanceTimersByTimeAsync(2500);
  expect(getCalls()).toHaveLength(2);
  release({ ...running, status: "completed" });
  await flushPromises();
  expect(complete).not.toHaveBeenCalled();
  expect(job.job.value?.status).toBe("running");
  component.unmount();
  await flushPromises();
  expect(vi.getTimerCount()).toBe(0);
});
it("stops after three request timeouts but retains the identity for manual recovery", async () => {
  saved();
  vi.mocked(api).mockImplementation(() => new Promise(() => {}));
  const job = page();
  job.resume();
  await vi.advanceTimersByTimeAsync(52500);
  expect(getCalls()).toHaveLength(3);
  expect(getCalls().every((call) => call[3]?.aborted)).toBe(true);
  expect(job.pending.value).toBe(false);
  expect(notify).toHaveBeenCalledTimes(1);
  expect(vi.getTimerCount()).toBe(0);
  expect(sessionStorage.getItem("jmzs.job.test")).not.toBeNull();
  job.resume();
  expect(getCalls()).toHaveLength(4);
});
it("intentional abort immediately removes the timeout and never retries", async () => {
  saved();
  vi.mocked(api).mockImplementation(() => new Promise(() => {}));
  const job = page();
  job.resume();
  component.unmount();
  await flushPromises();
  await vi.advanceTimersByTimeAsync(0);
  expect(vi.getTimerCount()).toBe(0);
  await vi.advanceTimersByTimeAsync(120000);
  expect(getCalls()).toHaveLength(1);
  expect(notify).not.toHaveBeenCalled();
});

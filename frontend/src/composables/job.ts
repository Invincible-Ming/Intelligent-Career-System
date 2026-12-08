import { ref, onBeforeUnmount, watch } from "vue";
import { api } from "../lib/api";
import {
  canSubscribeEvents,
  subscribeEvents,
  SseUnavailableError,
} from "../lib/events";
import { session, notify } from "./session";
import type { Row } from "../lib/types";

export function useJob(onComplete: (job: Row) => void | Promise<void>) {
  const job = ref<Row>(),
    pending = ref(false);
  let active = true,
    epoch = 0,
    failures = 0,
    currentId = "",
    startedAt = 0;
  let submitting = false,
    canceling = false,
    cancelRequested = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let submission: AbortController | undefined,
    cancellation: AbortController | undefined;
  let flight:
    { controller: AbortController; promise: Promise<void> } | undefined;
  let streamFlight:
    { controller: AbortController; promise: Promise<void> } | undefined;
  const owner = () => session.user?.id;
  let account = owner();
  const key = () => `jmzs.job.${account}`;
  const valid = (version: number) =>
    active && epoch === version && owner() === account;
  const hasEventStream = () => canSubscribeEvents();

  function saved() {
    try {
      const value = JSON.parse(sessionStorage.getItem(key()) || "null");
      return typeof value?.id === "string" && value.id.length <= 128
        ? value
        : undefined;
    } catch {
      sessionStorage.removeItem(key());
      return undefined;
    }
  }
  function clearTimer() {
    clearTimeout(timer);
    timer = undefined;
  }
  function invalidate() {
    ++epoch;
    clearTimer();
    flight?.controller.abort();
    flight = undefined;
    streamFlight?.controller.abort();
    streamFlight = undefined;
  }
  function delay() {
    return document.visibilityState === "hidden"
      ? 30000
      : Date.now() - startedAt >= 30000
        ? 5000
        : 1800;
  }
  function schedule(milliseconds = delay()) {
    clearTimer();
    if (
      active &&
      pending.value &&
      currentId &&
      owner() === account &&
      !streamFlight
    ) {
      timer = setTimeout(() => {
        timer = undefined;
        void poll();
      }, milliseconds);
    }
  }
  async function apply(result: Row) {
    failures = 0;
    job.value = result;
    if (["running", "pending", "queued"].includes(result.status)) {
      schedule();
      return;
    }
    // Clear tracking before invoking a callback that can navigate or start work.
    const finishedId = currentId;
    currentId = "";
    pending.value = false;
    clearTimer();
    streamFlight?.controller.abort();
    streamFlight = undefined;
    if (saved()?.id === finishedId) sessionStorage.removeItem(key());
    try {
      await onComplete(result);
    } catch (e) {
      if (active) notify(e);
    }
  }
  function openEvents(): Promise<void> {
    if (
      !active ||
      !pending.value ||
      !currentId ||
      owner() !== account ||
      canceling ||
      !hasEventStream()
    )
      return Promise.resolve();
    if (streamFlight) return streamFlight.promise;
    clearTimer();
    const version = epoch,
      id = currentId;
    const stream = {
      controller: new AbortController(),
      promise: Promise.resolve(),
    };
    streamFlight = stream;
    let streamError: unknown;
    stream.promise = (async () => {
      try {
        await subscribeEvents(
          "/mobile/jobs/" + encodeURIComponent(id) + "/events",
          (event) => {
            if (valid(version) && id === currentId) void apply(event);
          },
          stream.controller.signal,
        );
      } catch (e) {
        streamError = e;
      } finally {
        if (streamFlight === stream) streamFlight = undefined;
        if (
          valid(version) &&
          id === currentId &&
          pending.value &&
          !canceling &&
          !stream.controller.signal.aborted
        ) {
          if (streamError instanceof SseUnavailableError) {
            void poll();
          } else if (
            streamError &&
            [401, 403, 404].includes((streamError as any)?.status)
          ) {
            pending.value = false;
            notify(streamError);
          } else if (streamError && ++failures < 3) {
            schedule(Math.max(delay(), 2500 * failures));
          } else if (!streamError) {
            schedule(500);
          } else {
            void poll();
          }
        }
      }
    })();
    return stream.promise;
  }
  function poll(): Promise<void> {
    if (
      !active ||
      !pending.value ||
      !currentId ||
      owner() !== account ||
      canceling
    )
      return Promise.resolve();
    if (flight) return flight.promise;
    clearTimer();
    const version = epoch,
      id = currentId;
    const request = {
      controller: new AbortController(),
      promise: Promise.resolve(),
    };
    flight = request;
    request.promise = (async () => {
      let timedOut = false;
      let deadline: ReturnType<typeof setTimeout> | undefined;
      let abort: () => void = () => {};
      try {
        const interrupted = new Promise<never>((_, reject) => {
          abort = () => {
            clearTimeout(deadline);
            reject(
              new Error(
                timedOut ? "任务状态请求超时，请稍后重试" : "请求已取消",
              ),
            );
          };
          request.controller.signal.addEventListener("abort", abort, {
            once: true,
          });
          deadline = setTimeout(() => {
            timedOut = true;
            request.controller.abort();
          }, 15000);
        });
        const result = await Promise.race([
          api(
            "/mobile/jobs/" + id,
            "GET",
            undefined,
            request.controller.signal,
          ),
          interrupted,
        ]);
        clearTimeout(deadline);
        if (valid(version) && id === currentId) await apply(result);
      } catch (e) {
        if (!valid(version) || (request.controller.signal.aborted && !timedOut))
          return;
        if (![401, 403, 404].includes((e as any)?.status) && ++failures < 3) {
          schedule(Math.max(delay(), 2500 * failures));
        } else {
          pending.value = false;
          notify(e);
        }
      } finally {
        clearTimeout(deadline);
        request.controller.signal.removeEventListener("abort", abort);
        if (flight === request) flight = undefined;
      }
    })();
    return request.promise;
  }
  async function start(kind: string, payload: Row) {
    if (!active || pending.value || submitting) return;
    invalidate();
    const version = epoch;
    pending.value = true;
    job.value = undefined;
    currentId = "";
    submitting = true;
    cancelRequested = false;
    failures = 0;
    startedAt = Date.now();
    try {
      const bytes = await crypto.subtle.digest(
        "SHA-256",
        new TextEncoder().encode(JSON.stringify([kind, payload])),
      );
      if (!valid(version)) return;
      if (cancelRequested) {
        pending.value = false;
        return;
      }
      const signature = Array.from(new Uint8Array(bytes))
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
      const previous = saved();
      const id =
        previous?.signature === signature ? previous.id : crypto.randomUUID();
      sessionStorage.setItem(key(), JSON.stringify({ id, signature }));
      submission = new AbortController();
      const result = await api(
        "/mobile/jobs",
        "POST",
        { client_request_id: id, kind, payload },
        submission.signal,
      );
      if (!valid(version)) return;
      submitting = false;
      submission = undefined;
      currentId = result.job_id;
      job.value = result;
      if (cancelRequested) await cancel();
      else if (hasEventStream()) {
        if (["running", "pending", "queued"].includes(result.status))
          void openEvents();
        else await apply(result);
      } else await poll();
    } catch (e) {
      if (valid(version)) {
        pending.value = false;
        notify(e);
      }
    } finally {
      if (valid(version)) {
        submitting = false;
        submission = undefined;
      }
    }
  }
  async function cancel() {
    if (!active || canceling) return;
    cancelRequested = true;
    if (submitting || !currentId) return;
    invalidate();
    const version = epoch,
      id = currentId;
    canceling = true;
    cancellation = new AbortController();
    try {
      const result = await api(
        "/mobile/jobs/" + id,
        "DELETE",
        undefined,
        cancellation.signal,
      );
      if (valid(version) && id === currentId) await apply(result);
    } catch (e) {
      if (valid(version)) {
        notify(e);
        schedule();
      }
    } finally {
      if (valid(version)) {
        canceling = false;
        cancellation = undefined;
      }
    }
  }
  function resume() {
    if (!active || submitting || canceling) return;
    const previous = saved();
    if (!previous?.id) return;
    if (currentId !== previous.id || !pending.value) {
      invalidate();
      currentId = previous.id;
      pending.value = true;
      failures = 0;
      startedAt = Date.now();
    }
    if (hasEventStream()) void openEvents();
    else void poll();
  }
  function visibilityChanged() {
    if (!currentId || !pending.value || submitting || canceling || streamFlight)
      return;
    if (document.visibilityState === "hidden") schedule();
    else {
      clearTimer();
      if (hasEventStream()) void openEvents();
      else void poll();
    }
  }
  document.addEventListener("visibilitychange", visibilityChanged);
  watch(owner, () => {
    invalidate();
    submission?.abort();
    cancellation?.abort();
    account = owner();
    currentId = "";
    pending.value = submitting = canceling = false;
    job.value = undefined;
  });
  onBeforeUnmount(() => {
    active = false;
    invalidate();
    submission?.abort();
    cancellation?.abort();
    document.removeEventListener("visibilitychange", visibilityChanged);
  });
  return { job, pending, start, cancel, resume };
}

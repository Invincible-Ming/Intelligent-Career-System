import * as apiClient from "./api";

export class SseUnavailableError extends Error {}

function hasExport(name: string): boolean {
  return Object.prototype.hasOwnProperty.call(apiClient, name);
}

export function canSubscribeEvents(): boolean {
  return (
    hasExport("request") &&
    hasExport("consumeSseFrames") &&
    typeof apiClient.request === "function" &&
    typeof apiClient.consumeSseFrames === "function"
  );
}

export async function subscribeEvents(
  path: string,
  onEvent: (event: any) => void,
  signal?: AbortSignal,
) {
  if (!canSubscribeEvents())
    throw new SseUnavailableError("SSE client is unavailable");
  const r = await apiClient.request(path, {
    method: "GET",
    headers: { Accept: "text/event-stream" },
    signal,
  });
  if (!r || typeof r !== "object" || !(r as Response).body)
    throw new SseUnavailableError("SSE response stream is unavailable");
  await apiClient.consumeSseFrames(r, onEvent, { requireDoneEvent: false });
}

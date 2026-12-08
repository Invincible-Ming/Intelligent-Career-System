export class ApiError extends Error {
  constructor(
    message: string,
    public status = 0,
  ) {
    super(message);
  }
}
let lastExpiredAt = 0;
export async function checked(response: Response) {
  if (!response.ok) {
    let body: any;
    try {
      body = await response.json();
    } catch {}
    if (response.status === 401) {
      const now = Date.now();
      if (now - lastExpiredAt > 1500) {
        lastExpiredAt = now;
        window.dispatchEvent(new Event("session-expired"));
      }
    }
    throw new ApiError(
      typeof body?.detail === "string"
        ? body.detail
        : body?.error?.message || `请求失败（${response.status}）`,
      response.status,
    );
  }
  return response;
}
export function request(path: string, init: RequestInit = {}) {
  const headers = new Headers(init.headers);
  headers.set("X-Career-Web", "1");
  if (
    init.body &&
    !(init.body instanceof FormData) &&
    !(init.body instanceof URLSearchParams)
  )
    headers.set("Content-Type", "application/json");
  return fetch("/web-api" + path, {
    ...init,
    headers,
    credentials: "same-origin",
  }).then(checked);
}
export async function api<T = any>(
  path: string,
  method = "GET",
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const r = await request(path, {
    method,
    body:
      body === undefined
        ? undefined
        : body instanceof FormData
          ? body
          : JSON.stringify(body),
    signal,
  });
  return r.status === 204 ? (undefined as T) : await r.json();
}
export const qs = (params: Record<string, unknown>) =>
  "?" +
  new URLSearchParams(
    Object.entries(params)
      .filter(([, v]) => v !== undefined && v !== null && v !== "")
      .map(([k, v]) => [k, String(v)]),
  );
export async function download(id: string, name: string) {
  return downloadResource(`/documents/${id}/download`, name);
}
export async function downloadResource(path: string, name: string) {
  const r = await request(path);
  const url = URL.createObjectURL(await r.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.style.display = "none";
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
export async function consumeSseFrames(
  r: Response,
  onEvent: (event: any) => void,
  { requireDoneEvent }: { requireDoneEvent: boolean },
) {
  if (!r.body) throw new ApiError("浏览器不支持流式响应");
  const reader = r.body.getReader(),
    decoder = new TextDecoder();
  let buffer = "",
    doneEvent = false;
  const dispatchFrame = (frame: string) => {
    const text = frame
      .split("\n")
      .filter((x) => x.startsWith("data:"))
      .map((x) => x.slice(5).trimStart())
      .join("\n");
    if (!text) return;
    if (text === "[DONE]") {
      doneEvent = true;
      return;
    }
    const e = JSON.parse(text);
    onEvent(e);
    if (e.error || e.type === "error")
      throw new ApiError(e.error?.message || e.message || "生成中断");
    if (e.type === "result") doneEvent = true;
  };
  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      buffer = buffer.replace(/\r\n/g, "\n");
      let end;
      while ((end = buffer.indexOf("\n\n")) >= 0) {
        const frame = buffer.slice(0, end);
        buffer = buffer.slice(end + 2);
        dispatchFrame(frame);
      }
      if (done) {
        if (buffer.trim()) dispatchFrame(buffer);
        break;
      }
      if (buffer.length > 2000000) throw new ApiError("流式数据超过限制");
    }
    if (requireDoneEvent && !doneEvent)
      throw new ApiError("连接已中断，已保留收到的回答");
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export async function stream(
  path: string,
  body: unknown,
  onEvent: (event: any) => void,
  signal?: AbortSignal,
) {
  const r = await request(path, {
    method: "POST",
    body: JSON.stringify(body),
    signal,
  });
  await consumeSseFrames(r, onEvent, { requireDoneEvent: true });
}

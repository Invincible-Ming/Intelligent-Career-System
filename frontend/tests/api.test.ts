// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { api, stream } from "../src/lib/api";
afterEach(() => vi.unstubAllGlobals());
it("uses same-origin cookie requests without storing or injecting bearer credentials", async () => {
  const fetch = vi.fn(async () => new Response('{"ok":true}'));
  vi.stubGlobal("fetch", fetch);
  expect(await api("/auth/me")).toEqual({ ok: true });
  const [url, init] = fetch.mock.calls[0] as any;
  expect(url).toBe("/web-api/auth/me");
  expect(init.credentials).toBe("same-origin");
  expect(init.headers.get("X-Career-Web")).toBe("1");
  expect(init.headers.has("Authorization")).toBe(false);
});
it("handles Chinese/emoji split across streaming byte boundaries", async () => {
  const data = new TextEncoder().encode(
    'data: {"choices":[{"delta":{"content":"你好🙂"}}]}\n\ndata: [DONE]\n\n',
  );
  const chunks = new ReadableStream({
    start(c) {
      for (let n = 0; n < data.length; n += 3) c.enqueue(data.slice(n, n + 3));
      c.close();
    },
  });
  vi.stubGlobal("fetch", async () => new Response(chunks));
  const events: any[] = [];
  await stream("/chat/completions", { message: "你好" }, (e) => events.push(e));
  expect(events[0].choices[0].delta.content).toBe("你好🙂");
});
it("does not label an unexpectedly closed stream as a complete answer", async () => {
  vi.stubGlobal(
    "fetch",
    async () =>
      new Response('data: {"choices":[{"delta":{"content":"部分"}}]}\n\n'),
  );
  await expect(stream("/chat/completions", {}, () => {})).rejects.toThrow(
    "连接已中断",
  );
});
it("surfaces HTTP quota failures rather than silently retrying a paid operation", async () => {
  const fetch = vi.fn(
    async () => new Response('{"detail":"积分不足"}', { status: 402 }),
  );
  vi.stubGlobal("fetch", fetch);
  await expect(api("/mobile/jobs", "POST", {})).rejects.toThrow("积分不足");
  expect(fetch).toHaveBeenCalledTimes(1);
});
it("requires the committed interview result instead of accepting partial feedback as success", async () => {
  vi.stubGlobal(
    "fetch",
    async () => new Response('data: {"type":"feedback","text":"部分点评"}\n\n'),
  );
  await expect(
    stream("/interview-sessions/test/answers/stream", {}, () => {}),
  ).rejects.toThrow("连接已中断");
});

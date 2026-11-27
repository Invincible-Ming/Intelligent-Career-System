import { encodeWav } from "./wav";
import { stretchSpeech } from "./speech-tempo";

export class Capture {
  private generation = 0;
  private media?: MediaStream;
  private context?: AudioContext;
  // AudioWorklet 节点，替代已废弃的 ScriptProcessorNode
  private workletNode?: AudioWorkletNode;
  private input?: MediaStreamAudioSourceNode;
  private chunks: Float32Array[] = [];
  private samples = 0;

  get sampleRate() {
    return this.context?.sampleRate || 16000;
  }

  async start(
    onFrame: (frame: Float32Array, rate: number) => void,
    onSilence: () => void,
    onLevel?: (level: number) => void,
  ) {
    this.cancel();
    const generation = this.generation;
    const media = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    });
    if (generation !== this.generation) {
      media.getTracks().forEach((track) => track.stop());
      throw new DOMException("录音已取消", "AbortError");
    }
    this.media = media;
    try {
      this.context = new AudioContext();
      await this.context.resume();
      if (generation !== this.generation)
        throw new DOMException("录音已取消", "AbortError");

      // 加载 AudioWorklet 处理器（浏览器会缓存，重复调用无额外开销）
      await this.context.audioWorklet.addModule("/audio-processor.worklet.js");
      if (generation !== this.generation)
        throw new DOMException("录音已取消", "AbortError");

      this.input = this.context.createMediaStreamSource(this.media);
      this.workletNode = new AudioWorkletNode(
        this.context,
        "audio-capture-processor",
      );

      // 接收来自 Worklet 音频线程的消息
      this.workletNode.port.onmessage = (e) => {
        if (generation !== this.generation) return;
        const { type } = e.data;
        if (type === "frame") {
          const frame: Float32Array = e.data.samples;
          this.chunks.push(frame);
          this.samples += frame.length;
          onFrame(frame, this.context!.sampleRate);
        } else if (type === "level") {
          onLevel?.(e.data.value);
        } else if (type === "silence") {
          onSilence();
        }
      };

      this.input.connect(this.workletNode);
      // 连接到 destination 以保持图活跃，但音量为 0（不实际出声）
      const silence = this.context.createGain();
      silence.gain.value = 0;
      this.workletNode.connect(silence);
      silence.connect(this.context.destination);
    } catch (e) {
      if (generation === this.generation) this.cancel();
      throw e;
    }
  }

  stop() {
    const rate = this.context?.sampleRate || 16000;
    const chunks = this.chunks;
    this.cancel();
    return new Blob([encodeWav(chunks, rate)], { type: "audio/wav" });
  }

  cancel() {
    ++this.generation;
    if (this.workletNode) {
      this.workletNode.port.postMessage({ type: "cancel" });
      this.workletNode.port.onmessage = null;
      this.workletNode.disconnect();
    }
    this.input?.disconnect();
    this.media?.getTracks().forEach((t) => t.stop());
    void this.context?.close();
    this.media = undefined;
    this.context = undefined;
    this.workletNode = undefined;
    this.chunks = [];
    this.samples = 0;
  }
}
export class Speaker {
  context?: AudioContext;
  private sources: AudioBufferSourceNode[] = [];
  private next = 0;
  private generation = 0;
  private abort?: AbortController;
  async unlock() {
    if (!this.context || this.context.state === "closed")
      this.context = new AudioContext();
    await this.context.resume();
  }
  cancel() {
    ++this.generation;
    this.abort?.abort();
    this.sources.forEach((s) => {
      s.onended = null;
      try {
        s.stop();
      } catch {}
      s.disconnect();
      s.buffer = null;
    });
    this.sources = [];
    this.next = 0;
  }
  async speak(path: string, text: string, onStart: () => void) {
    const url = new URL(path, location.origin);
    if (
      url.origin !== location.origin ||
      !url.pathname.startsWith("/api/interview-sessions/")
    )
      throw Error("无效的朗读地址");
    return this.play(async (signal) => {
      const r = await fetch(url, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/x-ndjson",
        },
        body: JSON.stringify({ text }),
        signal,
      });
      if (!r.ok) throw Error("朗读暂时不可用，请重试或使用文字模式");
      return r;
    }, onStart);
  }
  async play(
    fetchAudio: (signal: AbortSignal) => Promise<Response>,
    onStart: () => void,
    rate = 1,
  ) {
    this.cancel();
    const generation = this.generation;
    await this.unlock();
    if (generation !== this.generation) return false;
    this.abort = new AbortController();
    const r = await fetchAudio(this.abort.signal);
    if (generation !== this.generation) return false;
    let first = true;
    const enqueue = async (bytes: ArrayBuffer) => {
      if (generation !== this.generation) return;
      const audio = await this.context!.decodeAudioData(bytes);
      if (generation !== this.generation) return;
      const context = this.context!;
      const buffer = stretchSpeech(context, audio, rate);
      const source = context.createBufferSource();
      source.buffer = buffer;
      source.connect(context.destination);
      const when = Math.max(context.currentTime + 0.02, this.next);
      this.next = when + buffer.duration;
      this.sources.push(source);
      source.onended = () => {
        this.sources = this.sources.filter((item) => item !== source);
        source.disconnect();
        source.buffer = null;
      };
      source.start(when);
      if (first) {
        first = false;
        setTimeout(
          () => {
            if (generation === this.generation) onStart();
          },
          Math.max(0, (when - this.context!.currentTime) * 1000),
        );
      }
    };
    if (r.headers.get("content-type")?.includes("ndjson")) {
      const reader = r.body!.getReader(),
        decoder = new TextDecoder();
      let buffer = "",
        finished = false;
      try {
        while (true) {
          const { value, done } = await reader.read();
          buffer += decoder.decode(value, { stream: !done });
          let end;
          while ((end = buffer.indexOf("\n")) >= 0) {
            const line = buffer.slice(0, end);
            buffer = buffer.slice(end + 1);
            if (!line.trim()) continue;
            const v = JSON.parse(line);
            if (v.type === "audio") {
              const bytes = Uint8Array.from(atob(v.data), (c) =>
                c.charCodeAt(0),
              );
              await enqueue(bytes.buffer);
            } else if (v.type === "done") finished = true;
            else if (v.type === "error") throw Error(v.message || "朗读中断");
          }
          if (done) break;
        }
      } finally {
        await reader.cancel().catch(() => {});
        reader.releaseLock();
      }
      if (!finished) throw Error("朗读连接已中断，请重试");
    } else await enqueue(await r.arrayBuffer());
    if (first) throw Error("没有收到朗读音频");
    await new Promise<void>((resolve) => {
      const check = () => {
        if (
          generation !== this.generation ||
          this.context!.currentTime >= this.next
        )
          resolve();
        else setTimeout(check, 100);
      };
      check();
    });
    return generation === this.generation;
  }
  close() {
    this.cancel();
    const context = this.context;
    this.context = undefined;
    void context?.close().catch(() => {});
  }
}

// Hand off the exact unlocked playback context across the entry/room route.
// This prepares browser audio only. Model/synthesis readiness is shown when
// the room requests its first question; no extra probe synthesis is performed.
let warmed:
  | {
      speaker: Speaker;
      owner: symbol;
      ready: Promise<void>;
      timer?: ReturnType<typeof setTimeout>;
      finish?: () => void;
      expires: number;
    }
  | undefined;
function releaseWarm(entry: NonNullable<typeof warmed>) {
  if (warmed !== entry) return;
  warmed = undefined;
  clearTimeout(entry.timer);
  entry.finish?.();
  entry.speaker.close();
}
export function discardWarmedAudio(owner: symbol) {
  if (warmed?.owner === owner) releaseWarm(warmed);
}
export function preWarmAudio(owner = Symbol("audio-entry")): Promise<void> {
  if (warmed && warmed.expires <= Date.now()) releaseWarm(warmed);
  if (!warmed) {
    const speaker = new Speaker();
    const entry = {
      speaker,
      owner,
      expires: Date.now() + 30000,
      ready: Promise.resolve(),
      timer: undefined as ReturnType<typeof setTimeout> | undefined,
      finish: undefined as (() => void) | undefined,
    };
    warmed = entry;
    entry.ready = new Promise<void>((resolve) => {
      // An autoplay-blocked resume can remain pending. Never trap navigation
      // behind it; the room retains a user-gesture button to enable sound.
      const deadline = setTimeout(() => releaseWarm(entry), 3000);
      entry.finish = () => {
        clearTimeout(deadline);
        resolve();
      };
      void speaker.unlock().then(entry.finish, () => releaseWarm(entry));
    });
  }
  const entry = warmed;
  entry.owner = owner;
  entry.expires = Date.now() + 30000;
  clearTimeout(entry.timer);
  entry.timer = setTimeout(() => releaseWarm(entry), 30000);
  return entry.ready;
}
export function takeWarmedSpeaker(): Speaker {
  if (warmed && warmed.expires <= Date.now()) releaseWarm(warmed);
  const entry = warmed;
  warmed = undefined;
  if (!entry) return new Speaker();
  clearTimeout(entry.timer);
  entry.finish?.();
  return entry.speaker;
}

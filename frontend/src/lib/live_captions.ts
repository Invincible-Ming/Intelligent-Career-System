// Audio packets go out every 300 ms; recognition cadence depends on the host.
// This socket only produces provisional captions, never answer submissions.
export interface LiveCaptionsSocket {
  readonly readyState: number;
  readonly bufferedAmount: number;
  onmessage: ((event: MessageEvent<string>) => void) | null;
  onerror: ((event: Event) => void) | null;
  onclose: ((event: CloseEvent) => void) | null;
  send(data: string | ArrayBufferView): void;
  close(): void;
}

export type LiveCaptionsSocketConstructor = new (url: string) => LiveCaptionsSocket;

export interface LiveCaptionsOptions {
  encode: (parts: Float32Array[], rate: number) => Uint8Array;
  text: (value: string) => void;
  state: (value: string) => void;
  Socket?: LiveCaptionsSocketConstructor;
  interval?: number;
}

type LiveCaptionMessage =
  | { type: "ready" }
  | { type: "ended" }
  | { type: "error" }
  | { type: "partial"; text: string; seq: number };

export class LiveCaptions {
  private encode: (parts: Float32Array[], rate: number) => Uint8Array;
  private onText: (value: string) => void;
  private onState: (value: string) => void;
  private Socket?: LiveCaptionsSocketConstructor;
  private interval: number;
  private generation = 0;
  private socket: LiveCaptionsSocket | null = null;
  private timer: ReturnType<typeof setInterval> | null = null;
  private deadline: ReturnType<typeof setTimeout> | null = null;
  private parts: Float32Array[] = [];
  private frames = 0;
  private pending = new Uint8Array();
  private rate = 16000;
  private sequence = 0;
  private ready = false;
  private ending = false;

  constructor({
    encode,
    text,
    state,
    Socket = globalThis.WebSocket as unknown as LiveCaptionsSocketConstructor | undefined,
    interval = 300,
  }: LiveCaptionsOptions) {
    this.encode = encode;
    this.onText = text;
    this.onState = state;
    this.Socket = Socket;
    this.interval = interval;
  }

  start(url: string, rate: number): void {
    this.cancel();
    if (!url || !this.Socket) return;
    this.rate = rate;
    this.sequence = 0;
    this.ready = this.ending = false;
    const generation = this.generation;
    let socket: LiveCaptionsSocket;
    try {
      const endpoint = new URL(
        url,
        globalThis.location?.href || "http://localhost",
      );
      endpoint.protocol = endpoint.protocol === "https:" ? "wss:" : "ws:";
      socket = this.socket = new this.Socket(endpoint.href);
    } catch {
      this.fail();
      return;
    }
    this.onState("正在连接实时字幕…");
    const failure = () => {
      if (generation === this.generation && socket === this.socket) this.fail();
    };
    this.deadline = setTimeout(failure, 8000);
    this.timer = setInterval(() => this.flush(), this.interval);
    socket.onmessage = (event) => {
      if (generation !== this.generation || socket !== this.socket) return;
      try {
        const value = JSON.parse(event.data) as LiveCaptionMessage;
        if (value.type === "ready") {
          if (this.deadline) clearTimeout(this.deadline);
          this.deadline = null;
          this.ready = true;
          this.onState("实时字幕 · 识别中的文字可能修正");
          this.flush();
        } else if (value.type === "partial") {
          if (
            typeof value.text !== "string" ||
            value.text.length > 6000 ||
            !Number.isInteger(value.seq)
          )
            throw Error();
          if (!this.ending && value.seq > this.sequence) {
            this.sequence = value.seq;
            this.onText(value.text);
          }
        } else if (value.type === "ended") {
          this.closeSocket();
        } else if (value.type === "error") {
          failure();
        } else {
          throw Error();
        }
      } catch {
        failure();
      }
    };
    socket.onerror = failure;
    socket.onclose = () => {
      if (
        generation === this.generation &&
        socket === this.socket &&
        !this.ending
      )
        this.fail();
    };
  }

  push(samples: Float32Array): void {
    if (!this.socket || this.ending) return;
    this.parts.push(samples);
    this.frames += samples.length;
    if (this.frames > this.rate * 2) this.fail();
  }

  flush(tail = false): void {
    const socket = this.socket;
    if (!socket || !this.ready || socket.readyState !== 1) return;
    if (socket.bufferedAmount > 64000) {
      this.fail();
      return;
    }
    try {
      if (this.frames) {
        const bytes = this.encode(this.parts, this.rate);
        const joined = new Uint8Array(this.pending.length + bytes.length);
        joined.set(this.pending);
        joined.set(bytes, this.pending.length);
        this.pending = joined;
        this.parts = [];
        this.frames = 0;
      }
      const size = Math.round((16000 * 2 * this.interval) / 1000);
      while (this.pending.length >= size || (tail && this.pending.length)) {
        const length = Math.min(size, this.pending.length);
        socket.send(this.pending.slice(0, length));
        this.pending = this.pending.slice(length);
      }
    } catch {
      this.fail();
    }
  }

  finish(): void {
    if (!this.socket) return;
    if (!this.ready) {
      this.cancel();
      return;
    }
    this.flush(true);
    if (!this.socket) return;
    this.ending = true;
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
    try {
      this.socket.send('{"type":"end"}');
    } catch {
      this.fail();
      return;
    }
    this.onState("录音已结束，正在核对完整转写…");
    if (this.deadline) clearTimeout(this.deadline);
    this.deadline = setTimeout(() => this.closeSocket(), 20000);
  }

  closeSocket(): void {
    if (this.timer) clearInterval(this.timer);
    if (this.deadline) clearTimeout(this.deadline);
    this.timer = this.deadline = null;
    const socket = this.socket;
    this.socket = null;
    if (socket) {
      socket.onclose = socket.onerror = socket.onmessage = null;
      socket.close();
    }
    this.parts = [];
    this.frames = 0;
    this.pending = new Uint8Array();
    this.ready = false;
  }

  fail(): void {
    this.closeSocket();
    this.onState("实时字幕暂不可用，录音结束后仍会完整转写。");
  }

  cancel(): void {
    ++this.generation;
    this.closeSocket();
    this.ending = false;
    this.onText("");
    this.onState("");
  }
}

/**
 * AudioWorkletProcessor — 替代已废弃的 ScriptProcessorNode。
 * 在独立的音频线程中处理音频帧，通过 MessagePort 向主线程传递数据。
 *
 * 消息协议（发往主线程）：
 *   { type: "frame", samples: Float32Array }
 *   { type: "level", value: number }        0~1 的 RMS 音量
 *   { type: "silence" }                     静音超时或总时长超限
 *
 * 消息协议（从主线程接收）：
 *   { type: "cancel" }                      停止处理
 */
class AudioCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._speaking = false;
    this._quiet = 0; // 静音累计秒数
    this._samples = 0; // 总采样数
    this._done = false;
    this._bufferSize = 4096;
    this._buffer = new Float32Array(this._bufferSize);
    this._filled = 0;

    this.port.onmessage = (e) => {
      if (e.data?.type === "cancel") this._done = true;
    };
  }

  process(inputs) {
    if (this._done) return false;

    const input = inputs[0]?.[0];
    if (!input || input.length === 0) return true;

    // 把输入填充到固定大小的 buffer，凑满后再发送
    let offset = 0;
    while (offset < input.length) {
      const space = this._bufferSize - this._filled;
      const take = Math.min(space, input.length - offset);
      this._buffer.set(input.subarray(offset, offset + take), this._filled);
      this._filled += take;
      offset += take;

      if (this._filled >= this._bufferSize) {
        const frame = this._buffer.slice();
        // Transfer detaches frame.buffer; retain the length for silence timing.
        const frameLength = frame.length;
        this._samples += frameLength;

        // RMS 音量
        let sum = 0;
        for (let i = 0; i < frame.length; i++) sum += frame[i] * frame[i];
        const rms = Math.sqrt(sum / frame.length);
        const level = Math.min(1, rms * 8);

        this.port.postMessage({ type: "frame", samples: frame }, [
          frame.buffer,
        ]);
        this.port.postMessage({ type: "level", value: level });

        // 静音检测
        if (rms > 0.018) {
          this._speaking = true;
          this._quiet = 0;
        } else if (this._speaking) {
          this._quiet += frameLength / sampleRate;
        }

        const totalSecs = this._samples / sampleRate;
        if (this._quiet >= 1.8 || totalSecs >= 120) {
          this.port.postMessage({ type: "silence" });
          this._done = true;
          return false;
        }

        this._filled = 0;
      }
    }
    return true;
  }
}

registerProcessor("audio-capture-processor", AudioCaptureProcessor);

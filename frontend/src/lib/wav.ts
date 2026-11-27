export function encodeWav(
  chunks: Float32Array[],
  inputRate: number,
  outputRate = 16000,
): ArrayBuffer {
  const frames = chunks.reduce((sum, item) => sum + item.length, 0);
  if (!frames || !Number.isFinite(inputRate) || inputRate <= 0)
    throw new Error("empty_audio");
  const input = new Float32Array(frames);
  let offset = 0;
  for (const chunk of chunks) {
    input.set(chunk, offset);
    offset += chunk.length;
  }
  const length = Math.max(1, Math.floor((frames * outputRate) / inputRate));
  const buffer = new ArrayBuffer(44 + length * 2);
  const view = new DataView(buffer);
  const ascii = (at: number, value: string) =>
    [...value].forEach((char, index) =>
      view.setUint8(at + index, char.charCodeAt(0)),
    );
  ascii(0, "RIFF");
  view.setUint32(4, 36 + length * 2, true);
  ascii(8, "WAVE");
  ascii(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, outputRate, true);
  view.setUint32(28, outputRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  ascii(36, "data");
  view.setUint32(40, length * 2, true);
  const ratio = inputRate / outputRate;
  for (let i = 0; i < length; i++) {
    // Average the source interval when downsampling; interpolate for low-rate devices.
    const start = i * ratio;
    let sample: number;
    if (ratio >= 1) {
      const left = Math.floor(start),
        right = Math.min(
          frames,
          Math.max(left + 1, Math.floor((i + 1) * ratio)),
        );
      let sum = 0;
      for (let j = left; j < right; j++) sum += input[j];
      sample = sum / (right - left);
    } else {
      const left = Math.floor(start),
        fraction = start - left;
      sample =
        input[left] * (1 - fraction) +
        input[Math.min(frames - 1, left + 1)] * fraction;
    }
    sample = Math.max(-1, Math.min(1, sample));
    view.setInt16(
      44 + i * 2,
      Math.round(sample * (sample < 0 ? 32768 : 32767)),
      true,
    );
  }
  return buffer;
}
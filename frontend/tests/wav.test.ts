import { expect, it } from "vitest";
import { encodeWav } from "../src/lib/wav";
it("encodes capture as bounded mono PCM16 WAV at the ASR input rate", () => {
  const data = new Float32Array(48000);
  data.fill(0.5);
  const buffer = encodeWav([data], 48000);
  const v = new DataView(buffer);
  expect(new TextDecoder().decode(buffer.slice(0, 4))).toBe("RIFF");
  expect(v.getUint32(24, true)).toBe(16000);
  expect(v.getUint16(22, true)).toBe(1);
  expect(v.getUint16(34, true)).toBe(16);
  expect(v.getUint32(40, true)).toBe(32000);
  expect(v.getInt16(44, true)).toBeCloseTo(16384, -1);
});

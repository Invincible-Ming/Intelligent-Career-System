/**
 * Change the duration without resampling individual waveforms. Waveform
 * similarity overlap-add aligns short, unpitched slices before crossfading.
 */
export function stretchSpeech(
  context: AudioContext,
  source: AudioBuffer,
  rate: number,
): AudioBuffer {
  if (rate === 1 || source.length < source.sampleRate * 0.02) return source;

  const length = Math.round(source.length / rate);
  const shortest = Math.min(source.length, length);
  const overlap = Math.min(
    Math.round(source.sampleRate * 0.015),
    Math.floor(shortest / 4),
  );
  const hop = Math.min(
    Math.round(source.sampleRate * 0.025),
    Math.floor(shortest / 2),
  );
  const window = hop + overlap;
  const search = Math.round(source.sampleRate * 0.01);
  const stride = Math.max(1, Math.round(source.sampleRate / 12000));
  const output = context.createBuffer(source.numberOfChannels, length, source.sampleRate);
  const inputs = Array.from({ length: source.numberOfChannels }, (_, channel) =>
    source.getChannelData(channel),
  );
  const outputs = inputs.map((_, channel) => output.getChannelData(channel));
  for (const [channel, samples] of outputs.entries())
    samples.set(inputs[channel].subarray(0, window));

  for (let position = hop; position < length; position += hop) {
    const count = Math.min(window, length - position);
    const last = position + count === length;
    const latest = source.length - count;
    // Keep both endpoints anchored to the original waveform so adjacent
    // streamed buffers keep their continuity.
    let start = last ? latest : Math.min(latest, Math.round(position * rate));
    if (!last) {
      start = matchOverlap(inputs[0], outputs[0], position, start, overlap, search, stride, latest);
    }
    for (const [channel, samples] of outputs.entries()) {
      const input = inputs[channel];
      for (let i = 0; i < overlap; i++) {
        const mix = i / (overlap - 1);
        samples[position + i] = samples[position + i] * (1 - mix) + input[start + i] * mix;
      }
      samples.set(input.subarray(start + overlap, start + count), position + overlap);
    }
    if (last) break;
  }
  return output;
}

function matchOverlap(
  input: Float32Array,
  output: Float32Array,
  position: number,
  expected: number,
  overlap: number,
  search: number,
  stride: number,
  latest: number,
) {
  let bestStart = expected;
  let bestScore = -Infinity;
  for (let delta = -search; delta <= search; delta += stride) {
    const start = expected + delta;
    if (start < 0 || start > latest) continue;
    let dot = 0;
    let energy = 0;
    for (let i = 0; i < overlap; i += stride) {
      const sample = input[start + i];
      dot += sample * output[position + i];
      energy += sample * sample;
    }
    if (energy < 1e-10) continue;
    // Prefer the nominal position among equally good matches.
    const score = dot / Math.sqrt(energy) - 1e-5 * Math.abs(delta);
    if (score > bestScore) {
      bestScore = score;
      bestStart = start;
    }
  }
  return bestStart;
}

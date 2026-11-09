import {VoiceConversation} from "./voice.mjs?v=voice-11";
// Component assets are served with "Cache-Control: public", so the paused caption
// change only reaches browsers through a new URL (same convention as index.html).
import {Interviewer} from "./interviewer.mjs?v=voice-11";

// Direct PCM capture avoids browser MediaRecorder codecs and asynchronous transcoding.
export function encodeWav(chunks, inputRate, outputRate = 16000) {
  const frames = chunks.reduce((sum, item) => sum + item.length, 0);
  if (!frames || !Number.isFinite(inputRate) || inputRate <= 0) throw new Error("empty_audio");
  const input = new Float32Array(frames);
  let offset = 0;
  for (const chunk of chunks) { input.set(chunk, offset); offset += chunk.length; }
  const length = Math.max(1, Math.floor(frames * outputRate / inputRate));
  const buffer = new ArrayBuffer(44 + length * 2);
  const view = new DataView(buffer);
  const ascii = (at, value) => [...value].forEach((char, index) => view.setUint8(at + index, char.charCodeAt(0)));
  ascii(0, "RIFF"); view.setUint32(4, 36 + length * 2, true); ascii(8, "WAVE"); ascii(12, "fmt ");
  view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
  view.setUint32(24, outputRate, true); view.setUint32(28, outputRate * 2, true);
  view.setUint16(32, 2, true); view.setUint16(34, 16, true); ascii(36, "data"); view.setUint32(40, length * 2, true);
  const ratio = inputRate / outputRate;
  for (let i = 0; i < length; i++) {
    // Average the source interval when downsampling; interpolate for low-rate devices.
    const start = i * ratio;
    let sample;
    if (ratio >= 1) {
      const left = Math.floor(start), right = Math.min(frames, Math.max(left + 1, Math.floor((i + 1) * ratio)));
      let sum = 0;
      for (let j = left; j < right; j++) sum += input[j];
      sample = sum / (right - left);
    } else {
      const left = Math.floor(start), fraction = start - left;
      sample = input[left] * (1 - fraction) + input[Math.min(frames - 1, left + 1)] * fraction;
    }
    sample = Math.max(-1, Math.min(1, sample));
    view.setInt16(44 + i * 2, Math.round(sample * (sample < 0 ? 32768 : 32767)), true);
  }
  return buffer;
}

function initialize() {
  const record = document.getElementById("record"), clear = document.getElementById("clear");
  const status = document.getElementById("status"), timer = document.getElementById("timer");
  const playback = document.getElementById("playback");
  let limit = 120, stream, context, processor, source, silent, interval, chunks = [], frames = 0;
  let recording = false, starting = false, finishing = false, sequence = 0, audioUrl;
  let voice;
  const interviewer = new Interviewer();
  const post = (type, value) => window.parent.postMessage({isStreamlitMessage:true, type, ...value}, window.location.origin);
  const publish = value => post("streamlit:setComponentValue", {value, dataType:"json"});
  const resize = () => post("streamlit:setFrameHeight", {height:Math.ceil(document.body.scrollHeight + 2)});
  const message = (text, error = false) => {
    status.textContent = text; status.dataset.error = String(error);
    // The avatar already announces the normal phase; keep this line for errors.
    status.hidden = Boolean(voice?.mode && !error); resize();
  };
  const release = async () => {
    clearInterval(interval); interval = undefined;
    if (processor) { processor.onaudioprocess = null; processor.disconnect(); processor = undefined; }
    source?.disconnect(); source = undefined; silent?.disconnect(); silent = undefined;
    stream?.getTracks().forEach(track => track.stop()); stream = undefined;
    const old = context; context = undefined;
    if (old && old.state !== "closed") { try { await old.close(); } catch (_) { /* already closing */ } }
  };
  const reset = () => {
    playback.pause(); playback.removeAttribute("src"); playback.load(); playback.hidden = true;
    if (audioUrl) URL.revokeObjectURL(audioUrl);
    audioUrl = undefined; chunks = []; frames = 0; clear.hidden = true; timer.textContent = "00:00";
  };
  const errorText = error => {
    if (!window.isSecureContext) return "当前地址无法使用麦克风，请改用 localhost、127.0.0.1 或 HTTPS 地址。";
    if (error?.message === "empty_audio") return "还没有录到音频，请开始后说一句话再结束录音。";
    switch (error?.name) {
      case "NotAllowedError": case "PermissionDeniedError": return "麦克风访问被拒绝。请在地址栏的站点权限，以及 macOS「隐私与安全性 → 麦克风」中允许当前浏览器。";
      case "NotFoundError": case "DevicesNotFoundError": return "没有找到可用麦克风，请检查系统的声音输入设备。";
      case "NotReadableError": case "TrackStartError": return "无法读取麦克风。请检查系统输入设备，关闭可能占用它的软件后重试。";
      case "NotSupportedError": return "当前浏览器不支持这套录音接口，请更新浏览器，或上传 WAV 录音。";
      case "AbortError": return "录音启动被中断，请重试。";
      default: return `录音未完成${error?.name ? `（${error.name}）` : ""}，可重试或上传 WAV 录音。`;
    }
  };
  const finish = async () => {
    if (!recording || finishing) return;
    finishing = true; recording = false; record.disabled = true;
    const rate = context.sampleRate;
    await release();
    try {
      const wav = encodeWav(chunks, rate);
      const bytes = new Uint8Array(wav);
      let binary = "";
      for (let i = 0; i < bytes.length; i += 32768) binary += String.fromCharCode(...bytes.subarray(i, i + 32768));
      audioUrl = URL.createObjectURL(new Blob([wav], {type:"audio/wav"}));
      playback.src = audioUrl; playback.hidden = voice.mode; clear.hidden = voice.mode;
      publish({status:"ready", audio:btoa(binary), duration_seconds:frames / rate,
        recording_id:window.crypto?.randomUUID?.() || `${Date.now()}-${Math.random()}`, turn:voice.turn});
      voice.ready();
      if (!voice.mode) message("录音完成。可先试听，再点击下方「转成文字」。");
    } catch (error) { interviewer.set("paused"); message(errorText(error), true); publish({status:"error"}); }
    finally {
      chunks = []; finishing = false; record.disabled = voice.blocked; record.dataset.active = "false";
      record.querySelector("span").textContent = voice.mode ? "开始回答" : "再录一段"; resize();
    }
  };
  const start = async () => {
    if (starting || finishing || voice.blocked || voice.terminal) return;
    voice.cancelSpeech();
    starting = true; record.disabled = true; reset(); const epoch = ++sequence;
    try {
      if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) throw new DOMException("Unavailable", "NotSupportedError");
      const Audio = window.AudioContext || window.webkitAudioContext;
      if (!Audio) throw new DOMException("Unavailable", "NotSupportedError");
      // Use the device's native rate; convert PCM to 16 kHz only after capture.
      context = new Audio(); await context.resume();
      if (epoch !== sequence) return;
      const acquired = await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true, noiseSuppression:true, channelCount:{ideal:1}}});
      if (epoch !== sequence) { acquired.getTracks().forEach(track => track.stop()); return; }
      stream = acquired; source = context.createMediaStreamSource(stream);
      processor = context.createScriptProcessor(4096, 1, 1); silent = context.createGain(); silent.gain.value = 0;
      processor.onaudioprocess = event => {
        if (!recording) return;
        const remaining = Math.floor(limit * context.sampleRate) - frames;
        const data = event.inputBuffer.getChannelData(0);
        const kept = new Float32Array(data.subarray(0, Math.min(data.length, Math.max(0, remaining))));
        if (kept.length) {
          chunks.push(kept); frames += kept.length;
          // Real microphone RMS, not a synthetic progress value.
          let energy = 0;
          for (const sample of kept) energy += sample * sample;
          interviewer.level(Math.sqrt(energy / kept.length) * 9);
        }
        const stopReason = voice.feed(kept, context.sampleRate);
        if (stopReason === "no_speech") {
          recording = false; void release(); chunks = []; frames = 0;
          record.dataset.active = "false";
          publish({status:"idle", turn:voice.turn}); voice.noSpeech(); return;
        }
        if (stopReason === "silence") { void finish(); return; }
        if (remaining <= data.length) void finish();
      };
      source.connect(processor); processor.connect(silent); silent.connect(context.destination);
      recording = true; record.dataset.active = "true"; record.querySelector("span").textContent = "结束回答";
      voice.begin(); interviewer.set("recording");
      publish({status:"recording", turn:voice.turn});
      message(voice.mode ? "请回答。说话后停顿约 1.8 秒，会自动结束并点评；也可以手动结束。" : `正在录音，最多 ${limit} 秒。点击「结束回答」后转写。`);
      interval = setInterval(() => {
        if (!recording || !context) return;
        const seconds = Math.floor(frames / context.sampleRate);
        timer.textContent = `${String(Math.floor(seconds / 60)).padStart(2,"0")}:${String(seconds % 60).padStart(2,"0")}`;
      }, 250);
    } catch (error) {
      recording = false; interviewer.set("paused"); await release();
      message(errorText(error), true); publish({status:"error"});
    } finally { starting = false; record.disabled = voice.blocked; }
  };
  const discard = async notify => {
    ++sequence; recording = false; await release(); reset(); record.dataset.active = "false";
    if (notify) publish({status:"idle", turn:voice.turn});
  };
  voice = new VoiceConversation({start, finish, discard, isRecording:() => recording || starting, message, resize, interviewer,
    refreshSpeech:() => publish({status:"speech_refresh", turn:voice.turn,
      refresh_id:window.crypto?.randomUUID?.() || `${Date.now()}-${Math.random()}`})});
  record.addEventListener("click", () => {
    if (voice.blocked) return;
    voice.cancelSpeech(); if (recording) void finish(); else void start();
  });
  clear.addEventListener("click", () => { reset(); publish(null); message("点击开始后，请允许浏览器使用麦克风。"); });
  window.addEventListener("message", event => {
    if (event.source !== window.parent || event.origin !== window.location.origin || event.data?.type !== "streamlit:render") return;
    limit = Math.min(300, Math.max(5, Number(event.data.args?.max_seconds) || 120));
    void voice.update(event.data.args || {});
    const theme = event.data.theme;
    if (theme) {
      if (theme.base) document.documentElement.dataset.scheme = theme.base;
      document.documentElement.style.setProperty("--bg", theme.secondaryBackgroundColor);
      document.documentElement.style.setProperty("--fg", theme.textColor);
      document.documentElement.style.setProperty("--accent", theme.primaryColor);
      document.documentElement.style.colorScheme = theme.base || "light dark";
      document.documentElement.style.setProperty("--line", theme.base === "dark" ? "#414549" : "#d9dde0");
      document.documentElement.style.setProperty("--error", theme.base === "dark" ? "#f5a49d" : "#ad413a");
    }
    resize();
  });
  window.addEventListener("pagehide", () => { voice.destroy(); ++sequence; recording = false; void release(); });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) return;
    if (voice.mode) void voice.pause(); else if (recording) void finish();
  });
  new ResizeObserver(resize).observe(document.body);
  post("streamlit:componentReady", {apiVersion:1}); resize();
}

if (typeof window !== "undefined") initialize();

// Preferred path: the backend calls the configured TTS provider (offline
// Qwen3-TTS MLX or MiMo cloud) through a short-lived capability URL and the
// iframe just plays the returned WAV. The text leaves the browser, but the
// user's access token never enters this iframe. The provider is chosen on the
// server; this component only sees a URL and never needs to know which one.
// Fallback: installed local Chinese voices only, so a failed synthesis call
// never leaves the interview stuck. macOS "黎潋（高音质）" is Lilian (Premium) / zh_CN.
const PREFERRED_VOICE = /lilian|黎潋|premium|高音质|高品質/i;

// macOS also installs a set of character personas (Eddy/Flo/Grandma/...) that
// report zh-CN as well. They only matter when the pinned voice is unavailable.
const CHARACTER_VOICE = /^(eddy|flo|grandma|grandpa|reed|rocko|sandy|shelley|meijia|sinji)\b/i;

const isChinese = voice => /^(zh|cmn)/i.test(voice.lang);
const isMainland = voice => /^zh[-_]CN$/i.test(voice.lang);

export class PauseDetector {
  constructor() { this.elapsed = 0; this.voiced = 0; this.quiet = 0; }
  feed(samples, rate) {
    const seconds = samples.length / rate;
    let energy = 0;
    for (const value of samples) energy += value * value;
    const speaking = Math.sqrt(energy / Math.max(1, samples.length)) >= 0.012;
    this.elapsed += seconds;
    if (speaking) { this.voiced += seconds; this.quiet = 0; }
    else this.quiet += seconds;
    if (this.voiced >= .3 && this.quiet >= 1.8) return "silence";
    if (this.elapsed >= 15 && this.voiced < .3) return "no_speech";
    return null;
  }
}

export class VoiceConversation {
  constructor(actions) {
    this.actions = actions;
    this.iv = actions.interviewer;  // single state machine for avatar + caption
    this.mode = this.active = this.everStarted = this.busy = this.waiting = this.terminal = false;
    this.turn = 0; this.signature = null; this.speechSequence = 0; this.speechKind = "";
    this.stage = ""; this.speechText = ""; this.speechUrl = "";
    this.speaking = false;
    this.preparing = false; this.fetchController = null; this.refreshTimer = null;
    this.pendingSpeech = null; this.speechTimeout = 315;
    this.ttsAudio = null; this.ttsUrl = null; this.ttsSettle = null;
    this.detector = new PauseDetector();
    this.toggle = document.getElementById("voice_toggle");
    this.read = document.getElementById("speak");
    this.record = document.getElementById("record");
    this.clear = document.getElementById("clear");
    this.toggle.addEventListener("click", () => {
      if (this.active) { void this.pause(); return; }
      this.active = this.everStarted = true; this.controls();
      if (!this.blocked) void this.say(true);
      else {
        const state = this.resumeState();
        this.iv.set(state.phase);
        this.actions.message(state.note);
      }
    });
    this.read.addEventListener("click", () => {
      if (!this.blocked) { this.everStarted = true; this.controls(); void this.say(false); }
    });
    // No voice controls. say() resolves the pinned voice when it starts, and
    // localVoice() already waits for the async voiceschanged event.
  }
  // Local Chinese voices only. The pinned Lilian (Premium) wins; the rest is a
  // fallback ranking so the interview still works if that voice pack is missing.
  voiceList() {
    const synth = window.speechSynthesis;
    if (!synth) return [];
    return synth.getVoices().filter(voice => voice.localService && isChinese(voice)).sort((a, b) => {
      const pa = PREFERRED_VOICE.test(a.name) ? 0 : 1;
      const pb = PREFERRED_VOICE.test(b.name) ? 0 : 1;
      if (pa !== pb) return pa - pb;
      const ca = CHARACTER_VOICE.test(a.name) ? 1 : 0;
      const cb = CHARACTER_VOICE.test(b.name) ? 1 : 0;
      if (ca !== cb) return ca - cb;
      const ma = isMainland(a) ? 0 : 1, mb = isMainland(b) ? 0 : 1;
      if (ma !== mb) return ma - mb;
      return a.name.localeCompare(b.name, "zh-Hans-CN");
    });
  }
  // Always the same interviewer voice; no picker and no persisted preference.
  preferredVoice() { return this.voiceList()[0] || null; }
  // Single source of truth for in-flight work. Both the resume button and
  // every render use it, so they can never disagree about the phase.
  resumeState() {
    if (this.preparing)
      return { phase: "preparing", note: "正在准备面试官的声音，请稍等。" };
    if (this.stage === "processing")
      return { phase: "processing", note: "正在整理你的回答，处理完成后会继续。" };
    if (this.waiting)
      return { phase: "transcribing", note: "已恢复语音面试，转写完成后会继续。" };
    return { phase: "reviewing", note: "已恢复语音面试，当前点评完成后会继续。" };
  }
  get blocked() { return this.busy || this.waiting || this.preparing; }
  controls() {
    const capturing = this.actions.isRecording();
    // After the interview ends there is nothing to continue: keep only 朗读总结.
    this.toggle.hidden = !this.mode || this.terminal;
    this.read.hidden = !this.mode || capturing || this.blocked;
    this.toggle.textContent = this.active ? "暂停面试" : this.everStarted ? "继续面试" : "开始面试";
    this.toggle.dataset.paused = String(this.everStarted && !this.active);
    this.toggle.dataset.primary = String(!this.active);
    this.read.textContent = this.terminal ? "朗读总结" : "重听题目";
    this.read.disabled = this.blocked;
    // One primary action per state: 开始/继续 uses toggle, recording uses record.
    this.record.hidden = this.mode ? (!this.everStarted || this.terminal || this.speaking || this.blocked) : false;
    this.record.disabled = this.blocked;
    this.record.dataset.primary = String(this.mode && capturing);
    this.read.dataset.primary = String(this.terminal);
    if (this.clear) {
      this.clear.disabled = this.blocked;
      if (this.mode) this.clear.hidden = true;
    }
    const timer = document.getElementById("timer");
    if (timer) timer.hidden = this.mode && !capturing;
    if (!this.actions.isRecording()) this.record.querySelector("span").textContent = this.mode ? "开始回答" : "开始录音";
    this.actions.resize();
  }
  stopAudio() {
    // Settle any pending playback promise so serverSay() cannot hang forever
    // when the user pauses, skips a question or closes the tab.
    if (this.ttsSettle) { const settle = this.ttsSettle; this.ttsSettle = null; settle("cancelled"); }
    const audio = this.ttsAudio;
    if (audio) {
      audio.onplay = audio.onended = audio.onerror = null;
      audio.pause();
      audio.removeAttribute("src");
      audio.load();
    }
    if (this.ttsUrl) { URL.revokeObjectURL(this.ttsUrl); this.ttsUrl = null; }
  }
  ttsPlayer() {
    if (!this.ttsAudio) { this.ttsAudio = new Audio(); this.ttsAudio.preload = "auto"; }
    return this.ttsAudio;
  }
  cancelSpeech() {
    ++this.speechSequence;
    this.fetchController?.abort(); this.fetchController = null;
    clearTimeout(this.refreshTimer); this.pendingSpeech = null;
    window.speechSynthesis?.cancel();
    this.stopAudio();
    this.speaking = this.preparing = false;
    this.iv.stopSpeaking();  // cancel/interrupt stops the mouth immediately
    this.controls();
  }
  async pause() {
    this.active = false; this.iv.set("paused"); this.cancelSpeech();
    if (this.actions.isRecording()) await this.actions.discard(true);
    // The caption already says 已暂停; do not repeat it in the status line.
    this.controls();
  }
  async localVoice() {
    const synth = window.speechSynthesis;
    if (!synth || !window.SpeechSynthesisUtterance) return null;
    if (this.preferredVoice()) return this.preferredVoice();
    return await new Promise(resolve => {
      const done = () => { clearTimeout(timeout); synth.removeEventListener("voiceschanged", changed); resolve(this.preferredVoice() || null); };
      const changed = () => { if (this.preferredVoice()) done(); };
      const timeout = setTimeout(done, 2000);
      synth.addEventListener("voiceschanged", changed);
    });
  }
  async say(listenAfter, renewed = false) {
    this.cancelSpeech();
    // Both paths share one sequence guard, so a later render can never finish
    // an earlier prompt. No mouth motion until audio actually starts playing.
    const sequence = this.speechSequence;
    this.preparing = true; this.iv.set("preparing"); this.controls();
    if (this.actions.isRecording()) await this.actions.discard(false);
    if (sequence !== this.speechSequence) return;
    const finish = () => {
      if (sequence !== this.speechSequence) return;
      this.stopAudio();
      this.speaking = this.preparing = false; this.controls();
      if (this.terminal) {
        this.active = false; this.iv.set("done"); this.controls();
        this.actions.message("本次语音面试已结束，可在下方查看反馈。");
      } else if (listenAfter && this.active && !this.blocked && !document.hidden) {
        this.iv.set("listening");
        setTimeout(() => { if (sequence === this.speechSequence && this.active && !this.blocked) void this.actions.start(); }, 350);
      } else { this.iv.set("listening"); this.actions.message("朗读结束，可以点击「开始回答」。"); }
    };
    this.actions.message(this.terminal ? "正在朗读本次练习反馈…" : listenAfter && this.active
      ? "请听题，朗读结束后会自动开始收音。" : "正在朗读当前题目，结束后可手动开始回答。");
    if (this.speechUrl) {
      try {
        await this.serverSay(sequence, finish);
        return;
      } catch (error) {
        if (sequence !== this.speechSequence) return;
        this.stopAudio();
        if (error.message === "tts_http_401" && !renewed && this.actions.refreshSpeech) {
          // Ask Streamlit to mint with its own bearer token; the iframe never
          // receives that token. Resume once the new capability is rendered.
          this.pendingSpeech = {url: this.speechUrl, sequence, listenAfter};
          this.actions.refreshSpeech();
          this.refreshTimer = setTimeout(() => {
            if (sequence !== this.speechSequence || !this.pendingSpeech) return;
            this.pendingSpeech = null;
            void this.localSay(sequence, finish);
          }, 15000);
          return;
        }
        this.actions.message("面试官语音暂不可用，已切换为浏览器本机朗读。", false);
      }
    }
    await this.localSay(sequence, finish);
  }
  // One upstream call for the whole prompt; the provider owns prosody/pacing.
  // The capability URL carries no access token and is bound to this exact text.
  async serverSay(sequence, finish) {
    const controller = new AbortController();
    this.fetchController = controller;
    const deadline = setTimeout(() => controller.abort(), (this.speechTimeout + 10) * 1000);
    let blob;
    try {
      const response = await fetch(this.speechUrl, {
        method: "POST", signal: controller.signal,
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({text: this.speechText}), cache: "no-store",
      });
      if (!response.ok) throw new Error(`tts_http_${response.status}`);
      blob = await response.blob();
    } finally {
      clearTimeout(deadline);
      if (this.fetchController === controller) this.fetchController = null;
    }
    if (sequence !== this.speechSequence) return;
    const audio = this.ttsPlayer();
    this.ttsUrl = URL.createObjectURL(blob);
    const outcome = await new Promise(resolve => {
      this.ttsSettle = resolve;
      audio.onplay = () => {
        if (sequence !== this.speechSequence) return;
        this.preparing = false; this.speaking = true; this.controls();
        this.iv.set(this.terminal || this.speechKind === "feedback" ? "feedback" : "speaking");
      };
      audio.onended = () => resolve("ended");
      audio.onerror = () => resolve("error");
      audio.src = this.ttsUrl;
      void audio.play().catch(() => resolve("error"));
    });
    this.ttsSettle = null;
    if (sequence !== this.speechSequence) return;
    if (outcome !== "ended") throw new Error("tts_playback_failed");
    finish();
  }
  // Browser TTS fallback: one utterance, pinned Lilian (Premium). Newlines
  // are kept so the engine can apply its own paragraph pacing; there is no
  // segment queue and no timer-driven pause anywhere in this module.
  async localSay(sequence, finish) {
    const voice = await this.localVoice();
    if (sequence !== this.speechSequence) return;
    if (!voice) {
      this.preparing = false;
      this.active = false; this.iv.set("paused"); this.controls();
      this.actions.message("没有找到可用的本地中文声音。可先点「开始回答」进行自动转写和点评，或在系统中安装中文语音后重试。", true);
      return;
    }
    const utterance = new SpeechSynthesisUtterance(this.speechText || "本次练习已结束。");
    utterance.voice = voice; utterance.lang = voice.lang;
    utterance.onstart = () => {
      if (sequence !== this.speechSequence) return;
      this.preparing = false; this.speaking = true; this.controls();
      this.iv.set(this.terminal || this.speechKind === "feedback" ? "feedback" : "speaking");
    };
    utterance.onend = () => { if (sequence === this.speechSequence) finish(); };
    utterance.onerror = event => {
      if (sequence !== this.speechSequence || ["canceled", "interrupted"].includes(event.error)) return;
      this.speaking = this.preparing = false;
      this.active = false; this.iv.set("paused"); this.controls();
      this.actions.message("浏览器没有完成朗读，请点击「继续语音面试」重试，或直接开始回答。", true);
    };
    this.utterance = utterance;
    window.speechSynthesis.speak(utterance);
  }
  begin() { this.detector = new PauseDetector(); this.controls(); }
  feed(data, rate) { return this.mode ? this.detector.feed(data, rate) : null; }
  ready() {
    if (!this.mode) return;
    this.iv.set("transcribing");
    this.waiting = true; this.controls(); this.actions.message("已收到你的回答，正在本机转写，随后整理反馈…");
  }
  noSpeech() {
    this.iv.set("listening");
    this.controls(); this.actions.message("暂时没有听到清楚的回答。请点击「开始回答」重试，也可手动结束录音。", true);
  }
  async update(args) {
    this.mode = Boolean(args.voice_mode); this.busy = Boolean(args.busy);
    this.speechText = args.speech_text || ""; this.speechUrl = args.speech_url || "";
    this.speechTimeout = Math.max(25, Math.min(810, Number(args.speech_timeout) || 315));
    this.terminal = Boolean(args.terminal);
    this.speechKind = args.speech_kind || "";
    this.stage = args.stage || "";
    const question = document.getElementById("iv-question");
    if (question) {
      question.textContent = args.question_text || "";
      question.hidden = !args.question_text;
    }
    document.body.dataset.voice = String(this.mode);
    const signature = `${args.turn || 0}:${this.terminal}`;
    if (this.signature !== signature) {
      const first = this.signature === null;
      this.signature = signature; this.turn = args.turn || 0; this.waiting = false;
      this.cancelSpeech(); await this.actions.discard(false);
      this.controls();
      this.iv.set(this.terminal ? "done" : this.stage === "processing" ? "processing" : "idle");
      if (!first && this.mode && this.active && !this.blocked && !document.hidden) void this.say(true);
      else if (this.mode) this.actions.message(this.terminal ? "点击「朗读总结」收听反馈。" : "点击「开始语音面试」，先听题，再回答。");
    }
    if (args.notice) {
      this.waiting = false; this.active = false; this.iv.set("paused"); this.cancelSpeech();
      this.actions.message("这次自动处理未完成，请查看下方提示并重试。", true);
    }
    if (this.pendingSpeech && this.pendingSpeech.url !== this.speechUrl) {
      const pending = this.pendingSpeech;
      clearTimeout(this.refreshTimer); this.pendingSpeech = null;
      if (pending.sequence === this.speechSequence) void this.say(pending.listenAfter, true);
    }
    // Python passes stage="processing" for the whole ASR+review run. Using
    // resumeState() avoids claiming "reviewing" while ASR is still running.
    if (this.blocked) this.iv.set(this.resumeState().phase);
    this.controls();
  }
  destroy() { this.active = false; this.iv.set("paused"); this.iv.destroy(); this.cancelSpeech(); }
}

// Interviewer state machine: the single place that maps a real voice/ASR/review
// phase to the avatar, the caption and the sound bars. No new submit paths.
const PHASES = {
  idle:         { caption: "准备好了，我们就开始", hint: "点击「开始语音面试」，先听题再回答。" },
  preparing:    { caption: "正在准备面试官的声音", hint: "声音准备好后会朗读题目，请稍等。" },
  speaking:     { caption: "请听这一题",         hint: "朗读结束后会自动开始收音。" },
  listening:    { caption: "我在听，你可以开始回答", hint: "说话后停顿约 1.8 秒会自动结束。" },
  recording:    { caption: "慢慢说，说清楚你的思路", hint: "下面的声波跟着你的真实音量变化。" },
  transcribing: { caption: "我在整理刚才的回答",   hint: "正在本机把录音转成文字。" },
  // Streamlit runs ASR and review in one synchronous script run, so the UI
  // cannot reliably show them separately. This phase covers both, honestly.
  processing:   { caption: "我在整理你的回答，稍后给出反馈", hint: "本机转写与点评都在进行中，请稍等。" },
  reviewing:    { caption: "我在结合题目整理反馈", hint: "点评完成后会进入下一题。" },
  feedback:     { caption: "这一题，我们一起回顾一下", hint: "朗读反馈与下一题。" },
  paused:       { caption: "已暂停", hint: "声音与麦克风都已停止。" },
  done:         { caption: "辛苦了，看看这次的练习反馈", hint: "详细评分和参考回答可在下方展开。" },
};

export class Interviewer {
  constructor() {
    this.root = document.querySelector(".interviewer");
    this.caption = document.getElementById("iv-caption");
    this.hint = document.getElementById("iv-hint");  // optional; caption is the only status
    this.bars = [...document.querySelectorAll(".iv-wave span")];
    this.phase = null;
    this.levelTimer = undefined;
    this.set("idle");  // keep DOM, caption and state in sync from the first frame
  }

  // All phase changes go through here; CSS reads [data-phase] for animations.
  set(phase) {
    if (!this.root || !(phase in PHASES) || phase === this.phase) return;
    this.phase = phase;
    this.root.dataset.phase = phase;
    this.caption.textContent = PHASES[phase].caption;
    if (this.hint) this.hint.textContent = PHASES[phase].hint;  // caption is the only status line
    if (phase !== "recording") this.level(0);
  }

  // Stop the mouth on cancel/error/end without claiming a pause that never happened.
  // Back to idle (breathing, no mouth motion) until onstart fires again.
  stopSpeaking() {
    if (this.phase === "speaking" || this.phase === "feedback") this.set("idle");
  }

  // Driven by real PCM RMS from the recorder, never by a timer or fake progress.
  level(value) {
    const normalized = Math.max(0, Math.min(1, value));
    this.bars.forEach((bar, index) => {
      const weight = [0.55, 0.85, 1, 0.8, 0.5][index] || 0.6;
      const height = 6 + normalized * 34 * weight;
      bar.style.height = `${height.toFixed(1)}px`;
    });
  }

  destroy() { this.level(0); }
}

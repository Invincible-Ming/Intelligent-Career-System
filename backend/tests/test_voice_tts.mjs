// node --test tests/test_voice_tts.mjs (no microphone or real audio playback)
import test from 'node:test';
import assert from 'node:assert/strict';
import {VoiceConversation} from '../../frontend/career_ui/audio_recorder/voice.mjs';

const tick = () => new Promise(resolve => setImmediate(resolve));

function setup(fetcher) {
  const elements = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, {
      dataset: {}, hidden: false, disabled: false, textContent: '',
      addEventListener() {}, querySelector: () => ({textContent: ''}),
    });
    return elements.get(id);
  };
  globalThis.document = {getElementById: element, hidden: false, body: {dataset: {}}};
  globalThis.window = {speechSynthesis: {cancel() {}}};
  const players = [];
  globalThis.Audio = class {
    constructor() { players.push(this); }
    async play() {} // Test fires onplay explicitly, just like the real browser.
    pause() {}
    removeAttribute() {}
    load() {}
  };
  globalThis.fetch = fetcher;
  let starts = 0, refreshes = 0;
  const iv = {phase: '', set(phase) { this.phase = phase; }, stopSpeaking() {}, destroy() {}};
  const voice = new VoiceConversation({interviewer: iv, isRecording: () => false,
    discard: async () => {}, start: async () => { ++starts; }, message() {}, resize() {},
    refreshSpeech: () => { ++refreshes; }});
  const args = {voice_mode: true, turn: 0, speech_text: '模拟面试题',
    speech_url: 'https://interview.example/api/speech?ticket=old'};
  return {voice, args, iv, players, elements, starts: () => starts, refreshes: () => refreshes};
}

test('preparation blocks recording; pause aborts fetch without starting microphone', async () => {
  let aborted = false;
  const state = setup((_url, options) => new Promise((_resolve, reject) => {
    options.signal.addEventListener('abort', () => {
      aborted = true; reject(new DOMException('cancelled', 'AbortError'));
    });
  }));
  await state.voice.update(state.args);
  state.voice.active = state.voice.everStarted = true;
  const speaking = state.voice.say(true);
  await tick();
  assert.equal(state.voice.preparing, true);
  assert.equal(state.voice.blocked, true);
  assert.equal(state.elements.get('record').hidden, true);
  assert.equal(state.iv.phase, 'preparing');
  await state.voice.pause();
  await speaking;
  assert.equal(aborted, true);
  assert.equal(state.voice.preparing, false);
  assert.equal(state.starts(), 0);
  assert.equal(state.players.length, 0);
});

test('avatar starts speaking only at playback, and pause prevents automatic recording', async () => {
  const state = setup(async () => ({ok: true, blob: async () => new Blob(['fake wav'])}));
  await state.voice.update(state.args);
  state.voice.active = state.voice.everStarted = true;
  const speaking = state.voice.say(true);
  await tick();
  assert.equal(state.iv.phase, 'preparing');
  assert.equal(state.voice.preparing, true);
  state.players[0].onplay();
  assert.equal(state.iv.phase, 'speaking');
  assert.equal(state.voice.preparing, false);
  await state.voice.pause();
  await speaking;
  assert.equal(state.starts(), 0);
});

test('401 requests one fresh ticket and resumes the same prompt after render', async () => {
  let calls = 0;
  const state = setup(async () => ++calls === 1 ? {ok: false, status: 401}
    : {ok: true, blob: async () => new Blob(['fake wav'])});
  await state.voice.update(state.args);
  state.voice.active = state.voice.everStarted = true;
  await state.voice.say(true);
  assert.equal(state.refreshes(), 1);
  assert.equal(state.voice.blocked, true);
  assert.equal(state.players.length, 0);
  await state.voice.update({...state.args, speech_url: 'https://interview.example/api/speech?ticket=new'});
  await tick();
  assert.equal(calls, 2);
  assert.equal(state.refreshes(), 1);
  assert.equal(state.players.length, 1);
  state.players[0].onplay();
  assert.equal(state.iv.phase, 'speaking');
  await state.voice.pause();
  await tick();
});

test('failed renewed ticket falls back once rather than an endless renewal loop', async () => {
  const state = setup(async () => ({ok: false, status: 401}));
  state.voice.localVoice = async () => null;
  await state.voice.update(state.args);
  await state.voice.say(false);
  await state.voice.update({...state.args, speech_url: 'https://interview.example/api/speech?ticket=new'});
  await tick();
  assert.equal(state.refreshes(), 1);
  assert.equal(state.voice.preparing, false);
  assert.equal(state.iv.phase, 'paused');
  state.voice.destroy();
});

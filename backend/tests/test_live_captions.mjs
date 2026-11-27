import test from 'node:test';
import assert from 'node:assert/strict';
import {LiveCaptions} from '../../frontend/src/lib/live_captions.js';

function setup() {
  const sockets = [], texts = [], states = [];
  class Socket {
    constructor(url) { this.url = url; this.sent = []; this.readyState = 1; this.bufferedAmount = 0; sockets.push(this); }
    send(value) { this.sent.push(value); }
    close() { this.readyState = 3; }
    event(value) { this.onmessage?.({data: JSON.stringify(value)}); }
  }
  const live = new LiveCaptions({Socket, encode: parts => new Uint8Array(parts.reduce((sum, p) => sum + p.length, 0) * 2),
    text: value => texts.push(value), state: value => states.push(value)});
  return {live, sockets, texts, states};
}

test('300 ms packets have 4800 samples at 16 kHz; tail is flushed before end', () => {
  const state = setup();
  state.live.start('https://example.test/live?ticket=short', 16000);
  const socket = state.sockets[0];
  assert.equal(state.live.interval, 300);
  assert.match(socket.url, /^wss:/);
  socket.event({type:'ready'});
  state.live.push(new Float32Array(4800)); state.live.flush();
  assert.equal(socket.sent[0].byteLength, 9600);
  state.live.push(new Float32Array(1600)); state.live.finish();
  assert.equal(socket.sent[1].byteLength, 3200);
  assert.equal(socket.sent[2], '{"type":"end"}');
  socket.event({type:'ended'});
  assert.equal(state.live.socket, null);
});

test('old results and older sequences cannot overwrite current captions', () => {
  const state = setup();
  state.live.start('http://example.test/live', 16000);
  const old = state.sockets[0], oldMessage = old.onmessage;
  old.event({type:'ready'}); old.event({type:'partial', seq:2, text:'当前字幕'});
  old.event({type:'partial', seq:1, text:'过时字幕'});
  assert.equal(state.texts.at(-1), '当前字幕');
  state.live.start('http://example.test/live?new=1', 16000);
  state.sockets[1].event({type:'ready'});
  oldMessage({data:JSON.stringify({type:'partial', seq:5, text:'上一题'})});
  assert.equal(state.texts.at(-1), '');
  state.live.cancel();
});

test('network backpressure closes captions instead of accumulating unbounded audio', () => {
  const state = setup();
  state.live.start('http://example.test/live', 16000);
  const socket = state.sockets[0]; socket.event({type:'ready'});
  socket.bufferedAmount = 64001;
  state.live.push(new Float32Array(4800)); state.live.flush();
  assert.equal(state.live.socket, null);
  assert.match(state.states.at(-1), /完整转写/);
  assert.equal(state.live.frames, 0);
});

test('unsupported websocket does not throw into microphone recording', () => {
  const state = setup();
  state.live.Socket = class {constructor() { throw new Error('Unavailable'); }};
  assert.doesNotThrow(() => state.live.start('http://example.test/live', 16000));
  assert.match(state.states.at(-1), /完整转写/);
  assert.doesNotThrow(() => state.live.finish());
});

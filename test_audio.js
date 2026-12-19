// Run the popup's audio code and worklet with synthetic media. No browser or devices required.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {test} = require('node:test');
const vm = require('node:vm');

function track(label) {
  return {
    label, enabled: true, readyState: 'live',
    getSettings() { return {deviceId: label}; },
    stop() { this.readyState = 'ended'; },
  };
}

function stream(track) {
  return {getTracks: () => [track], getAudioTracks: () => [track]};
}

function popup() {
  const devices = {
    getUserMedia: async ({audio}) => stream(track(audio.deviceId?.exact || 'default')),
    enumerateDevices: async () => [{kind: 'audioinput', deviceId: 'desk', label: 'desk'}],
  };
  const sent = track('outgoing');
  const events = [];
  let processor, relay;
  const context = vm.createContext({
    navigator: {mediaDevices: devices},
    S: {call_id: 'current'}, clearInterval, setTimeout, clearTimeout,
    drawLevel() {}, stopTests() {}, renderStatus() {}, renderReply() {},
    api: () => ({wake: () => events.push('wake'), audio_failed: () => events.push('failed'),
                 speech_started() {}, speech_continues() {}}),
    Audio: class {},
    RTCPeerConnection: class extends EventTarget {
      iceGatheringState = 'complete';
      addTrack() {}
      createDataChannel() { return this.channel = Object.assign(new EventTarget(), {readyState: 'open'}); }
      async createOffer() { return {sdp: 'local'}; }
      async setLocalDescription(offer) { this.localDescription = offer; }
      async setRemoteDescription() {}
      close() { this.channel.onclose?.(); }
    },
    Blob, URL: {createObjectURL: blob => blob, revokeObjectURL() {}},
    AudioContext: class {
      async resume() {}
      async close() {}
      createConstantSource() { return {offset: {}, connect() {}, start() {}}; }
      createMediaStreamSource() { return {connect: node => node}; }
      createMediaStreamDestination() { return {stream: stream(sent)}; }
      audioWorklet = {async addModule(blob) {
        vm.runInNewContext(await blob.text(), {
          sampleRate: 48000,
          AudioWorkletProcessor: class { port = {postMessage: data => relay.port.onmessage({data})}; },
          registerProcessor: (_, Relay) => { processor = new Relay(); },
        });
      }};
    },
    AudioWorkletNode: class {
      constructor() { relay = this; }
      port = {postMessage: data => processor.port.onmessage({data})};
      connect() {}
    },
  });
  for (const script of ['./ui/live.js', './ui/audio.js']) {
    vm.runInContext(fs.readFileSync(require.resolve(script), 'utf8'), context);
  }
  function frame(value) {
    const output = new Float32Array(128);
    processor.process([[new Float32Array(128).fill(value)]], [[output]]);
    return output[0];
  }
  return {context, devices, events, sent, frame};
}

test('a missing selected device stops the probe and offers alternatives without opening them', async () => {
  const {context, devices} = popup();
  const probe = track('default');
  devices.getUserMedia = async () => stream(probe);
  let visible = false;
  devices.enumerateDevices = async () => {
    if (visible) return [{kind: 'audioinput', deviceId: 'desk', label: 'Desk'}];
    visible = true;
    return [];
  };
  const {device, mics} = await context.start(false, 'unplugged');
  assert.equal(device, null);
  assert.deepEqual([...mics], ['Desk']);
  assert.equal(probe.readyState, 'ended');
});

test('identical device names never select a microphone by guesswork', async () => {
  const {context, devices} = popup();
  devices.getUserMedia = () => assert.fail('Unexpected capture');
  devices.enumerateDevices = async () => ['a', 'b'].map(deviceId => ({kind: 'audioinput', deviceId, label: 'Desk'}));
  assert.equal((await context.start(false, 'Desk')).device, null);
});

test('a different device returned for an exact selection is stopped before either route can use it', async () => {
  const {context, devices} = popup();
  const wrong = track('desk');
  wrong.getSettings = () => ({deviceId: 'other'});
  devices.getUserMedia = async ({audio}) => {
    assert.equal(audio.deviceId.exact, 'desk');
    return stream(wrong);
  };
  assert.equal((await context.start(false, 'desk')).device, null);
  assert.equal(wrong.enabled, false);
  assert.equal(wrong.readyState, 'ended');
  assert.ok(vm.runInContext('!peer && !outgoing && !input', context));
});

test('a late microphone belongs to the hung-up call and cannot replace its successor', async () => {
  const {context, devices} = popup();
  let release;
  const stale = track('previous');
  const opening = new Promise(resolve => {
    devices.getUserMedia = () => new Promise(ready => { release = ready; resolve(); });
  });
  const previous = context.start(false, '');
  await opening;
  context.hangUp();
  const current = track('current');
  devices.getUserMedia = async () => stream(current);
  await context.start(false, '');
  release(stream(stale));
  await previous;
  assert.equal(stale.readyState, 'ended');
  assert.equal(current.readyState, 'live');
  context.hangUp();
  assert.equal(current.readyState, 'ended');
});

test('mute silences both tracks, drops buffered speech and cannot trigger a wake', async () => {
  const {context, devices, events, sent, frame} = popup();
  const source = track('desk');
  devices.getUserMedia = async () => stream(source);
  await context.start(false, 'desk');
  assert.equal(frame(1), 1);
  context.rest();
  for (let i = 0; i < 80; i++) frame(1);
  assert.deepEqual(events, ['wake']);
  await context.connect();
  context.setMuted(true);
  assert.ok(!source.enabled && !sent.enabled);
  await context.accept('answer');
  assert.equal(frame(0), 0);
  context.setMuted(false);
  assert.equal(frame(0.25), 0.25);
  context.setMuted(true);
  context.rest();
  for (let i = 0; i < 80; i++) frame(1);
  assert.deepEqual(events, ['wake']);
  context.setMuted(false);
  await context.connect();
  await context.accept('answer');
  assert.equal(frame(0.5), 0.5);
  assert.ok(source.enabled && sent.enabled);
});

test('losing a live microphone ends capture and reports the failure once', async () => {
  const {context, devices, events, sent} = popup();
  const source = track('headset');
  devices.getUserMedia = async () => stream(source);
  await context.start(true, '');
  assert.ok(!source.enabled && !sent.enabled);
  source.onended();
  assert.equal(sent.readyState, 'ended');
  assert.deepEqual(events, ['failed']);
});

test('a ChatGPT data channel closing ends the call, a deliberate disconnect does not', async () => {
  const {context, events, sent} = popup();
  await context.start(false, '');
  await context.connect();
  await context.accept('answer');
  context.rest();
  assert.deepEqual(events, []);
  await context.connect();
  await context.accept('answer');
  vm.runInContext('channel.onclose()', context);
  assert.deepEqual(events, ['failed']);
  assert.equal(sent.readyState, 'ended');
});

test('GPT-Live releases capture immediately and delivers queued terminal events before disconnect', async () => {
  const next = () => new Promise(resolve => setImmediate(resolve));
  for (const last of [{type: 'session.closed', reason: 'expired', usage: {seconds: 120}},
                      {type: 'error', error: {code: 'credit_balance_exhausted'}}]) {
    const {context, devices, events, sent} = popup();
    const source = track('desk');
    devices.getUserMedia = async () => stream(source);
    let release;
    const busy = new Promise(resolve => { release = resolve; });
    const received = [];
    context.window = {pywebview: {api: {live_event(token, event) {
      received.push([token, event]);
      if (event.type === 'session.started') return busy;
    }}}};
    await context.start(false, 'desk');
    await context.connect('call');
    await context.accept('answer');
    const peer = vm.runInContext('peer', context);
    const channel = peer.channel;
    const message = data => channel.dispatchEvent(Object.assign(new Event('message'), {data: JSON.stringify(data)}));
    message({type: 'session.started'});
    await next();
    message(last);
    await next();
    if (last.type === 'error') {
      peer.connectionState = 'failed';
      peer.dispatchEvent(new Event('connectionstatechange'));
      peer.onconnectionstatechange?.();
    }
    channel.readyState = 'closed';
    channel.dispatchEvent(new Event('close'));
    channel.onclose?.();
    assert.equal(source.readyState, 'ended');
    assert.equal(sent.enabled, false);
    assert.deepEqual(events, []);
    assert.equal(received.length, 1);
    release();
    await next();
    assert.deepEqual(JSON.parse(JSON.stringify(received)), [
      ['call', {type: 'session.started'}], ['call', last], ['call', {type: 'local.disconnected'}],
    ]);
    context.hangUp();
  }
});

test('GPT-Live peer failure ends setup even when the channel never opens or closes', async () => {
  const {context, devices, events} = popup();
  const source = track('desk');
  devices.getUserMedia = async () => stream(source);
  context.window = {pywebview: {api: {live_event: (_, event) => events.push(event.type)}}};
  await context.start(false, 'desk');
  await context.connect('call');
  const peer = vm.runInContext('peer', context);
  peer.channel.readyState = 'connecting';
  let finished = false;
  const opening = context.accept('answer').then(() => { finished = true; });
  try {
    await new Promise(resolve => setImmediate(resolve));
    peer.connectionState = 'failed';
    peer.dispatchEvent(new Event('connectionstatechange'));
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(source.readyState, 'ended');
    assert.deepEqual(events, ['local.disconnected']);
    assert.ok(finished);
  } finally {
    context.hangUp();
    await opening;
  }
});

test('a paid sample uses a silent track and never requests microphone access', async () => {
  const {context, devices, events, sent} = popup();
  devices.getUserMedia = () => assert.fail('Unexpected capture');
  await context.startSample();
  await context.connect('sample');
  await context.accept('answer');
  assert.ok(vm.runInContext('!mic && !input && !relay && liveChannel.token === "sample"', context));
  context.hangUp();
  assert.equal(sent.readyState, 'ended');
  assert.deepEqual(events, []);
});

test('GPT-Live drops buffered speech on mute and releases the mic before the final usage report', async () => {
  const {context, devices, events, frame, sent} = popup();
  const source = track('desk');
  devices.getUserMedia = async () => stream(source);
  await context.start(false, 'desk');
  await context.connect('api');
  for (let i = 0; i < 10; i++) assert.equal(frame(1), 0);
  context.setMic(false, true);
  await context.accept('answer');
  assert.ok(!source.enabled && !sent.enabled);
  context.setMic(true);
  assert.equal(frame(0), 0);
  context.stopCapture();
  assert.equal(source.readyState, 'ended');
  assert.equal(sent.enabled, false);
  assert.ok(vm.runInContext("channel.readyState === 'open'", context));
  context.hangUp();
  assert.deepEqual(events, []);
});

test('release during wake sends only what was said while holding the button', async () => {
  const {context, devices, frame} = popup();
  const source = track('desk');
  devices.getUserMedia = async () => stream(source);
  await context.start(true, 'desk');
  context.rest();
  context.setMic(true);
  await context.connect();
  assert.equal(frame(.5), 0);
  context.setMic(false);
  assert.equal(source.enabled, false);
  assert.equal(frame(1), 0);
  await context.accept('answer');
  assert.equal(frame(1), .5);
  assert.equal(frame(1), 0);
  context.setMic(true);
  assert.equal(frame(.25), .25);
});

test('a failed wake cannot feed its held microphone frames to a replacement peer', async () => {
  const {context, frame, events} = popup();
  await context.start(false, 'desk');
  context.rest();
  await context.connect();
  const first = vm.runInContext('peer', context);
  let closed = false;
  first.close = () => { closed = true; };
  for (let i = 0; i < 80; i++) assert.equal(frame(.5), 0);
  context.rest();
  assert.ok(closed);
  for (let i = 0; i < 80; i++) assert.equal(frame(.25), 0);
  assert.deepEqual(events, ['wake']);
  await context.connect();
  await context.accept('answer');
  for (let i = 0; i < 80; i++) assert.equal(frame(0), .25);
  assert.equal(frame(0), 0);
  context.hangUp();
});

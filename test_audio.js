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
  let processor;
  const context = vm.createContext({
    navigator: {mediaDevices: devices},
    api: () => ({wake: () => events.push('wake'), audio_failed: () => events.push('failed')}),
    Audio: class {},
    RTCPeerConnection: class {
      addTrack() {}
      createDataChannel() { return this.channel = {readyState: 'open'}; }
      async createOffer() { return {sdp: 'local'}; }
      async setLocalDescription(offer) { this.localDescription = offer; }
      async setRemoteDescription() {}
      close() { this.channel.onclose?.(); }
    },
    Blob, URL: {createObjectURL: blob => blob, revokeObjectURL() {}},
    AudioContext: class {
      async resume() {}
      async close() {}
      createMediaStreamSource() { return {connect: node => node}; }
      createMediaStreamDestination() { return {stream: stream(sent)}; }
      audioWorklet = {async addModule(blob) {
        vm.runInNewContext(await blob.text(), {
          sampleRate: 48000,
          AudioWorkletProcessor: class { port = {postMessage: () => events.push('wake')}; },
          registerProcessor: (_, Relay) => { processor = new Relay(); },
        });
      }};
    },
    AudioWorkletNode: class {
      port = {postMessage: data => processor.port.onmessage({data})};
      connect() {}
    },
  });
  vm.runInContext(fs.readFileSync(require.resolve('./ui/audio.js'), 'utf8'), context);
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

test('a live data channel closing ends the call, a deliberate disconnect does not', async () => {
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

// Voice: a WebRTC call with Codex, driven from voice.py.
const output = new Audio();
output.autoplay = true;
output.muted = true;
let peer, audio, input, mic, relay, outgoing, channel;
// Sits between the microphone and the call. While the call sleeps it sends silence, keeps the last
// half second, and reports speech; from then on it records, and once the call is back it sends the
// recording, skipping quiet parts until it has caught up with the live microphone.
const RELAY = `
class Relay extends AudioWorkletProcessor {
  constructor() {
    super();
    this.mode = 'live';
    this.muted = false;
    this.queue = [];
    this.floor = 0.01;
    this.energy = 0;
    this.loud = 0;
    this.port.onmessage = ({data}) => {
      if (data === 'mute' || data === 'sleep') {
        this.queue = [];
        this.energy = this.loud = 0;
        if (data === 'sleep') this.mode = 'sleep';
        else this.muted = true;
      } else if (data === 'unmute') this.muted = false;
      else if (data === 'hold') this.mode = 'hold';
      else if (data === 'flow') this.mode = 'flow';
    };
  }
  process([input], [output]) {
    if (this.muted) return true;
    const frame = input[0] || new Float32Array(128);
    const level = Math.sqrt(frame.reduce((sum, value) => sum + value * value, 0) / frame.length);
    const threshold = Math.max(0.015, this.floor * 4);
    this.energy += (level - this.energy) * 0.05;
    if (this.energy < threshold) this.floor += (Math.min(level, 0.05) - this.floor) * (level < this.floor ? 0.05 : 0.0005);
    this.loud = this.energy > threshold ? this.loud + 1 : 0;
    const out = output[0];
    if (this.mode === 'live') {
      out.set(frame);
      return true;
    }
    this.queue.push([frame.slice(), level < threshold]);
    if (this.mode === 'sleep') {
      while (this.queue.length > sampleRate / 256) this.queue.shift();
      if (this.loud * 128 > sampleRate * 0.15) { this.mode = 'hold'; this.port.postMessage('speech'); }
      return true;
    }
    if (this.mode === 'hold') return true;
    for (let skips = 0; skips < 2 && this.queue.length > 1 && this.queue[0][1]; skips++) this.queue.shift();
    out.set(this.queue.shift()[0]);
    if (!this.queue.length) this.mode = 'live';
    return true;
  }
}
registerProcessor('relay', Relay);`;
async function capture(context, deviceId) {
  const stream = await navigator.mediaDevices.getUserMedia({audio: {echoCancellation: true, deviceId}});
  // getUserMedia can finish after hang-up or even after the next call has started.
  if (context !== audio) {
    stream.getTracks().forEach(track => track.stop());
    return;
  }
  input = stream;
  const track = stream.getAudioTracks()[0];
  track.enabled = false;
  return track;
}
async function availableMics(context) {
  const devices = await microphones();
  if (context !== audio || devices.some(device => device.label)) return devices;
  // WebView2 can hide labels until capture is allowed. Never route the probe into the call.
  const probe = await capture(context);
  if (!probe) return [];
  try { return await microphones(); }
  finally { probe.stop(); }
}
function setMuted(muted) {
  if (!outgoing) return;
  // Muting only the input still lets the worklet send audio queued during reconnection.
  outgoing.stream.getAudioTracks()[0].enabled = !muted;
  mic.enabled = !muted;
  relay.port.postMessage(muted ? 'mute' : 'unmute');
}
function audioFailed() {
  hangUp();
  api().audio_failed();
}
// The microphone stays open for the whole call; the connection to Codex comes and goes as the call sleeps.
async function start(muted, micName) {
  hangUp();
  const context = audio = new AudioContext();
  try {
    await context.resume();
    if (context !== audio) return;
    // WebView2 changes device ids between sessions. Only a unique saved label is safe to select.
    const devices = micName ? await availableMics(context) : [];
    if (context !== audio) return;
    const matches = devices.filter(device => device.label === micName);
    if (micName && matches.length !== 1) {
      hangUp();
      return {device: null, mics: devices.map(d => d.label)};
    }
    const track = await capture(context, micName ? {exact: matches[0].id} : undefined);
    if (context !== audio) return;
    mic = track;
    mic.onended = () => { if (context === audio) audioFailed(); };
    const url = URL.createObjectURL(new Blob([RELAY], {type: 'text/javascript'}));
    try { await context.audioWorklet.addModule(url); }
    finally { URL.revokeObjectURL(url); }
    if (context !== audio) return;
    relay = new AudioWorkletNode(audio, 'relay', {outputChannelCount: [1]});
    relay.port.onmessage = () => { if (context === audio && mic.enabled) api().wake(); };
    relay.onprocessorerror = () => { if (context === audio) audioFailed(); };
    outgoing = audio.createMediaStreamDestination();
    const choices = micName ? devices : await microphones();
    if (context !== audio) return;
    setMuted(muted);
    audio.createMediaStreamSource(input).connect(relay).connect(outgoing);
    return {device: mic.label, mics: choices.map(d => d.label)};
  } catch (error) {
    if (context === audio) hangUp();
    throw error;
  }
}
async function connect() {
  relay.port.postMessage('hold');
  const connection = peer = new RTCPeerConnection();
  connection.onconnectionstatechange = () => {
    if (peer === connection && connection.connectionState === 'failed') audioFailed();
  };
  connection.ontrack = ({track}) => {
    if (peer !== connection) return;
    output.srcObject = new MediaStream([track]);
  };
  connection.addTrack(outgoing.stream.getAudioTracks()[0], outgoing.stream);
  channel = connection.createDataChannel('oai-events');
  await connection.setLocalDescription(await connection.createOffer());
  return connection.localDescription.sdp;
}
function disconnect() {
  const connection = peer;
  peer = channel = null;
  connection?.close();
  output.srcObject = null;
  output.muted = true;
}
function rest() {
  relay.port.postMessage('sleep');
  disconnect();
}
async function accept(sdp) {
  const events = channel;
  await peer.setRemoteDescription({type: 'answer', sdp});
  if (events.readyState !== 'open') {
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(Error('Connecting to Codex takes too long.')), 20000);
      events.onopen = () => { clearTimeout(timer); resolve(); };
      events.onclose = () => { clearTimeout(timer); reject(Error('Codex disconnected.')); };
    });
  }
  if (events !== channel) return;
  events.onclose = () => { if (events === channel) audioFailed(); };
  output.muted = false;
  relay.port.postMessage('flow');
}
async function microphones() {
  const devices = await navigator.mediaDevices.enumerateDevices();
  return devices.filter(d => d.kind === 'audioinput' && !['default', 'communications'].includes(d.deviceId))
    .map(d => ({id: d.deviceId, label: d.label}));
}
function hangUp() {
  input?.getTracks().forEach(track => track.stop());
  outgoing?.stream.getTracks().forEach(track => track.stop());
  input = mic = outgoing = relay = null;
  disconnect();
  audio?.close();
  audio = null;
}

// Both connections use the same local microphone, echo cancellation and audio output.
const output = new Audio();
output.autoplay = true;
output.muted = true;
let peer, audio, input, mic, relay, outgoing, channel, stopping = false;
let outputTimer, playing = false, outputCall;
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
    this.quiet = 0;
    this.speaking = false;
    this.meterFrames = 0;
    this.peak = 0;
    this.loud = 0;
    this.port.onmessage = ({data}) => {
      if (data === 'mute' || data === 'discard' || data === 'sleep' || data === 'release') {
        if (data !== 'release') this.queue = [];
        this.loud = this.peak = this.energy = this.quiet = this.meterFrames = 0;
        this.speaking = false;
        if (data === 'release') this.released = true;
        if (data === 'mute') this.muted = true;
        if (data === 'sleep') this.mode = 'sleep';
      } else if (data === 'unmute') this.muted = this.released = false;
      else if (data === 'hold') this.mode = 'hold';
      else if (data === 'flow') this.mode = 'flow';
    };
  }
  process([input], [output]) {
    if (this.muted) return true;
    if (this.released) {
      // The key was released before the sleeping connection came back. Finish only the held audio.
      if (this.mode === 'flow' && this.queue.length) output[0].set(this.queue.shift()[0]);
      return true;
    }
    const frame = input[0] || new Float32Array(128);
    const level = Math.sqrt(frame.reduce((sum, value) => sum + value * value, 0) / frame.length);
    const threshold = Math.max(0.015, this.floor * 4);
    this.energy += (level - this.energy) * 0.05;
    if (this.energy < threshold) this.floor += (Math.min(level, 0.05) - this.floor) * (level < this.floor ? 0.05 : 0.0005);
    this.loud = this.energy > threshold ? this.loud + 1 : 0;
    // Keep an open draft alive while words are still being transcribed.
    this.peak = Math.max(this.peak, level);
    this.meterFrames += frame.length;
    if (this.meterFrames >= sampleRate / 20) {
      this.port.postMessage(this.peak);
      this.peak = this.meterFrames = 0;
    }
    this.quiet = this.loud ? 0 : this.quiet + frame.length;
    if (this.quiet > sampleRate * .16) this.speaking = false;
    if (!this.speaking && this.loud * frame.length > sampleRate * .065) {
      this.speaking = true;
      this.heartbeat = 0;
      this.port.postMessage('onset');
    } else if (this.speaking && this.loud && (this.heartbeat += frame.length) >= sampleRate * .22) {
      this.heartbeat = 0;
      this.port.postMessage('continuing');
    }
    const out = output[0];
    if (this.mode === 'live') return out.set(frame), true;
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

// WebView2 can hide labels until capture is allowed and changes device IDs between sessions.
// Both the local microphone test and a call require a unique match for a saved label.
async function openMicrophone(name, current, own) {
  async function capture(deviceId) {
    const stream = await navigator.mediaDevices.getUserMedia({audio: {echoCancellation: true, deviceId}});
    const track = stream.getAudioTracks()[0];
    track.enabled = false;
    if (!current()) {
      stream.getTracks().forEach(t => t.stop());
      return;
    }
    own(stream);
    return track;
  }

  let choices, deviceId;
  if (name) {
    choices = await microphones();
    if (!current()) return;
    if (!choices.some(d => d.label)) {
      // A probe never reaches WebRTC or the local meter.
      const probe = await capture();
      if (!probe) return;
      try { choices = await microphones(); }
      finally { probe.stop(); }
      if (!current()) return;
    }
    const matches = choices.filter(device => device.label === name);
    if (matches.length !== 1) return {device: null, mics: choices.map(d => d.label)};
    deviceId = {exact: matches[0].id};
  }
  const track = await capture(deviceId);
  if (!track || !current()) return;
  choices ??= await microphones();
  if (!current()) return;
  if (name && (track.label !== name || track.getSettings().deviceId !== deviceId.exact)) {
    track.stop();
    return {device: null, mics: choices.map(d => d.label)};
  }
  return {device: track.label, mics: choices.map(d => d.label)};
}

function audioFailed() {
  const callId = S.call_id;
  hangUp();
  api().audio_failed(callId);
}

async function start(muted, micName) {
  hangUp();
  stopping = false;
  const context = audio = new AudioContext(), callId = S.call_id;
  const current = () => context === audio && !stopping;
  try {
    await context.resume();
    if (!current()) return;
    const opened = await openMicrophone(micName, current, stream => { input = stream; });
    if (!current()) return;
    if (opened.device === null) {
      hangUp();
      return opened;
    }
    mic = input.getAudioTracks()[0];
    mic.onended = () => { if (current()) audioFailed(); };
    if (mic.readyState !== 'live') throw Error('Microphone disconnected.');
    const url = URL.createObjectURL(new Blob([RELAY], {type: 'text/javascript'}));
    try { await context.audioWorklet.addModule(url); }
    finally { URL.revokeObjectURL(url); }
    if (!current()) return;
    relay = new AudioWorkletNode(audio, 'relay', {outputChannelCount: [1]});
    relay.port.onmessage = ({data}) => {
      if (!current()) return;
      if (typeof data === 'number') {
        if (!playing) drawLevel(mic.enabled ? data : 0);
      } else if (mic.enabled && data === 'onset') api().speech_started(callId);
      else if (mic.enabled && data === 'continuing' && S.draft && !S.held) api().speech_continues(callId, S.draft_id);
      else if (mic.enabled && data === 'speech') api().wake();
    };
    outgoing = audio.createMediaStreamDestination();
    relay.onprocessorerror = () => { if (current()) audioFailed(); };
    setMuted(muted);
    audio.createMediaStreamSource(input).connect(relay).connect(outgoing);
    return opened;
  } catch (error) {
    if (context === audio) hangUp();
    throw error;
  }
}

// A paid sample has a silent outbound track. It must never ask for microphone access.
async function startSample() {
  hangUp();
  stopping = false;
  const context = audio = new AudioContext();
  await context.resume();
  if (context !== audio || stopping) return;
  outgoing = context.createMediaStreamDestination();
  const silence = audio.createConstantSource();
  silence.offset.value = 0;
  silence.connect(outgoing);
  silence.start();
}
function setMuted(muted) {
  if (!mic || !outgoing) return;
  // Muting only the physical microphone can leave speech queued on the outgoing track.
  outgoing.stream.getAudioTracks()[0].enabled = mic.enabled = !muted && !stopping;
  relay?.port.postMessage(muted || stopping ? 'mute' : 'unmute');
}
function setMic(enabled, clearBuffer = false) {
  if (!enabled && !clearBuffer && !stopping) {
    if (mic) mic.enabled = false;
    relay?.port.postMessage('release');
  } else {
    if (enabled && clearBuffer) relay?.port.postMessage('discard');
    setMuted(!enabled);
  }
  if (!enabled && !playing) drawLevel(0);
}
function setPlaying(value) {
  if (playing === value) return;
  playing = value;
  renderStatus();
  renderReply();
  // A transport failure during a sample is not a successful end of playback.
  if (!stopping) api().playback(outputCall, value);
}
function stopOutput() {
  output.muted = true;
  setPlaying(false);
  drawLevel(0);
}
function resumeOutput() {
  if (!stopping) output.muted = false;
}
function analyser(context, stream) {
  const meter = context.createAnalyser();
  meter.fftSize = 2048;
  context.createMediaStreamSource(stream).connect(meter);
  const buffer = new Float32Array(meter.fftSize);
  return () => {
    meter.getFloatTimeDomainData(buffer);
    return Math.sqrt(buffer.reduce((n, x) => n + x * x, 0) / buffer.length);
  };
}
function monitorOutput(connection, track, callId) {
  clearInterval(outputTimer);
  const stream = new MediaStream([track]);
  const level = analyser(audio, stream);
  outputCall = callId;
  output.srcObject = stream;
  let last = 0;
  outputTimer = setInterval(() => {
    if (peer !== connection || output.muted || stopping) return;
    const value = output.paused || track.muted || track.readyState !== 'live' ? 0 : level();
    if (value > .002) {
      last = performance.now();
      setPlaying(true);
    } else if (playing && performance.now() - last > 650) {
      setPlaying(false);
      drawLevel(0);
    }
    if (playing) drawLevel(value);
  }, 50);
}

async function connect(liveToken) {
  relay?.port.postMessage('hold');
  const connection = peer = new RTCPeerConnection(), callId = S.call_id;
  if (!liveToken) {
    connection.onconnectionstatechange = () => {
      if (peer === connection && !stopping && connection.connectionState === 'failed') audioFailed();
    };
  }
  connection.ontrack = ({track}) => {
    if (peer === connection && !stopping) monitorOutput(connection, track, callId);
  };
  connection.addTrack(outgoing.stream.getAudioTracks()[0], outgoing.stream);
  channel = liveToken ? attachLive(connection, liveToken) : connection.createDataChannel('oai-events');
  await connection.setLocalDescription(await connection.createOffer());
  if (liveToken && connection.iceGatheringState !== 'complete') {
    await new Promise(resolve => {
      const finish = () => {
        clearTimeout(timer);
        connection.removeEventListener('icegatheringstatechange', check);
        resolve();
      };
      const check = () => { if (connection.iceGatheringState === 'complete') finish(); };
      const timer = setTimeout(finish, 3000);
      connection.addEventListener('icegatheringstatechange', check);
    });
  }
  if (connection !== peer || stopping) throw Error('Call ended.');
  return connection.localDescription.sdp;
}
function disconnect() {
  clearInterval(outputTimer);
  const connection = peer;
  peer = channel = liveChannel = null;
  connection?.close();
  output.srcObject = null;
  stopOutput();
}
function rest() {
  relay?.port.postMessage('sleep');
  disconnect();
}
async function accept(sdp) {
  const events = channel;
  const live = liveChannel?.channel === events ? liveChannel : null;
  await peer.setRemoteDescription({type: 'answer', sdp});
  if (events !== channel || stopping) return;
  if (events.readyState !== 'open') {
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(Error('Voice connection timed out.')), 20000);
      const finish = () => { clearTimeout(timer); resolve(); };
      events.onopen = finish;
      // ICE can fail without a channel close event. attachLive forwards the reason in order.
      if (live) live.stopWaiting = finish;
      else events.onclose = () => { clearTimeout(timer); reject(Error('Voice disconnected.')); };
    });
    if (live) live.stopWaiting = null;
  }
  if (events !== channel || stopping) return;
  events.onclose = live ? null : () => { if (events === channel && !stopping) audioFailed(); };
  output.muted = false;
  relay?.port.postMessage('flow');
}
async function microphones() {
  const devices = await navigator.mediaDevices.enumerateDevices();
  return devices.filter(d => d.kind === 'audioinput' && !['default', 'communications'].includes(d.deviceId))
    .map(d => ({id: d.deviceId, label: d.label}));
}
// Release capture immediately. Leave the data channel up until the final usage report arrives.
function stopCapture() {
  stopping = true;
  liveChannel?.stopWaiting?.();
  stopTests();
  setMic(false, true);
  input?.getTracks().forEach(track => track.stop());
  mic = input = null;
  stopOutput();
}
function hangUp() {
  stopCapture();
  disconnect();
  outgoing?.stream.getTracks().forEach(track => track.stop());
  relay = outgoing = null;
  audio?.close();
  audio = null;
}

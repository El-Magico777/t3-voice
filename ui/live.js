// Only the SDP and the WebRTC data channel cross this bridge. Python owns the API key.
let liveChannel;

function attachLive(connection, token) {
  const channel = connection.createDataChannel('oai-events');
  liveChannel = {channel, token};
  // pywebview invokes bridge methods on separate threads. Preserve wire order.
  let pending = Promise.resolve();
  let disconnected = false;
  function forward(event) {
    pending = pending.then(() => {
      if (liveChannel?.channel !== channel) return;
      return window.pywebview.api.live_event(token, event);
    }).catch(() => {
      if (liveChannel?.channel === channel) audioFailed();
    });
  }
  function lost() {
    if (disconnected || liveChannel?.channel !== channel) return;
    disconnected = true;
    // Stop the mic now. Keep the bridge alive for the final usage report or provider error.
    stopCapture();
    forward({type: 'local.disconnected'});
  }
  channel.addEventListener('message', ({data}) => {
    if (disconnected) return;
    try { forward(JSON.parse(data)); }
    catch { lost(); }
  });
  channel.addEventListener('close', lost);
  channel.addEventListener('error', lost);
  connection.addEventListener('connectionstatechange', () => {
    if (connection.connectionState === 'failed') lost();
  });
  return channel;
}

function sendLive(token, event) {
  if (liveChannel?.token !== token || liveChannel.channel.readyState !== 'open') {
    throw new Error('GPT-Live is disconnected.');
  }
  liveChannel.channel.send(JSON.stringify(event));
}

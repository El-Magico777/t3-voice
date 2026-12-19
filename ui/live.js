// Only the SDP and the WebRTC data channel cross this bridge. Python owns the API key.
let liveChannel;

function attachLive(connection, token) {
  const channel = connection.createDataChannel('oai-events');
  liveChannel = {channel, token};
  // pywebview invokes bridge methods on separate threads. Preserve wire order.
  let pending = Promise.resolve();
  function forward(event) {
    pending = pending.then(() => {
      if (liveChannel?.token !== token) return;
      if (event.type === 'local.disconnected') liveChannel = null;
      return window.pywebview.api.live_event(token, event);
    }).catch(() => connection.close());
  }
  channel.addEventListener('message', ({data}) => {
    try { forward(JSON.parse(data)); }
    catch { forward({type: 'local.disconnected'}); }
  });
  channel.addEventListener('close', () => forward({type: 'local.disconnected'}));
  channel.addEventListener('error', () => forward({type: 'local.disconnected'}));
  connection.addEventListener('connectionstatechange', () => {
    if (connection.connectionState === 'failed') forward({type: 'local.disconnected'});
  });
  return channel;
}

function sendLive(token, event) {
  if (liveChannel?.token !== token || liveChannel.channel.readyState !== 'open') {
    throw new Error('GPT-Live is disconnected.');
  }
  liveChannel.channel.send(JSON.stringify(event));
}

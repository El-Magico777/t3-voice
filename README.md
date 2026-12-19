# T3 Voice

> **Unofficial.** T3 Voice is a community project. The T3 Code team does not make, endorse or support it.

<p align="center"><img src="images/listening-dark.png" width="300" alt="T3 Voice during a call, dark"> &nbsp; <img src="images/listening-light.png" width="300" alt="T3 Voice during a call, light"></p>

<p align="center"><a href="images/intro.mp4"><img src="images/intro-poster.png" width="720" alt="Earlier version of T3 Voice in a real T3 Code thread"></a><br><a href="images/intro.mp4">▶ Watch the original demo (66 s, with sound and an earlier popup)</a></p>

Talk to the agent in your existing T3 Code thread. Type `/voice`, speak, check the words in the popup and hear the reply. The selected thread keeps its own context and does the work.

## Quick start

You need Windows 10 or 11, T3 Code on this PC with its `t3` command and MCP server, and [uv](https://docs.astral.sh/uv/). For the default connection, install the Codex CLI and use a ChatGPT plan that includes Codex. You can also use the [direct API connection](#optional-gpt-live-12-api).

1. **Install.**

   ```powershell
   git clone https://github.com/El-Magico777/t3-voice.git
   cd t3-voice
   powershell -ExecutionPolicy Bypass -File install.ps1
   ```

2. **Call a thread.** In any T3 thread, type `/voice`.
3. **First call only.**
   - T3 opens a page that asks you to approve **T3 Voice**. Paste the sign-in code from the clipboard, choose the access mode your threads use and approve.
   - Open the gear, choose **Usage → ＋ Add account**, enter a name, and sign in to ChatGPT. Then choose **Call back**.

Future calls use the connection you selected. An older T3 link may need fresh approval if its permission to send messages is unclear. If the link expires or the local T3 server changes address, you will be asked to link again.

**Upgrading an existing copy?** Run `uv sync --locked` in the updated project folder and restart the popup. Keep the same T3 installation while the popup is running. Close the popup before switching installations.

### Call from a T3 action or shortcut

You can start or switch a call without sending a prompt, even while the agent is busy. In **Settings → Projects → Actions**, add an action named **Call thread**. Use **Default actions** to share it across projects on this Windows machine. Replace the example path with the full path to your copy of T3 Voice.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "C:\Tools\t3-voice\start.ps1"
```

Run **Call thread** from the thread's Actions menu or assign it a keyboard shortcut. T3 passes the thread ID to the launcher. Switching tabs leaves the call where it is until you run the action again.

For the action alone, clone the repository and run `uv sync --locked` in its folder. You can skip the skill installer and follow the first-call sign-in steps above.

## Using T3 Voice

<table>
<tr>
<td align="center" valign="top"><img src="images/draft.png" width="240" alt="A speech draft with a countdown"><br><b>Review</b><br>Add a correction or cancel before the countdown ends.</td>
<td align="center" valign="top"><img src="images/thinking.png" width="240" alt="T3 acknowledged the message"><br><b>Steer</b><br>Keep talking while the agent works.</td>
<td align="center" valign="top"><img src="images/question.png" width="240" alt="A choice question from the agent"><br><b>Answer</b><br>Say your choice or click it.</td>
</tr>
</table>

- **While you talk**, the popup shows the project, thread and words it heard. The level meter follows the microphone or the audio being played.
- **Before sending**, pause to see a countdown. Keep talking to extend it, or use **Send now** or **Cancel**. Muting, hanging up and switching threads discard unsent words. Once the app has submitted a message, the action cannot be undone here.
- **While T3 works**, the microphone can stay open. Look for **Received by T3** or **Queued in T3**. Speak again to steer the running task. If receipt is uncertain, check the thread before repeating yourself.
- **When T3 asks**, speak your answer or pick a choice. Voice input pauses for approvals, secrets and requests that cannot safely be answered here. Respond in T3 and leave the call open.
- **When T3 replies**, start speaking or use **Stop audio** to interrupt. **Replay** uses the last answer in this call. Long replies get a short extract. **Open T3** takes you to the original. After **Wait for T3**, the popup marks the answer as slow and keeps following it while the call remains open. The quiet hang-up timer applies again.
- **Switch threads** by clicking the title or running `/voice` in another thread. A switch ends the old voice session. An earlier answer stays in its own thread.
- **Call a side chat** by selecting its indented row under one of the 15 most recent open threads. If the parent is missing, run `/voice` in the side chat. The picker will label the selected chat **Side chat**.
- **Hang up** with the red button. T3 keeps working. [**Call back**](images/hung-up.png) starts a fresh call to the same thread. Close the popup with ✕.
- The popup stays on top and reopens where you left it. It can take focus when you edit a field. Windows media players that the call paused resume after hang-up.

> **Mind the microphone.** The selected voice service receives audio before you see a transcript. Cancel prevents forwarding to T3. It cannot retract audio already sent to the service. In a shared space, use push-to-talk.

### Show the agent one window

During a call, you can send a screenshot even when your microphone is muted. A spoken message is optional.

- **Camera button** — Choose an open window. You can send it immediately or speak first. Any words already in the popup stay with the picture.
- **Point & talk** — Enable this shortcut under **Settings → Conversation**. Point at a spot in the actual window and tap **Ctrl+Alt+P** to mark it with a red ring. To add speech, hold the keys for a quarter of a second, then speak while holding them. Release to pause the microphone and review. Use **Hold to talk** to add more words.

Choosing a picture stops the countdown. Click the preview to enlarge it and check the whole window, any words and the destination. Click the camera again to replace the picture and keep your words. **Cancel** clears both. Only **Send image** or **Send to T3** submits the draft. If more words arrive during the click, review them and click again. Muting, hanging up or switching threads discards an unsent draft.

T3 Voice holds one image in memory. It never falls back to the desktop, records video or saves screenshots in the debug log. Windows can capture parts of the chosen window that other windows cover. **After sending, T3 keeps the image as a normal attachment** and the selected agent can process it. Both voice connections use the same path. The voice service receives audio, and the screenshot goes to T3 separately. The agent needs image support to interpret it.

Window capture needs Windows Graphics Capture and a local T3 server with attachment support. If a window is minimized, protected or unavailable, restore it or choose another. You can still talk without a picture.

### Settings

<img src="images/settings.png" width="300" align="right" alt="Conversation settings">

**Sound** lets you choose a microphone and voice. Hang up for a local microphone test and voice samples. A missing or ambiguous saved microphone stops setup. Choose an available device or **Windows default**, then call back. WebView2 may need a brief disabled probe to reveal device names. No probe audio goes to the call. A ChatGPT voice change applies to the whole signed-in account after confirmation. The previous local voice preference is ignored. If the catalog is unavailable, check your voice in ChatGPT. The API voice is independent. A paid sample asks first and uses a silent input track. New voice and microphone selections apply on the next call.

**Conversation** controls how long to wait before sending (3 seconds), hanging up after quiet (2 minutes) and marking a task as slow (3 minutes). On the ChatGPT route, **Sleep when quiet** disconnects voice after 15 quiet seconds or on mute. The local microphone stays open while sleeping unless muted or waiting for push-to-talk. Speech in the room can wake the call. The popup buffers speech while reconnecting. Mute stops both tracks and clears buffered audio. The API route offers separate reply timing and paid **Standby**.

- Enable **Push to talk** to use **Hold to talk** or hold **Ctrl+Alt+Space**. Release to finish your sentence. Mute to discard it.
- Enable **Thread picker** to open the picker with **Ctrl+Alt+V** while the popup is running. The shortcut never guesses which project to call.
- **Debug log** is off by default. **Log on** stays visible while enabled. The log records technical events, timestamps, text lengths and error categories. It excludes speech, messages, credentials, thread IDs and pictures. Turning it off leaves earlier entries in place. Older versions could write transcripts or service errors, so keep old logs private.

**Usage** selects the account or connection. **Switch on limit** is off by default. Enable it to try each signed-in ChatGPT account once if the selected account reaches its usage limit. Temporary rate limits end the call. The app never switches to the paid API on its own.

**Appearance** selects the light or dark version of each built-in T3 theme.

<br clear="right">

### Optional GPT-Live-1.2 API

<img src="images/api.png" width="300" align="right" alt="API connection and local budget controls">

**ChatGPT plan** is the default connection and requires a plan with Codex access. It requires no API key. The subscription route uses the voice model supplied by Codex. For a direct API call, hang up and open **Usage → Voice connection → GPT-Live-1.2 API**. A ChatGPT sign-in in Codex is optional for this route. Direct voice is experimental. A successful connection alone does not confirm playback.

1. Check [OpenAI's API credit terms](https://help.openai.com/en/articles/20001626-api-credits-benefit-for-eligible-chatgpt-subscriptions) and the [receiving organization's credit balance](https://platform.openai.com/settings/organization/billing/credit-grants) before using an API key. The key's organization pays for these sessions.
2. [Create a project API key](https://platform.openai.com/api-keys) in that organization. Choose **Set API key** and paste the key into the Windows password field. The key stays in Windows Credential Manager. Removing it here removes the local copy. Revoke the key on the OpenAI platform if needed.
3. Set **Monthly stop** and **Warn at**. The initial local budget is $10 with a warning at 80%. Set it to $0 to block calls and samples. Check [OpenAI limits](https://platform.openai.com/settings/organization/limits) separately. The popup cannot enforce an organization-wide spending cap.
4. Choose **Call back**. The API choice persists, including for later `/voice` launches. To return to the subscription, hang up and select **ChatGPT plan**.

The popup estimates T3 Voice usage on this PC for the local calendar month in USD. Your credit grant can follow a different billing cycle and other apps may share it. Purchased credits can be used after promotional credits run out. The estimate excludes your T3 agent and other apps. Delayed reports and shutdown time can cause an overrun.

The [audio rates](https://developers.openai.com/api/docs/pricing) used for the estimate are $0.05 per active minute and $0.02 per standby minute. The initial 15 seconds of [WebRTC billing](https://developers.openai.com/api/docs/guides/voice-latency-cost?api=live) count towards the running duration.

**Standby** is off by default. When enabled, it waits for speech and returns to the lower rate after 15 quiet seconds. If an answer arrives during standby, press **Replay** and say one word to wake the call. The wake word stays out of T3. Muting alone does not pause billing. Hang up to stop the session.

<br clear="right">

## Install by hand

You can set up the launcher manually.

1. Run `uv sync --locked` in this folder.
2. Copy `skills/voice/SKILL.md` to `%USERPROFILE%\.codex\skills\voice\SKILL.md` (Codex) or `%USERPROFILE%\.claude\skills\voice\SKILL.md` (Claude Code).
3. In the copy, replace `<T3 Voice folder>` with the full path of this folder.

Without the skill, start a call with `start.ps1 -ThreadId <thread id>` from this folder.

You can also create the T3 sign-in code yourself in T3 under Settings → Sharing & access. The next call asks again once approval expires.

## How it works

The same popup and T3 agent handle both connections.

- `popup.py` hosts `ui/popup.html` in WebView2. It grants microphone access only to the local popup during call setup or a requested local test. `ui/audio.js` handles WebRTC, echo cancellation and audio playback. A local audio worklet meters the microphone and briefly buffers speech during a Codex wake-up.
- `voice.py` uses `codex app-server` and realtime v3 for ChatGPT. `live.py` and `ui/live.js` connect directly to GPT-Live-1.2 with client delegation and session recording disabled. Only Python receives the API key. `spending.py` tracks estimated voice costs. `windows_controls.py` handles keyboard shortcuts and credentials.
- `conversation.py` owns the draft, send timer and playback controls. A provider handoff never submits an additional message. The popup shows **Speaking** only when audio is playing.
- `window_capture.py` reads one window frame and optionally marks the pointer. The popup previews the same PNG that the attachment route sends. A failed upload never falls back to sending the words alone.
- `t3_call.py` uses the authorized T3 MCP connection. `t3_thread_send` in auto mode starts or steers a turn. Ordinary answers go to a specific pending question. The app follows the acknowledged run, sends completed progress to the voice as background context and speaks the result. Long answers are shortened locally. The voice may paraphrase. Check T3 for precise instructions, numbers and code.
- `voice_cli.py` runs the local T3 and Codex commands with provider credentials removed from the child environment. The T3 CLI looks up the launch target and copies a sign-in code when needed. All messages, answers and attachments use the authorized MCP connection.
- `t3_link.py` restricts T3 requests to the current loopback server without redirects or proxies. The app checks the thread and approved mode before opening audio and again before each submission. Permission and secret requests stay in T3. The selected agent keeps its own model, tools and permissions.

<details>
<summary><b>Data on disk</b></summary>

The app saves local files in `%LOCALAPPDATA%\T3 Voice`.

| Path | Contents |
| --- | --- |
| `accounts\<name>\` | `CODEX_HOME` for each account, including its ChatGPT sign-in (`auth.json`) |
| `account.txt` | The selected account |
| `thread.json` | The latest `/voice` request from `start.ps1` |
| `t3-link.json` | The local T3 address, MCP access token, expiry and permission to send messages |
| `settings.json` | Your settings |
| `usage.json` | Local month and estimated API spend in integer units, without transcripts or account details |
| `position.json` | Where the popup was last dragged |
| `voice.log` | Technical events and text lengths while **Debug log** is on. Older entries can contain private text. |

Protect this directory. The Codex and T3 sign-in files can contain plain-text credentials. The optional OpenAI API key is stored separately in Windows Credential Manager.

</details>

## Limitations

- Windows only.
- The subscription connection uses experimental Codex app-server APIs. T3 interfaces and available voice features can change.
- One call at a time, with one thread.
- Voice audio goes to OpenAI. Sent messages and replies remain in T3 even with debug logging off.

## Offline checks

On Windows with uv and Node.js installed, run the following from the project folder.

```powershell
uv sync --locked
uv run --locked python -m unittest -v
node --test test_audio.js
```

These tests simulate T3 and the voice services and use synthetic audio. They require no microphone, API credits or live thread. See the [manual call checks](docs/manual-checks.md) for what still needs a real call.

## License

MIT

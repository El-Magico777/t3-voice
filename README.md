# T3 Voice

> **Unofficial.** T3 Voice is a community project. It is not made, endorsed or supported by the T3 Code team.

<p align="center"><img src="images/listening-dark.png" width="300" alt="T3 Voice during a call, dark"> &nbsp; <img src="images/listening-light.png" width="300" alt="T3 Voice during a call, light"></p>

<p align="center"><a href="images/intro.mp4"><img src="images/intro-poster.png" width="720" alt="Intro video: T3 Voice in a real T3 Code thread"></a><br><a href="images/intro.mp4">▶ Watch the intro (66 s, with sound)</a></p>

Talk to your T3 Code agent. Type `/voice` in a thread, and a small popup calls that thread. Say what you want, and the voice tells you the agent's answer. Everything you say lands in the T3 chat as a message, so the thread keeps the whole conversation.

T3 Voice runs on Windows and uses Codex realtime voice through your own ChatGPT subscription. The voice model only listens and speaks. Your T3 agent does the work.

## Quick start

You need Windows 10 or 11, T3 Code with its `t3` command, the Codex CLI with a ChatGPT plan that includes Codex, and [uv](https://docs.astral.sh/uv/).

1. **Install.**

   ```powershell
   git clone https://github.com/El-Magico777/t3-voice.git
   cd t3-voice
   powershell -ExecutionPolicy Bypass -File install.ps1
   ```

2. **Call a thread.** In any T3 thread, type `/voice`.
3. **First call only.**
   - T3 opens a page that asks you to approve **T3 Voice**. A sign-in code is already on your clipboard: paste it, choose the same access mode that your threads use, and approve.
   - Open the settings with the gear, choose **＋ Add account**, enter a name, and sign in to ChatGPT. Then choose **Call back**.

That's it. From now on, `/voice` starts talking straight away.

### Call from a T3 action or shortcut

You can start or switch a call without sending a prompt, even while the agent is busy. In **Settings → Projects → Actions**, add an action named **Call thread**. Use **Default actions** to share it across projects on this Windows machine. Replace the example path with the full path to your copy of T3 Voice.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "C:\Tools\t3-voice\start.ps1"
```

Run **Call thread** from the thread's Actions menu or assign it a keyboard shortcut. T3 passes the thread ID to the launcher. Switching tabs leaves the call where it is until you run the action again. The popup keeps using the T3 command it started with. Close the popup before switching T3 installations.

If you only want the action, clone the repository and run `uv sync --locked` in its folder. You can skip the skill installer and follow the first-call sign-in steps above.

## Using T3 Voice

<table>
<tr>
<td align="center"><img src="images/listening-dark.png" width="240" alt="Listening"><br><b>Listening</b><br>Talk. A short pause sends what you said.</td>
<td align="center"><img src="images/thinking.png" width="240" alt="Thinking"><br><b>Thinking</b><br>Your agent works. You can keep talking to steer it.</td>
<td align="center"><img src="images/hung-up.png" width="240" alt="Hung up"><br><b>Hung up</b><br>Call back the same thread, or close with ✕.</td>
</tr>
</table>

- **Mute** with the microphone button. This also discards audio waiting for the voice connection to return. Words already transcribed can still reach T3. **Hang up** with the red button. Work your agent already started carries on.
- **Interrupt** an answer that is being told by simply talking.
- **Switch threads** by clicking the title and picking one of your open threads, or with `/voice` in another thread. You can also ask your agent to move the call; it confirms the thread first. After a switch, T3 Voice says which thread you are talking to.
- Videos and music that play on the PC pause during a call and resume when it ends.
- The popup stays on top, never steals keyboard focus, and reopens where you dragged it.
- After two quiet minutes (a setting) the popup says it will hang up, and does.

> **Mind the microphone.** Everything the microphone hears goes to your T3 agent as a message, including other people in the room or a video playing nearby. Mute or hang up when you are not talking to T3.

### Settings

<img src="images/settings.png" width="300" align="right" alt="Settings panel">

The gear opens the settings.

- **Account.** Choose, add or remove a Codex account. With several accounts, T3 Voice switches to the next one when one hits its usage limit.
- **Appearance, Light theme, Dark theme.** Match T3 Code's built-in themes: T3 Code, T3 Chat, Grove, Ocean, Ember and Iris.
- **Send after silence** (default 3 s). How long a pause ends what you say.
- **Hang up after quiet** (default 2 min). How long the call stays open without speech.
- **Wait for T3** (default 3 min). After this, a slow answer stays in T3 and the popup keeps listening.
- **Sleep when quiet** (beta, default off). An open call uses your limit even in silence or while muted. With this on, the call sleeps after 15 quiet seconds or when you mute, and wakes as soon as you talk. What you say while it reconnects is recorded and sent, so you don't have to repeat it. Voices in the room can wake it too.
- **Voice** and **Microphone** apply from the next call. If the selected microphone is missing or several devices share its name, choose another microphone or **Windows default** and call back.

<br clear="right">

## Install by hand

If you prefer not to run `install.ps1`:

1. Run `uv sync` in this folder.
2. Copy `skills/voice/SKILL.md` to `%USERPROFILE%\.codex\skills\voice\SKILL.md` (Codex) or `%USERPROFILE%\.claude\skills\voice\SKILL.md` (Claude Code).
3. In the copy, replace `<T3 Voice folder>` with the full path of this folder.

Without the skill, start a call with `start.ps1 -ThreadId <thread id>` from this folder.

You can also create the T3 sign-in code yourself, in T3 under Settings → Sharing & access. The approval lasts 30 days. T3 Voice asks again if it expires or the local T3 server address changes.

## Details

<details>
<summary><b>How a call behaves</b></summary>

- **End of a sentence.** What you said is sent after **Send after silence** without new words. The voice model's own judgement that you finished is ignored, because it fires on short thinking pauses and splits sentences.
- **Talking while T3 works.** Your words go to the running turn at once, in `auto` mode, as if you pressed Enter in T3: they steer the running turn, or start a new turn if the thread is idle.
- **When T3 asks for input.** If the command waiting for a reply reports that T3 needs your input, the call ends and the popup tells you to check the thread. Respond there, then choose **Call back**.
- **The voice is a teller, not a reader.** As in Codex's own voice mode, the voice may acknowledge what you ask in a few words and tells the agent's final answer in its own words; it keeps the points but not every word. Messages the agent writes while it works are given to the voice as background, so you can ask how it is going. Each message you send starts with `[Voice call via speech-to-text]`, so the agent knows words may be misheard.
- **Long or slow answers.** An answer over about 4,000 bytes is not spoken; the popup shows "Long answer is in T3". If T3 needs longer than **Wait for T3**, the popup shows "Answer is in T3" and keeps listening.
- **Other sound on the PC.** Apps that show up in Windows' media controls, such as a browser tab, Spotify or Media Player, pause when the call starts listening and resume when it ends. They stay paused through a thread switch. Anything you resume or close yourself during the call is left alone.
- **Sleeping (beta).** With **Sleep when quiet** on, the call sleeps after 15 quiet seconds or as soon as you mute. Speech wakes it, and so do unmuting and an answer that is ready to be told. Waking takes one to three seconds, but you can talk straight away. If a wake hears no words within 5 seconds, the call goes back to sleep. Any voice in the room can wake it, so mute when others are talking.
- **Access modes.** T3 Voice checks your approved access mode before opening the microphone and checks the thread's mode again before sending speech through the local T3 command. If the check fails, the call ends. Steering uses the approved T3 connection directly. An older link may need approval once more if T3 Voice cannot tell whether it grants permission to send messages.

</details>

<details>
<summary><b>How it works</b></summary>

- `voice.py` starts `codex app-server` for the chosen account and opens a realtime v3 session with client-managed handoffs. The WebRTC call runs inside the popup in WebView2. `audio.js` handles the microphone, echo cancellation and playback.
- Sleeping stops the realtime session with `thread/realtime/stop` and waking starts a new one on the same voice thread. The microphone and `codex app-server` stay open. An audio worklet sits between the microphone and the call. While the call sleeps, it detects speech and keeps the last half second of audio. It records what is said during the reconnect and sends the recording first, skipping quiet parts until it has caught up. The conversation itself lives in the T3 thread, so nothing is lost.
- Other media is paused and resumed through Windows' media controls (`Windows.Media.Control`).
- A finished sentence goes to T3 with `t3 thread send --wait --json`. While T3 works, the app reads the thread's finished agent messages through T3's MCP server (`t3_thread_read`) and gives them to the voice with `thread/realtime/appendText` as developer notes. The final answer is told with `thread/realtime/appendSpeech`.
- Words spoken while T3 works go through T3's MCP server (`t3_thread_send`, mode `auto`). The app signs in to that server with T3's MCP OAuth flow, because the `t3` command always queues.

</details>

<details>
<summary><b>Data on disk</b></summary>

All data lives in `%LOCALAPPDATA%\T3 Voice`:

| Path | Contents |
| --- | --- |
| `accounts\<name>\` | `CODEX_HOME` for each account, including its ChatGPT sign-in (`auth.json`) |
| `account.txt` | The selected account |
| `thread.json` | The latest `/voice` request from `start.ps1` |
| `t3-link.json` | The local T3 address, MCP access token, expiry and confirmation of permission to send messages |
| `settings.json` | Your settings |
| `position.json` | Where the popup was last dragged |
| `voice.log` | Diagnostic events with timestamps, text lengths, connection changes and error categories |

The sign-in files contain credentials in plain text, protected by your Windows account. Keep this folder private. Older versions wrote transcripts and raw service errors to `voice.log`. Upgrading leaves existing entries in place.

</details>

## Limitations

- Windows only.
- It uses experimental Codex app-server APIs (realtime v3) and T3 Code interfaces that may still change.
- One call at a time, with one thread.
- Your voice goes to OpenAI for speech recognition and speech.

## License

MIT

# T3 Voice

> **Unofficial.** T3 Voice is a community project. It is not made, endorsed or supported by the T3 Code team.

Talk to a T3 Code thread. T3 Voice is a small Windows popup that opens a Codex realtime voice session on your own ChatGPT subscription. It passes what you say to one T3 thread and reads that thread's answer aloud.

The voice model has no tools and does no work itself. It listens and hands your words to the T3 thread. When the T3 agent answers, it reads the answer aloud. Everything you say appears in the T3 chat as an ordinary message, together with the agent's answer.

## Requirements

- Windows 10 or 11 with the Microsoft Edge WebView2 runtime (included in Windows 11)
- T3 Code, running, with its `t3` command installed
- The Codex CLI (`codex` on `PATH`) and a ChatGPT plan that includes Codex
- [uv](https://docs.astral.sh/uv/). It installs the right Python version for you.

## Install

```powershell
git clone https://github.com/El-Magico777/t3-voice.git
cd t3-voice
powershell -ExecutionPolicy Bypass -File install.ps1
```

`install.ps1` is short: it runs `uv sync` and copies the `/voice` skill, with this folder's path filled in, into Codex and Claude Code when they are installed. Run it again if you move the folder.

**Or install by hand:** run `uv sync`, then copy `skills/voice/SKILL.md` to `%USERPROFILE%\.codex\skills\voice\SKILL.md` (Codex) or `%USERPROFILE%\.claude\skills\voice\SKILL.md` (Claude Code), and replace `<T3 Voice folder>` in the copy with the full path of this folder.

## Start a call

In a T3 thread, type `/voice`. The popup opens and calls that thread. `/voice` again in the same thread shows the existing call; `/voice` in another thread switches the call to that thread.

Without the skill, run `start.ps1 -ThreadId <thread id>` from this folder.

### First call

1. **Approve T3 Voice in T3.** The first call opens T3's sign-in page and puts a sign-in code on your clipboard. Paste the code, choose the same access mode that your threads use, and approve. You can also create a code yourself in T3, under Settings → Sharing & access. Read only cannot send anything. The approval lasts 30 days; after that, the next call asks again.
2. **Add a Codex account.** Open the settings with the gear button, choose **＋ Add account**, enter a name, and sign in to ChatGPT in the browser. You can add several accounts. When one reaches its usage limit, the popup switches to the next one.
3. Choose **Call back** to start the call.

## The popup

| State | Meaning |
| --- | --- |
| Connecting… | Starting the Codex voice session |
| Listening | Listening. The call duration is shown. |
| Thinking… | Your request went to the T3 thread, and the app waits for its answer |
| Answering | Reading the answer aloud |
| Muted | Microphone muted |
| Hung up | Call ended. The call time moves next to the title, and **Call back** calls the same thread back with the same account. |

The popup stays on top and never takes keyboard focus. You can drag it, and it reopens where you left it. After you hang up, **✕** next to the title closes the app.

## Settings

The gear button opens the settings. At the top you choose, add or remove the Codex account. Removing deletes that account's folder, including its sign-in, after a second click. Below that:

| Setting | Default | Range |
| --- | --- | --- |
| Send after silence | 3 s | 0.5–10 s, in steps of 0.5 s |
| Hang up after quiet | 2 min | 0.5–30 min, in steps of 0.5 min |
| Wait for T3 | 3 min | 1–60 min |
| Voice | Codex default | The voices Codex offers |
| Microphone | Windows default | Each input device |
| Appearance | System | System, Light or Dark |
| Light theme, Dark theme | T3 Code | T3 Code's built-in themes: T3 Code, T3 Chat, Grove, Ocean, Ember, Iris |

Timings and themes apply at once. Voice and microphone apply from the next call. The themes copy the colours of T3 Code's built-in themes; T3 Voice cannot read the theme you picked in T3, so choose the same one here.

## How a call behaves

> **Mind the microphone.** Everything the microphone hears goes to your T3 agent as a message, including other people in the room or a video playing nearby. Mute or hang up when you are not talking to T3.

- **End of a sentence.** Codex hands a sentence over when its voice model judges it complete. Short fragments can wait for a long time, so the app also sends what you said after a few seconds without new words (**Send after silence**).
- **Talking while T3 works.** The app sends your words to the running turn at once, in `auto` mode, as if you pressed Enter in T3. They steer the running turn, or start a new turn if the thread is idle.
- **Talking while an answer is read.** Reading stops, and your words go through as a new request.
- **Long or slow answers.** An answer over about 4,000 bytes is not read aloud; the popup shows "Long answer is in T3". If T3 needs longer than **Wait for T3**, the popup shows "Answer is in T3" and keeps listening.
- **Silence.** After **Hang up after quiet** with no speech, the app says it is hanging up and ends the call.
- **Hanging up.** The microphone, playback and Codex session stop. Work that T3 already started continues.

## How it works

- `voice.py` starts `codex app-server` for the chosen account and opens a realtime v3 session with client-managed handoffs. The WebRTC call runs inside the popup, `popup.html` in WebView2, which handles the microphone, echo cancellation and playback.
- A finished sentence goes to T3 with `t3 thread send --wait --json`. The reply is spoken with `thread/realtime/appendSpeech`.
- Words spoken while T3 works go through T3's MCP server (`t3_thread_send`, mode `auto`). The app signs in to that server with T3's MCP OAuth flow, because the `t3` command always queues.

## Data on disk

All data lives in `%LOCALAPPDATA%\T3 Voice`:

| Path | Contents |
| --- | --- |
| `accounts\<name>\` | `CODEX_HOME` for each account, including its ChatGPT sign-in (`auth.json`) |
| `account.txt` | The selected account |
| `thread.json` | The latest `/voice` request from `start.ps1` |
| `t3-link.json` | The T3 MCP access token and its expiry |
| `settings.json` | Your settings |
| `position.json` | Where the popup was last dragged |

These files contain credentials in plain text, protected only by your Windows account.

## Limitations

- Windows only.
- It uses experimental Codex app-server APIs (realtime v3) and T3 Code interfaces that may still change.
- One call at a time, with one thread.

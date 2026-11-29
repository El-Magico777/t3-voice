# T3 Voice

> **Unofficial.** T3 Voice is a community project. It is not made, endorsed or supported by the T3 Code team.

Talk to a T3 Code thread. T3 Voice is a small Windows popup that opens a Codex realtime voice session on your own ChatGPT subscription. It passes what you say to one T3 thread and reads that thread's answer aloud.

The voice model has no tools and does no work itself. It listens and hands your words to the T3 thread. When the T3 agent answers, it reads the answer aloud. Everything you say appears in the T3 chat as an ordinary message, together with the agent's answer.

## Requirements

- Windows with the Microsoft Edge WebView2 runtime (included in Windows 11)
- T3 Code, running, with its `t3` command installed
- The Codex CLI (`codex` on `PATH`) and a ChatGPT plan that includes Codex
- [uv](https://docs.astral.sh/uv/)

## Setup

```powershell
uv sync
```

## Start a call

In a T3 thread, run:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "<path to T3 Voice>\start.ps1"
```

`start.ps1` reads the thread from `T3CODE_THREAD_ID`, which T3 sets for its agents. You can also pass `-ThreadId <id>`. The `/voice` skill in `skills/voice/SKILL.md` makes this a one-word action. Install it for your agent, and replace `<T3 Voice folder>` with the folder of this repository. Running it again in the same thread shows the existing call. Running it in another thread switches the call to that thread.

### First call

1. **Add a Codex account.** Open the settings with the gear button and choose **＋ Add account**. Enter a name, then sign in to ChatGPT in the browser. You can add several accounts. When one reaches its usage limit, the popup switches to the next one.
2. **Link T3.** The first call opens T3's sign-in page for **T3 Voice**. It asks for a sign-in code. Create one on this machine:

   ```powershell
   t3 auth pairing create --scope orchestration:read --scope orchestration:operate --scope settings:write --scope source-control:write --ttl 10m --label "T3 Voice"
   ```

   Paste the code and choose the same access mode that your threads use. Full access needs all four scopes above. Read only cannot send anything. The link stays valid for 30 days. After that, the next call asks again.

## The popup

| State | Meaning |
| --- | --- |
| Connecting… | Starting the Codex voice session |
| Listening | Listening. The call duration is shown. |
| T3 is thinking… | Your request went to the T3 thread, and the app waits for its answer |
| T3 is answering | Reading the answer aloud |
| Muted | Microphone muted |
| Hung up | Call ended. The green button calls the same thread back with the same account. |

The popup stays on top and never takes keyboard focus. You can drag it, and it reopens where you left it. **✕** closes the app, and it appears only after you hang up.

## Settings

The gear button opens the settings. At the top you choose, add or remove the Codex account. Removing deletes that account's folder, including its sign-in, after a second click. Below that:

| Setting | Default | Range |
| --- | --- | --- |
| Send after silence | 3 s | 0.5–10 s, in steps of 0.5 s |
| Hang up after quiet | 2 min | 0.5–30 min, in steps of 0.5 min |
| Wait for T3 | 3 min | 1–60 min |
| Voice | Codex default | The voices Codex offers |
| Microphone | Windows default | Each input device |

Timings apply at once. Voice and microphone apply from the next call.

## How a call behaves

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

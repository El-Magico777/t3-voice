---
name: voice
description: Start or switch T3 Voice when the user invokes /voice or asks to talk to the current T3 thread.
---

In a T3 Code thread, run the T3 Voice launcher:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "<T3 Voice folder>/start.ps1"
```

The launcher reads the current thread from `T3CODE_THREAD_ID`. End the turn after the launcher returns, so the thread can accept spoken requests. If it fails, report the actual error.

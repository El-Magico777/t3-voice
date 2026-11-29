---
name: voice
description: Start, show or switch a T3 Voice call. Use when the user types /voice, asks to talk to this T3 thread, or asks during a call to switch the call to another thread.
---

In a T3 Code thread, start or show the call for this thread:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "<T3 Voice folder>/start.ps1"
```

The launcher reads the current thread from `T3CODE_THREAD_ID`. End the turn after the launcher returns so the thread can accept spoken requests. If it fails, report the actual error.

## Switch the call to another thread

Switch only when the user explicitly asks to move the call, for example "switch to the billing thread". Never switch on your own initiative.

1. Find the thread with your T3 thread tools. If no thread or more than one thread matches, ask which one.
2. Name the thread and its project, and ask the user to confirm. Wait for a clear yes.
3. Run the launcher with that thread:

   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File "<T3 Voice folder>/start.ps1" -ThreadId <thread id>
   ```

The call moves to that thread, and T3 Voice says its name aloud.

# Imperium doesn't auto-start after Windows reboot

Status: **bug report for a dev agent.** This PR only documents the bug. The fix will be implemented on this branch by a dev agent that Adam attaches. Do not merge without Adam's approval.

Investigated read-only on DESKTOP-VUL0974 on 2026-12-12. Nothing on the PC was changed: the task was not enabled, and no launcher was run.

## Symptom

After a Windows reboot, Imperium (the local model router on port 9000) does not start on its own. Hermes comes back on WhatsApp, but it has no local model until someone starts Imperium by hand with `START.bat`.

## Timeline (Asia/Jerusalem, UTC+2)

| When | Event | Evidence |
|---|---|---|
| 2026-10-05 11:51 | Scheduled task `Imperium_Router` created. Its launcher was deployed to `%LOCALAPPDATA%\Imperium\autostart\imperium_autostart.ps1` (written 11:56). | Task file `C:\Windows\System32\Tasks\Imperium_Router` CreationTime; autostart dir listing |
| 2026-12-07 19:46:18 | Last run of `Imperium_Router`, result 0 | `Get-ScheduledTaskInfo` |
| 2026-12-07 19:46:41 | Commit `4c1c8fd` "fix(windows): align SETUP/START/STOP.bat with v0.19.0 autostart and wildcard binds" adds the disable step to `STOP.bat` | `git log` / `git show 4c1c8fd` |
| 2026-12-07 19:56:49 | PR #54 merged to main, which brought `4c1c8fd` to main | `git log` |
| 2026-12-07 19:56:54 | Task definition file last written, **5 s after that merge**. This is most likely when the task was disabled. | Task file LastWriteTime |
| 2026-12-07 21:12 | Local `main` fast-forwarded to `origin/main`, so the new `STOP.bat` landed in `C:\Users\frant\LMM ROUTER` | HEAD reflog; `STOP.bat` mtime 21:12:16 |
| 2026-12-08 11:07, 2026-12-09 02:46, 2026-12-11 05:16 | Later reboots (Windows Update reboots on 12-09 and 12-11) | System event log, EventLog 6005 |
| 2026-12-12 05:29:05 | Windows Update (KB5143899) restarts the PC | Event 1074, MoUsoCoreWorker |
| 2026-12-12 05:30:26 | OS starts | Kernel-General 12 |
| 2026-12-12 05:31:28 | User logon. `Hermes_Gateway` (logon trigger) starts, and WhatsApp reconnects at 05:33:44. **Imperium does not start.** | Winlogon 7001; Hermes gateway log |
| 2026-12-12 13:08 | Adam starts Imperium by hand with `START.bat`. Router processes start at 13:08:54. | Process CreationDate; `router-process.json` mtime |

For about 7.5 hours after the reboot, Hermes on WhatsApp had no Imperium model.

## Evidence

### Scheduled task `Imperium_Router`

- **State: `Disabled`** (`Settings.Enabled = false`).
- Trigger: **at logon** of `DESKTOP-VUL0974\frant`. The trigger itself is enabled. There is no boot trigger.
- Principal: `frant`, Interactive token, RunLevel Limited.
- Action: `powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "C:\Users\frant\AppData\Local\Imperium\autostart\imperium_autostart.ps1" -Action run -RouterRoot "C:\Users\frant\LMM ROUTER" -LocalAppData "C:\Users\frant\AppData\Local"`
- Settings: `MultipleInstances=IgnoreNew`, `ExecutionTimeLimit=PT0S` (no limit), `RestartOnFailure` 999 × 1 min, `StartWhenAvailable=true`.
- LastRunTime 2026-12-07 19:46:18, LastTaskResult 0, NextRunTime empty, MissedRuns 0.
- The Task Scheduler operational log (`Microsoft-Windows-TaskScheduler/Operational`) is **disabled**, and Security auditing has no task-update events (4702). So there is no record of who or what disabled the task.

### Other startup entries

- `Hermes_Gateway`: logon trigger, **Running**. It works.
- `HermesWSLBoot`: Ready (WSL Ubuntu boot helper).
- Startup folders and HKCU/HKLM `Run` keys: no Imperium entry. There is only `Ollama.lnk`, plus unrelated apps.
- So the scheduled task is the only autostart path for Imperium.

### Deployed launcher

`%LOCALAPPDATA%\Imperium\autostart\imperium_autostart.ps1` is byte-identical (SHA-256) to the untracked `scripts\imperium_autostart.ps1` in the local worktree `LMM ROUTER-WORKTREES\imperium-autostart` (branch `dev/imperium-autostart`, never committed or pushed). Actions it supports: `install`, `on`, `off`, `status`, `disable`, `run`, with modes `logon` and `boot`.

- `-Action run` is a supervisor loop. **It exits as soon as the task is missing or disabled** (`if (-not $task -or -not $task.Settings.Enabled) { break }`). Otherwise it starts `python -m local_model_router serve` whenever `/health` is unavailable, and restarts it 10 s after an exit.
- `-Action disable` calls `Disable-ScheduledTask`. It does not stop the router.
- `-Action off` disables the task and then runs `STOP.bat`.
- `-Action on` enables the task, starts it, and waits up to 30 s for health.

### START.bat

On `main`, `START.bat` loads `.env`, checks `/health`, and runs `python -m local_model_router serve` in the foreground. **It never looks at or enables the scheduled task.** Starting Imperium by hand therefore leaves autostart disabled.

## Root cause analysis (ranked)

1. **Most likely: `STOP.bat` disables autostart, and nothing in `main` turns it back on.**
   Commit `4c1c8fd` (on main through PR #54) added this to [STOP.bat](https://github.com/adam10890/local-model-router/blob/main/STOP.bat#L40-L42):
   ```bat
   if exist "%IMPERIUM_HOME%\autostart\imperium_autostart.ps1" (
       powershell ... -File "%IMPERIUM_HOME%\autostart\imperium_autostart.ps1" -Action disable -RouterRoot "%CD%" >nul 2>nul
   )
   ```
   The stated intent was to stop the background supervisor from respawning the router right after a stop. But the disable is **persistent**. The task stays disabled across reboots.
   The task file was last written at 19:56:54 on 12-07, 10 minutes after the commit and 5 seconds after the merge. After that, the task never ran again, including across the reboots on 12-08, 12-09, 12-11 and 12-12. Any later `STOP.bat`, or `SETUP.bat` which calls `STOP.bat`, would also keep it disabled.

2. **The matching re-enable in `START.bat` was never committed.**
   In the uncommitted worktree `dev/imperium-autostart`, `START.bat` re-enables the task when it exists (`-Action on`), and that worktree's change note `changes/42-windows-background-startup.md` says: "When the launcher is installed, `START.bat` enables it and `STOP.bat` disables it".
   `4c1c8fd` took only the STOP half. On `main`, `START.bat` has no autostart logic, so once anything stops Imperium, autostart is off for good.

3. **The autostart launcher is not in the repository.**
   `scripts/imperium_autostart.ps1` and its docs (README, `docs/PROVIDER.md` "Background startup on Windows", CHANGELOG) exist only as uncommitted files in that local worktree. `main` references the deployed script from `STOP.bat` and asserts on it in [tests/test_windows_packaging.py](https://github.com/adam10890/local-model-router/blob/main/tests/test_windows_packaging.py#L19), but does not ship it. A clean install or release from GitHub cannot install or repair autostart, and CI cannot test it.

4. **Lower: logon trigger vs. boot.**
   The task starts at user logon, not at boot. This did not cause today's failure: the user session logged on at 05:31 and Hermes' logon task ran. It matters only if the PC reboots and nobody signs in. The launcher supports an elevated `-Mode boot` (S4U), which is not in use.

5. **Unlikely: Windows Update disabled the task.**
   The task file was not modified on 12-12, and `Hermes_Gateway` survived the same update. There is no evidence for this.

Not proven: exactly which process disabled the task at 19:56:54 on 12-07. The Task Scheduler history is off. The STOP.bat explanation fits the timing and the code, but it is an inference.

## Relevant code paths (main @ `229e844`)

- [STOP.bat L40–L42](https://github.com/adam10890/local-model-router/blob/main/STOP.bat#L40-L42): disables `Imperium_Router` before the verified shutdown. Errors are swallowed (`>nul 2>nul`).
- [SETUP.bat L25–L27](https://github.com/adam10890/local-model-router/blob/main/SETUP.bat#L25-L27): calls `STOP.bat`, so every setup or upgrade also disables autostart.
- [installer/windows/Rollback-Imperium.ps1 L32](https://github.com/adam10890/local-model-router/blob/main/installer/windows/Rollback-Imperium.ps1#L32) and [installer/windows/Uninstall-Imperium.ps1 L26](https://github.com/adam10890/local-model-router/blob/main/installer/windows/Uninstall-Imperium.ps1#L26): use `STOP.bat`. Uninstall should disable autostart; rollback probably should restore the previous state.
- [START.bat](https://github.com/adam10890/local-model-router/blob/main/START.bat): no autostart handling.
- [tests/test_windows_packaging.py L19](https://github.com/adam10890/local-model-router/blob/main/tests/test_windows_packaging.py#L19): locks in "STOP disables autostart", with no matching assertion that START restores it.
- Commit [4c1c8fd](https://github.com/adam10890/local-model-router/commit/4c1c8fd6ee6fc335d6ab7db89a51565084e1dedd).
- Not on GitHub: `scripts/imperium_autostart.ps1` (local worktree only; deployed copy in `%LOCALAPPDATA%\Imperium\autostart\`).

## Design question for the fix

The launcher treats "disabled" as a persistent **intentional off** state: "preserves an intentional off state across reboots". Using the same disabled flag for a temporary stop makes a normal `STOP.bat` look like "never auto-start again". The dev agent should separate these two cases, for example:
- `STOP.bat` stops the router for this session without disabling the logon task, or re-arms it. It must still prevent the supervisor from respawning the router right after the stop.
- An explicit "turn autostart off" (`-Action off`) stays persistent.
- `START.bat` or a repair step restores autostart when it was installed and not explicitly turned off.

Adam should confirm which behavior he wants. Adam's standing preference is to delete obsolete mechanisms rather than layer workarounds, so prefer committing or removing the untracked launcher over adding a parallel one.

## Acceptance criteria

1. After a Windows reboot **and user sign-in**, Imperium's router answers `GET http://127.0.0.1:9000/health` with `service = lmm-router-observer` within **N = 5 minutes**, with no manual step.
2. Hermes on WhatsApp gets a working local model after that reboot without anyone running `START.bat`.
3. Running `STOP.bat` stops the router and it stays stopped for that session; the supervisor does not respawn it. Autostart still works at the next logon or reboot, unless autostart was explicitly turned off.
4. An explicit autostart "off" stays off across reboots.
5. `SETUP.bat`, upgrade and rollback do not silently leave autostart disabled.
6. Idempotent: installing, enabling or starting autostart repeatedly creates no duplicate tasks or processes (`IgnoreNew` holds), and `START.bat` while the router is already running does not start a second router.
7. Works on native Windows (not WSL) with a normal, non-elevated user for logon mode.
8. The autostart launcher and its docs are tracked in the repository, or the dependency on the untracked script is removed on purpose.
9. `START.bat` run by hand does not leave autostart disabled.

## Test plan

1. **Static:** unit/contract tests for the launchers. `STOP.bat` must not persistently disable autostart; `START.bat` must not leave it disabled; the explicit off switch must persist. Update `tests/test_windows_packaging.py` accordingly. Run on Windows CI (cleanroom).
2. **Stop/start cycle on the PC:** with autostart enabled, run `STOP.bat`, then check `Get-ScheduledTask Imperium_Router` and `-Action status`. Then sign out and in, or reboot, and confirm the router comes up.
3. **Reboot test:** reboot the PC (or let Windows Update reboot it), sign in, and record the time from boot and logon until `/health` is OK. Pass if it is ≤ 5 minutes with no manual step. Send a WhatsApp message to Hermes and confirm it answers.
4. **Setup/upgrade:** run `SETUP.bat`, reboot, and confirm autostart still works.
5. **Explicit off:** turn autostart off explicitly, reboot, and confirm Imperium stays down.
6. **Idempotence:** run install/enable twice and `START.bat` twice, then confirm there is one task and one router process on port 9000.
7. **Supervisor:** kill the router process and confirm the supervisor restarts it. Run `STOP.bat` and confirm it does not restart.

Changing Hermes or Imperium settings, enabling the task, or rebooting the PC needs Adam's approval.

## Not checked

- Who or what disabled the task at 2026-12-07 19:56:54. Task Scheduler history is disabled.
- Whether Hermes logged model errors that morning. A quick search of the Hermes logs found no connection errors between 05:00 and 13:00, and no inbound WhatsApp messages were found in that window. "Hermes had no model" comes from the earlier Ops diagnosis.
- The full contents of the uncommitted `dev/imperium-autostart` worktree beyond `START.bat`, `STOP.bat`, the launcher and the change note.

# Development debt

Checks that a merged change still owes. An entry is a small, concrete check
that could not run where the change was made (no Windows, no live Pi, no
fleet) and was merged anyway by an explicit decision.

The rule that makes every agent read and pay this ledger lives in the root
`AGENTS.md` under "Development debt". This file holds only the entries.

- IDs are `D<n>` and are never reused or renumbered.
- An entry moves to **Paid** only after someone ran it and it passed. Record
  the date, the commit or PR, and what was seen.
- A check that fails is a bug. Fix it or report it, and keep the entry open
  with what you saw.

## Open

### D1. Live Pi RPC fanout on Windows

- **Owed by:** PR #66 (`e33ed8e`), merged 2026-12-12 by Adam's decision.
- **Why open:** fanout was verified only against fake Pi peers. The
  `message_update` / `text_delta` / `agent_settled` records come from Pi's
  `rpc.md`, not from a live run. The session had no Windows, no Pi, and no
  fleet.
- **Needs:** Windows, a running Imperium with the Pi harness, and `pi` on
  `PATH`.
- **Check** (from the repo root):
  1. `python integrations/hermes/delegated-worker/scripts/worker_dispatch.py fanout --group debt-d1 --pages a,b`
     Pass: both workers end `done`, and the Pen & Paper page `debt-d1` shows
     each page's real Pi answer, not `settled` and not empty. Fail if Pi
     rejects `--mode rpc` together with `-ne`, `--tools`, or
     `--append-system-prompt`.
  2. Run the same group again with `--brief-dir` holding a long task in
     `a.md` and `b.md`. From a second shell, run
     `... stop --group debt-d1 --member a`.
     Pass: the group name is accepted again, `a`'s `pi.cmd` tree is gone
     (`tasklist`), `list-jobs` shows `a` as `cancelled`, and `b` keeps running.
  3. While `b` runs, run `... steer --group debt-d1 --member b --message "Also list the files you read"`.
     Pass: `b`'s final answer follows the steer.

### D2. Live Pi launch: status, BLOCKED, and stop on Windows

- **Owed by:** PR #66 (`e33ed8e`), merged 2026-12-12 by Adam's decision.
- **Why open:** the launch path ran only against fake Pi and fake maakav.
- **Needs:** Windows, a running Imperium, `pi` on `PATH`, and the real
  maakav CLI (`MAAKAV_PY`).
- **Check** (use a scratch folder as `<dir>`):
  1. `... launch --background --executor pi --create-commitment-title "debt D2" --target-dir <dir> --task "Reply with exactly one line: BLOCKED: debt check" --acceptance "The reply is that line"`
     Poll `... status --commitment-id <id>` until the state is not `running`.
     Pass: the state is `blocked`, the tail holds the `BLOCKED:` line, and
     maakav already shows the commitment as `blocked` when `status` first
     says so.
  2. Launch a long Pi job and run `... stop --job-id <job_id>`.
     Pass: the Pi tree is gone, maakav shows `cancelled`, and a second
     `stop --job-id <job_id>` returns `terminal: false` and kills nothing.
  3. Close the two `debt D2` commitments in maakav.

### D3. Autostart after a real Windows reboot

- **Owed by:** PR #67, merged 2026-12-12 by Adam's decision.
- **Why open:** the launcher was checked by reading it and by a PowerShell
  parse in CI. No Task Scheduler, no sign-in, and no reboot ran it.
- **Needs:** the Windows PC that runs Imperium, a reboot, and a sign-in.
- **Check** (from the Imperium folder, after pulling `main`):
  1. Run `START.bat`. On the PC where `STOP.bat` had disabled the task, this
     is the one-time repair. Pass: it says Imperium is running in the
     background, and `-Action status` shows `"enabled":true` and
     `"paused":false`.
  2. Run `STOP.bat` and wait two minutes. Pass: the router stays down, and
     status shows `"enabled":true` and `"paused":true`.
  3. Reboot and sign in. Pass: within 5 minutes,
     `http://127.0.0.1:9000/health` returns `lmm-router-observer`, Hermes on
     WhatsApp answers with the local model, and status shows
     `"paused":false`.
  4. Run `-Action off`, then reboot and sign in. Pass: Imperium does not
     start. Run `START.bat`. Pass: it starts, and autostart is on again.
  5. Run `START.bat` twice while Imperium runs. Pass: only one router process
     and one task instance.

## Paid

None yet.

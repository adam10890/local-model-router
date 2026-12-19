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

- **Handoff timing recheck:** The EOF regression reproduced a failed exit
  with a complete answer. After the fix, two live Pi workers exited cleanly
  and recorded correct answers. Recheck against the PR #76 base with
  the EOF fix and the D1 commands below. Verify the actual Pi pin before comparing
  timings. A CPU pin can leave both workers competing with the foreground
  model despite a GPU reservation. Live reuse, stop and steer remain open.

- **Owed by:** PR #66 (`e33ed8e`), merged 2026-12-12 by Adam's decision.
- **Why open:** Group reuse, cancellation and steering still require a
  live run alongside the verified normal completion path.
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

### D4. The Now page against the live fleet

- **Owed by:** PR #68, merged 2026-12-12 by Adam's decision.
- **Why open:** `GET /fleet/live` and the Now page were checked only with
  fixture files, fake slots, and the Chromium gate's fixture payload. The
  session had no running Imperium, llama-server, or Hermes.
- **Needs:** the Windows PC with Imperium, Hermes, and Pi running, and the
  dashboard at `http://127.0.0.1:9000/ui#/now`.
- **Check:**
  1. With no job running, open the Now page. Pass: Tasks shows no tasks, not
     "job folder missing". If it says missing, the router and the delegated
     worker see different job folders (for example, Hermes in WSL); record
     both paths.
  2. While D1's fanout runs, watch the page. Pass: both pages are listed with
     attempt, elapsed time, and a heartbeat age under two minutes, and they
     leave the page when they end.
  3. Pass: the Hermes card shows the real pin and placement (GPU on
     `slot_chat`, or `utility_cpu` while a trigger hold is active). Each
     llama-server shows its real `-np` slot count, and the pool, `B(N)`, and
     `N_eff` match `GET /fleet/capacity`.
  4. Stop llama-server. Pass: that server shows as unreachable, not with zero
     slots.

### D5. WhatsApp receipt acks end to end

- **Owed by:** PR #69, merged 2026-12-12 by Adam's decision.
- **Why open:** a live busy query on the initial #80 revision skipped the
  queue without a stale turn. Recheck the revised plugin with a clean session
  after approved deployment. Synthetic tests cover failed delivery and scope.
- **Needs:** the PC's Hermes gateway with the plugin enabled, WhatsApp, and
  `busy_input_mode: queue`.
- **Check:**
  1. Send a DM while Hermes is idle. Pass: "מתחיל לעבוד" arrives first, then
     the answer, with no tool-step messages.
  2. While it works, send a message that is not a status question. Pass: one
     Hebrew status (elapsed time, and either the current tool or "מתחיל עכשיו")
     plus "נוסף לרשימת המשימות", and that message is handled after the current
     task. A second message less than a second later adds no extra receipt.
  3. Send "מה המצב?". Pass: a status reply, and that question is not answered
     again as its own turn after the current task.
  4. Send `/status`. Pass: no receipt.
  5. Pass: `logs/agent.log` has no `whatsapp-receipt-acks: skipped` or
     `status unavailable` warning. That warning means a private gateway API changed.
  6. Confirm that a status caption does not swallow an attachment and a second
     session's tools stay private. Expect one final answer per actual task.
  7. The initial automatic /bg run lost its result on restart and a status
     query reached the model while chat was idle. After approved deployment
     of plugin 0.4.0, verify one commitment and one Kanban card for an idle
     research request. Check status and a short unrelated question while
     it runs. Expect the foreground reply before one background result.
     With operator approval interrupt the test worker and restart the gateway.
     Verify recovery from the same workspace, no repeated effects or stale
     status answer and one result. Attachments and quotes stay in chat.

### D6. Live Hermes pin during a Pi fanout

- **Windows recheck (shadow admission):** The live router split the GPU
  budget across two workers, moved the foreground pin to CPU, returned a
  correct CPU response and restored solo GPU capacity and a correct reply.
  The in-flight response did not meet the content assertion. The D1 change resolves the worker
  exit failure in the tested path. The long-message and UI checks remain open.

- **Owed by:** PR #70, merged 2026-12-12 by Adam's decision.
- **Why open:** the pin move, the CPU context cap, and the restore after
  `T_cool` were verified with hermetic fakes. This session has no Windows
  workstation, no live llama.cpp slots, and no WhatsApp Hermes.
- **Needs:** the operator machine, Imperium with `slot_chat` and `utility_cpu`
  (port 8089) up, and the Hermes gateway pointed at
  `/harnesses/hermes/v1`.
- **Check:**
  1. With no fanout, `GET /fleet/triggers` shows `hermes_pin` on the GPU slot
     and `GET /fleet/capacity` shows `context_budget.budget_tokens` equal to
     `P - M`. A Hermes turn completes on that GPU slot.
  2. Start a real Pi fanout. Pass: `active_holds` contains `pi_fanout`,
     `fanout_shifts_hermes` is true, `hermes_pin` is `utility_cpu`, and
     `GET /harnesses/hermes/v1/models` reports the CPU window. A Hermes turn
     started before the reserve still completes. The next Hermes turn
     completes on port 8089. Pi stays on the GPU slot.
  3. After the fanout releases and `T_cool` elapses, Hermes is back on the
     GPU slot and a turn completes there with the full solo window.
  4. During the fanout, send Hermes a long WhatsApp turn (a long thread or a
     large pasted text). Pass: either it completes on port 8089, or Hermes
     reports `cpu_context_exceeded` plainly. A silent failure fails.
  5. Pass: the Now page says Hermes moved to the CPU for the fanout while it
     runs, and the change is gone after `T_cool`.

### D7. A scheduled job during a chat on another GPU model

- **Owed by:** the interactive-first GPU model selection change (ADR 0034).
- **Why open:** the ranking was checked with hermetic tests and a replay of
  recorded message times. No live router ran it.
- **Needs:** the operator machine with this change deployed, Hermes on
  WhatsApp, and both GPU profiles available.
- **Check:**
  1. Select `uncensored` in a WhatsApp test chat and wait until the Hermes GPU
     status shows it as `loaded`. Then start a harmless scheduled job that
     asks for `local`. Pass: `load_generation` in the Hermes
     GPU status does not change while the job runs, and the chat gets a reply.
  2. Leave the chat quiet for over 15 minutes and start the job again. Pass:
     `local` loads once.

## Paid

None yet.

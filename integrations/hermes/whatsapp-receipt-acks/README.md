# whatsapp-receipt-acks

Hermes plugin that sends short WhatsApp receipts, without per-step tool messages:

- **"מתחיל לעבוד"** for an ordinary idle turn. An automatic background request gets a queue receipt after persistence.
- A busy receipt includes elapsed time, current tool, step (`api_call_count/max_iterations`) and last activity. Only async delegations matching this session contribute counts and tool names. The registry does not cover all gateway background jobs, so an empty match is omitted.
- While the agent is still starting, the status says "מתחיל עכשיו."
- If the private gateway fields are missing, ordinary busy messages get "נוסף לרשימת המשימות". A status question gets a status-unavailable reply.

Ordinary queued receipts are debounced for 1.5 seconds per session. For 30 seconds after a confirmed status, an ordinary message gets only "נוסף לרשימת המשימות".

When the main chat is idle, a status query checks automatic jobs in this chat. Missing records or a failed check get an explicit answer. A completed card records execution only. Explicit /bg jobs remain outside these counts.

For a plain text question ("מה המצב", "מה קורה", "סטטוס", "עדכון", "איפה אתה עומד", "status", with light punctuation), the plugin skips dispatch only after a confirmed status, including one delivered within the last 1.5 seconds. Missing adapter, unconfirmed send or a five-second timeout leaves the question with Hermes. Attachments always stay in dispatch, even with a matching caption.

It hooks `pre_gateway_dispatch`, which runs once per inbound message, including messages that arrive mid-task. It only acts on WhatsApp DMs, and it skips slash commands, internal events, and senders that are not authorized (the hook runs before auth).

The queued receipt assumes Hermes queues a message that arrives mid-task
(`busy_input_mode: queue`). With `interrupt` or `steer`, that message does not
wait for the current task, and the receipt text is wrong.

## Background routing

On an idle, authorized default-profile WhatsApp DM, the plugin estimates
whether a new text request needs more than two tool steps or two minutes.
It recognizes direct Hebrew and English requests for research, video or
application builds, numbered action lists and explicit work estimates.
This is an intake heuristic. It does not move a running turn after a timer.
Never replay a partially executed request.

The pre-dispatch hook checks access to both /bg and /kanban. The
post-admission hook verifies the commitment through the personal-dashboard
skill's `scripts/maakav.py` (`MAAKAV_PY` overrides the path). Only the stable
message key goes on the command line. The title goes through stdin. An
unverified capture leaves the request in chat without a background receipt.
Quotes, follow-ups, media, commands and busy turns keep ordinary dispatch.

Hermes Kanban owns the default board, claims, workspace and retry policy
(ADR 0017). Admission creates one card and one passive notification route
atomically. The card contains the request and commitment ID. Keep the
board private. A worker can wait for the next dispatcher tick. The native
notifier sends a short first line plus any attached artifacts. It cannot
guarantee exactly-once transport across a crash during delivery.

Recovery starts a fresh attempt in the same scratch workspace. Read prior
outputs before continuing. After a possible side effect in an earlier run
the tool hook limits retries to inspection, research and task settlement.
If progress is uncertain, block for review. Scratch files are ephemeral
after completion. Attach durable output before closing the card. Explicit
/bg commands and older /bg sessions are never imported or replayed.

The existing local priority queue admits waiting WhatsApp turns before
automatic workers on the loopback Hermes harness at port 9000. Running
calls finish normally. This cannot interrupt an active model request,
create capacity in a full queue or bypass the main chat's busy mode.

## Install

1. Copy this folder to the Hermes plugins directory:
   `%LOCALAPPDATA%\hermes\plugins\whatsapp-receipt-acks\` (files: `__init__.py`, `plugin.yaml`).
2. Verify the default Hermes profile uses the integrated Kanban dispatcher and notifier, single-query approvals default to deny, and workers load this plugin. Enable it in `%LOCALAPPDATA%\hermes\config.yaml`:

   ```yaml
   plugins:
     enabled:
       - whatsapp-receipt-acks
   ```

3. Keep the quiet WhatsApp display settings so tool steps stay hidden:

   ```yaml
   display:
     platforms:
       whatsapp:
         tool_progress: 'off'
         interim_assistant_messages: false
         long_running_notifications: false
         busy_ack_detail: false
   ```

4. Restart the gateway while it is idle: `hermes gateway restart`.
5. Check `logs/agent.log` for `whatsapp-receipt-acks registered`.

## Test

Run the isolated Windows restart check from the repository root using a
Hermes environment with the installed source tree on PYTHONPATH. It uses
a temporary board and three processes, the actual dispatcher, notification
cursor, gateway hooks and middleware. A synthetic worker and adapter replace
model inference and phone delivery. Allow for the native launch grace period.

```powershell
python -B integrations/hermes/whatsapp-receipt-acks/check_recovery.py
```

- In an idle chat, send "Research three database engines and compare their tradeoffs". Expect one Kanban card and a single final answer. While it runs, send a plain status question and ask a short question. Verify that the reply comes before the research completes.
- For upgrades, check the Hermes release and local dashboard CLI for changes, update in isolation, then rerun `python -m pytest tests/test_whatsapp_receipt_acks.py -q` and the DM checks. The plugin uses the Python standard library.

- Send a WhatsApp message while Hermes is idle: you should get "מתחיל לעבוד", then the final answer.
- While it is still working, send another message that is not a status question: you should get the live status plus "נוסף לרשימת המשימות", and that message is handled after the current task.
- Send "מה המצב?": you should get the live status only, and that question should not be answered again after the current task.
- Send two messages less than a second apart: only one receipt.

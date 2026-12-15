# whatsapp-receipt-acks

Hermes plugin that sends short WhatsApp receipts, without per-step tool messages:

- **"מתחיל לעבוד"** when Hermes picks up a new task while idle.
- A live status when a message arrives while Hermes is already busy (queue mode): how long the turn has been running, the current tool, the step (`api_call_count/max_iterations`), the last activity, and how many background workers are running (with their current tool). Example: "עובד כבר 4 דק׳. כלי נוכחי: web_search. שלב 12/90. אין עובדי רקע." The receipt also says the message was queued ("נוסף לרשימת המשימות").
- While the agent is still starting, the status says "מתחיל עכשיו."
- If those private gateway fields are missing, the busy receipt stays the static "נוסף לרשימת המשימות".

At most one receipt per chat every 1.5 s, because Hermes merges same-sender texts sent within about a second into one queued turn. The long status is sent at most once per chat every 30 s; a later ordinary message in that window gets only "נוסף לרשימת המשימות" and is still queued.

A short status question ("מה המצב", "מה קורה", "סטטוס", "עדכון", "איפה אתה עומד", "status", with light punctuation) is answered with the live status and is **not** queued, so it cannot come back later as a stale turn. Any other message is still queued. Asking again after the 1.5 s window gets a fresh status.

It hooks `pre_gateway_dispatch`, which runs once per inbound message, including messages that arrive mid-task. It only acts on WhatsApp DMs, and it skips slash commands, internal events, and senders that are not authorized (the hook runs before auth).

The queued receipt assumes Hermes queues a message that arrives mid-task
(`busy_input_mode: queue`). With `interrupt` or `steer`, that message does not
wait for the current task, and the receipt text is wrong.

## Install

1. Copy this folder to the Hermes plugins directory:
   `%LOCALAPPDATA%\hermes\plugins\whatsapp-receipt-acks\` (files: `__init__.py`, `plugin.yaml`).
2. Enable it in `%LOCALAPPDATA%\hermes\config.yaml`:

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

- Send a WhatsApp message while Hermes is idle: you should get "מתחיל לעבוד", then the final answer.
- While it is still working, send another message that is not a status question: you should get the live status plus "נוסף לרשימת המשימות", and that message is handled after the current task.
- Send "מה המצב?": you should get the live status only, and that question should not be answered again after the current task.
- Send two messages less than a second apart: only one receipt.

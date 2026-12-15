# whatsapp-receipt-acks

Hermes plugin that sends short WhatsApp receipts, without per-step tool messages:

- **"מתחיל לעבוד"** when Hermes picks up a new task while idle.
- A busy receipt includes elapsed time, current tool, step (`api_call_count/max_iterations`) and last activity. Only async delegations matching this session contribute counts and tool names. The registry does not cover all gateway background jobs, so an empty match is omitted.
- While the agent is still starting, the status says "מתחיל עכשיו."
- If the private gateway fields are missing, ordinary busy messages get "נוסף לרשימת המשימות". A status question gets a status-unavailable reply.

Ordinary queued receipts are debounced for 1.5 seconds per session. For 30 seconds after a confirmed status, an ordinary message gets only "נוסף לרשימת המשימות".

For a plain text question ("מה המצב", "מה קורה", "סטטוס", "עדכון", "איפה אתה עומד", "status", with light punctuation), the plugin skips dispatch only after a confirmed status, including one delivered within the last 1.5 seconds. Missing adapter, unconfirmed send or a five-second timeout leaves the question with Hermes. Attachments always stay in dispatch, even with a matching caption.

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

# whatsapp-receipt-acks

Hermes plugin that sends two short receipt messages on WhatsApp, without bringing back the per-step tool messages:

- **"מתחיל לעבוד"** when Hermes picks up a new task while idle.
- **"נוסף לרשימת המשימות"** when a message arrives while Hermes is already busy (queue mode), so you know it was queued and not dropped. At most one such message per chat every 1.5 s, because Hermes merges same-sender texts sent within about a second into one queued turn.

It hooks `pre_gateway_dispatch`, which runs once per inbound message, including messages that arrive mid-task. The hook always returns `None`, so it never changes, drops or delays a message. It only acts on WhatsApp DMs, and it skips slash commands, internal events, and senders that are not authorized (the hook runs before auth).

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
- While it is still working, send another message: you should get "נוסף לרשימת המשימות", and that message is handled after the current task.
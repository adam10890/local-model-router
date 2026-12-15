# WhatsApp busy receipt is a live status

Package version `0.27.1`.

## Changed

- `integrations/hermes/whatsapp-receipt-acks` answers a message that arrives
  while Hermes is busy with a short Hebrew status (elapsed time, current tool,
  step, last activity, running background workers) instead of only
  "נוסף לרשימת המשימות". The static text remains the fallback when the private
  gateway fields are missing, and it is still appended so the sender knows the
  message was queued.
- A short status question is answered with that status and is not queued.
  Any other message stays queued. The 1.5 s per-chat debounce remains, and a
  30 s per-chat throttle keeps a burst of ordinary messages on the static receipt.
- Deploy by copying the plugin into the Hermes plugins folder and restarting
  the gateway. The gateway restart needs the owner's approval.

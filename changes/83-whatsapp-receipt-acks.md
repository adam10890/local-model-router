# WhatsApp receipt acks

Package version `0.24.1`.

## Added

- `integrations/hermes/whatsapp-receipt-acks`, a Hermes plugin that sends
  "מתחיל לעבוד" when Hermes starts a task from an idle WhatsApp DM, and
  "נוסף לרשימת המשימות" when a message arrives while Hermes is busy. It never
  changes, drops, or delays a message, and it stays silent for unauthorized
  senders, slash commands, groups, and other platforms.

# Background routing for long WhatsApp work

## Changed

- Package 0.27.2, WhatsApp receipt plugin 0.3.0 and delegated-worker skill
  0.6.0. Eligible standalone long requests in an idle DM use native Hermes
  background dispatch after commitment verification. Existing commands,
  replies and attachments stay in their original lane.
- Update the plugin and skill separately. Preserve the local skill settings
  and restart the gateway only with operator approval.

## Fixed

- A detached worker that exits during a status check can now report the
  final receipt immediately instead of temporarily appearing dead.

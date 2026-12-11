# Fixed

- Capacity admission books the output limit the router forwards instead of 256
  tokens when the client sends no limit.
- The prompt estimate counts tool definitions and tool calls, and counts Hebrew
  and other non-Latin text at 2 characters per token instead of 3.

# CI

- The Windows "Core suite and coverage gates" step now fails when a test or a
  coverage gate fails. It used to report success, because PowerShell returns
  only the last command's exit code.
- The Windows jobs install the `mcp` extra, so the four MCP bridge and CLI tests
  and the MCP coverage gate run there instead of failing.

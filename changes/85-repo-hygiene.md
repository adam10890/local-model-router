# Keep personal and machine-local data out of the public repository

Package version `0.25.1`.

## Security

- `tests/test_repo_hygiene.py` scans every tracked file for a real Windows
  user path, a personal email, a phone number, a WhatsApp ID, a LAN or
  Tailscale address, and a Windows machine name. It reports the file and the
  kind of finding, never the value. Provider secrets stay with GitHub push
  protection.
- The same test checks that `.gitignore` ignores `.env.local`, local config,
  logs, runtime state, keys, `node_modules/`, agent local settings and
  `output/`, and that `.env.example` and the config templates stay tracked.
- `.gitignore` adds `.env.*` (keeping `.env.example`), key and credential
  files, `state/`, `jobs/`, `.imperium/`, `*.jsonl`, editor and merge
  leftovers, model weights, `node_modules/`, `.claude/settings.local.json`,
  `.cursor/`, `.idea/`, `.vscode/`, Hebrew Windows screenshots, and all of
  `output/`.
- The optional Studio `cmd_run` integration test no longer hardcodes the
  operator's Windows user path. It reads `IMPERIUM_STUDIO_PY`, else the
  Studio checkout under the home folder.

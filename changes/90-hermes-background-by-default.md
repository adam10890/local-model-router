# Long work goes to the background by default

Skill version `0.6.0`. Documentation only. No package or runtime change.

## Changed

- `integrations/hermes/delegated-worker/SKILL.md` is now the default for long
  work: a request likely to need more than about 2 tool steps or 2 minutes is
  acknowledged in one line, launched with `worker_dispatch.py launch --background
  --notify-whatsapp` (or `delegate_task` for a reasoning-only subtask), and the
  turn ends at once. Status questions are answered from `/agents` or the
  dispatch `status`, never by blocking on the job.
- Approval is asked only for risky actions (sending outside, deleting, payments,
  a cloud executor). Backgrounding itself needs none.
- Removed the overlapping "chat thin" and "authorized new background step"
  wording. Pi fanout keeps its separate evidence gate in `HANDOFF.md`.
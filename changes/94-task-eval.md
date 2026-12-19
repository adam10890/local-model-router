### Added

- `scripts/run_task_eval.py`: run a JSONL set of real tasks through
  `/v1/chat/completions` and record pass/fail, routing headers, latency and
  tokens per successful task, by category and by resolved model. Results never
  contain prompt or answer text. `evals/tasks.example.jsonl` shows the format;
  real task files and `evals/results/` are git-ignored.

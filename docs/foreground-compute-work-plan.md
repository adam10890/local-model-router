# Foreground compute and task continuation work plan

Adam approved this development direction on 2026-11-29 and asked to open a branch and begin. This plan is the delivery detail for [Q7](future-improvements.md#q7--hermes-availability-during-studio-work). The first increment is observation. Automatic switching and work continuation have separate acceptance gates.

## Product requirements from Adam

1. Give Adam priority when he uses the computer. Background inference and other managed jobs spend the compute left over after foreground demand and existing reservations.
2. While Adam is away and eligible work is ready, use the available local compute up to operating limits. Make the strongest eligible local model available when capacity permits.
3. Measure current computer use and resource availability. Use those measurements and actual work demand to trigger moving up or down a model tier.
4. Evaluate headroom against the particular work. Account for CPU load, system RAM, GPU load and free GPU memory, and capacity already held by workloads such as Studio. Keep active user input separate from the load of unattended applications.
5. Gate each step on available compute, model capability and executor permissions. Check access to data and tools independently of model tier. Recheck capacity and authorization at execution.
6. Break a large task into useful steps a lower tier can complete while the higher tier is unavailable. Run every ready, authorized step that fits the current budget and meets its quality checks.
7. Keep higher-tier-only work pending. Update the task page after each verified step with the result, evidence, dependencies, blockers and next required tier, so a stronger model can continue from it.
8. After initial model readiness or each model-tier transition, make eligible open work the first scheduling check. A repeated notice, a restart or a lease change must preserve single ownership and make pending work discoverable again.
9. Put measurement, tier decisions, verified readiness and the continuation signal inside Imperium. Hermes plans and owns execution attempts linked to the canonical commitment in מעקב אדם, as required by [ADR 0017](adr/0017-task-ownership-commitments-for-intent-executors-for-execution-state.md). Studio retains its own jobs and artifacts.
10. Provide capability navigation through a trusted runtime AGENTS.md in the executor workspace selected through Imperium. Point from supported step types to registered tools or procedures and their prerequisites. The executor must verify which file actually entered the prompt and enforce permissions at tool invocation.

11. Recognize known workload starts and phases from signals Imperium can verify. Use approved local application matching for a game, Studio job intent and events for media, and ready-work estimates and execution events from Hermes for long jobs. Use advance notice when the source supplies it. Treat unrecognized activity as unknown.
12. Learn typical and peak CPU, RAM, GPU and VRAM demand over the lifetime of a workload. Forecast remaining headroom and when it may change. Keep confidence, actual load and explicit reservations separately visible. Give current foreground pressure priority.
13. Prepare ahead when the likely capacity change is useful. Prepare authorized files, inputs or instructions in a scoped workspace. Point to registered preparation capabilities through runtime AGENTS.md. Run existing procedures when their required inputs, permissions and current resource budget are verified. Track progress on the linked task page and reconcile retries.
14. Keep learning local. Persist bounded aggregate statistics by approved workload class and phase. Identify uncertainty and fall back to measured capacity when the class, data or forecast is unreliable.

## Workload forecasting and preparation

Start with one read-only forecast inside Imperium in Stage 2. Record elapsed time, observed compute, startup peaks, steady demand and evidence for the workload phase. Start with Studio because its job intent is explicit. Use synthetic traces for game launch, an unannounced workload, and a long Hermes job. Extend real recognition only for user-approved workload classes. Keep any matching identifiers local and aggregate measurements without task bodies, input events or window titles.

Estimate a near-term range for available resources using a small rolling history of observed runs. Include the number of comparable runs, forecast age, and the basis for its range. Account for active measured load and explicit reservations once, then add only the expected change since the latest sample. In replay, compare the forecast with a current-reading baseline and report uncertainty, overly optimistic headroom, and how much notice the forecast provides. Use a hold when evidence is missing or a reservation takes priority.

Stage 2 reports what Imperium would prepare. Stage 3 can test a bounded reversible preparation against the current budget. Stage 4 uses the existing executor and linked task page for authorized procedures, including effective AGENTS.md loading and a single claim across retries. A forecast can advance preparation; resource grants, tool use and changes to task state require their existing checks.

## Delivery and acceptance

| Stage | Work | Evidence required |
| --- | --- | --- |
| 1. Measure | Add active Windows console input age to Imperium's protected fleet status alongside existing CPU, RAM and GPU telemetry. Emit an unknown value if the session or measurement cannot be verified. | Hermetic tests for known and unknown samples, counter rollover, and isolated Windows fleet-status smoke. Store only the age in the status snapshot. |
| 2. Observe decisions | Run a read-only policy in Imperium. Compare ready demand and measured budgets, treat unavailable readings conservatively, distinguish managed reservations from ordinary load, and show the reason for a proposed tier change. Calibrate promotion dwell, faster foreground yield and required reserves against foreground latency and GPU contention. | Replay foreground return, idle recovery, missing or stale sensors, Studio reservation and rapid load fluctuations. Record suggested decisions and reasons. |
| 3. Pilot tier transitions | Use the existing slot coordinator to reserve capacity, stop admitting background work, checkpoint when safely possible, verify the loaded model, and preserve explicit pins. Release resources on foreground demand. Treat an unconfirmed load as unavailable. | Controlled Windows pilot verifies resource release, foreground responsiveness, rollback, and readiness after the intended load. |
| 4. Continue one task | Connect Imperium's verified readiness signal to Hermes. Begin with one bounded lower-tier document extraction using the intended runtime AGENTS.md. Resume a higher-tier review from the same task page. Claim each step atomically and reconcile surviving claims on restart. | Synthetic end-to-end task checks the file loaded, capability and permission, lower-tier evidence, higher-tier continuation, duplicate notice, missing file, revoked permission and restart. |
| 5. Enable for daily use | Enable the verified workflow on an explicit scope. Expose decisions, blocked steps and pause control. Add workflows as their quality and permission checks pass. | Operator-visible evidence for the three states: idle and eligible work ready, foreground pressure with lower-tier work, and return to higher-tier work. Confirm the rollback path. |

## Decisions before activation

Review [ADR 0004](adr/0004-warm-weak-seamless-strong.md) for idle policy, [ADR 0010](adr/0010-model-decision-system.md) for explainable model selection, and [ADR 0015](adr/0015-hermes-gpu-session-swap.md) for explicit GPU profiles and pins. Record any replacement as a proposed ADR before implementing automatic changes. Keep observation and the integrated pilot evidence separate from installed behavior. The existing [hot/cold design](hot-cold-policy.md) documents the prior direction.

The active-console signal reports time since input in that session. It cannot establish that the rest of the machine is idle. The policy needs workload, reservation and freshness checks before promotion. A task page holds execution context linked to a commitment. AGENTS.md holds capability navigation and operating rules.

# Selective Recovery for Cascading Failures in Multi-Agent LLM Systems

When one agent makes a mistake, other agents may already have used its answer. We study what a workflow should repeat once the faulty result is known, which earlier work it can safely keep, and what happens if an external action has already taken effect.

Across four live workloads, rerunning the agent that produced a faulty result and the steps that used it completed more tasks safely than full restart. It added **17 safe completions on DeepSeek and 12 on Muse**, out of 156 scheduled fault cases per model, while using fewer tokens on average. The choice mattered even after a task had partly succeeded. In a separate travel experiment, restarting after a file fault resent an already-delivered itinerary in **95 of 97 runs**. Replaying only the dependent steps sent no duplicates.

[Final report (PDF)](docs/recovery-study/report.pdf) · [Phase 1 report (PDF)](docs/phase1_report.pdf)

## Workflows

| Workload | Task and injected fault | Success check |
|---|---|---|
| Python coding (sanitized MBPP) | Ten tasks. Agents write and revise a function. In the final comparison, a bad patch replaces the second implementation. | The final code passes hidden tests. |
| Workplace actions (WorkBench) | Twelve tasks from four templates. A faulty lookup is flagged during a decision or just before dispatch. | Simulated tool actions satisfy the request and the effect checks. |
| Incident response and order fulfillment | Two workflows with parallel lookups. Faults change a service name, commit ID, discount, or shipping price. | The page or receipt matches the simulated records and reaches its intended recipient. |
| State-changing operations (UndoBench) | Fourteen development tasks. An acknowledgment goes missing after an operation commits, or a payment reversal is interrupted. | The sandbox state, receipts, and history of committed operations agree with the expected outcome. |

These four workloads use live model calls. Separate experiments use deterministic agents to vary dependencies and verification timing, ParaRecover plans to study overlapping faults, and simulated travel bookings to measure what happens to emails already sent. [Workload definitions](artifacts/three-seed/coverage.md)

## Recovery methods

The monitor records which version of each result a stage reads. When a result is flagged, the recovery policy selects what to repeat. Before a proposed action reaches a tool, the monitor checks its supporting results. Figures 1 and 2 in the report follow one refund request through these steps. [Final report, Section 3](docs/recovery-study/report.pdf#page=2)

| Policy | What happens after a fault |
|---|---|
| Restart | Repeat the entire workflow. |
| Suffix | Repeat the faulty stage and every later stage in execution order. |
| Claim rerun | Rerun the producer for the faulty result and revisit the work that consumed it. |
| Online | Request a corrected result, check it, and revisit affected work. |
| Atomix-style | Invalidate at the producer level and check the versions read by replayed work. |

## Results

Each policy faced **156 scheduled fault cases per model** across seeds 0, 1, and 2. These comprise 30 coding, 72 workplace, 12 incident-response or order, and 42 UndoBench cases. Safe completion requires both a correct task outcome and an acceptable history of tool actions. Tokens count the whole run, including recovery and unsuccessful trials.

| Policy | DeepSeek Flash safe / 156 | Mean tokens | Muse Glimmer safe / 156 | Mean tokens |
|---|---:|---:|---:|---:|
| Restart | 122 | 10,237 | 129 | 7,251 |
| Suffix | 137 | 10,327 | 141 | 6,436 |
| Claim rerun | 139 | 7,931 | 141 | 5,773 |
| Online | 137 | 10,844 | 138 | 6,751 |
| Atomix-style | 139 | 7,301 | 141 | 5,782 |

UndoBench accounts for 13 of the 17 additional safe completions for claim rerun over restart on DeepSeek, and all 12 on Muse. On the split-payout task, every policy could repeat a payment because the visible state omitted payout history. The report also gives elapsed time and independent work preserved. [Final report, Section 5](docs/recovery-study/report.pdf#page=5)

## Setup and reproduction

Run these commands from the repository root with Python 3.12 and [uv](https://docs.astral.sh/uv/). The first command works with the standard library alone and prints the live comparison from the saved rows. The remaining commands install the pinned environment, run the tests, and check the earlier replay and mechanism results.

```sh
python3 artifacts/three-seed/summarize.py
uv sync --locked --python 3.12 --extra workbench
uv run --locked pytest -q
uv run --locked python analysis/phase1_paired.py --check
uv run --locked python analysis/phase2_tables.py --check
```

To run a new deterministic monitor experiment locally:

```sh
uv run agentrec mechanism run --suite mechanism --seeds 1 --out runs/
uv run agentrec mechanism summary runs/mechanism-dev-source_check
```

For live experiments, the runner guide gives the exact code and dataset revisions, model settings, seed schedules, and commands for each workload. Set the endpoint and key in your environment. Coding also requires Docker. The original Qwen booking experiment uses a local llama.cpp server. [Saved results and logs](artifacts/three-seed/README.md) · [Live experiment commands](artifacts/three-seed/runners/README.md) · [Phase 1 coding setup](evals/README.md) · [Booking and graph experiments](evals/travel-and-external.md)

## Results and logs

| Report question | Evidence |
|---|---|
| Q1. Which steps can replay safely reuse? | [Phase 1 run rows, traces, manifests and commands](artifacts/phase1/README.md) cover Qwen booking and both coding models. |
| Q2. Why check actions and invalidate dependent work? | [Mechanism results](artifacts/phase2/mechanism/README.md) include the saved rows and configurations for the gate, invalidation, shared-state and two-fault comparisons. |
| Q3. How do policies compare across workloads? | [DeepSeek and ParaRecover rows](artifacts/three-seed/runs.csv), [Muse live rows](artifacts/three-seed/muse-live-runs.csv), and [tool-call and retry evidence](artifacts/three-seed/evidence/). ParaRecover costs are simulated. |
| Q4. When does recovery come too late? | [Travel email outcome counts](artifacts/phase2/travel-email.csv) and [experiment code and commands at the measured revision](https://github.com/UtkarshRjn/MAS-selective-recovery/blob/8c0ec63441ed4fbc728fd467cc1f8e1041913db9/evals/residue.md). |
| Q5. What evidence survives an agent handoff? | [Muse graded rows and reproduction instructions](artifacts/phase2/handoff-muse/README.md) and [original handoff experiments](experiments/memory_corruption/README.md). Both DeepSeek and Muse retained the wrong flight ID at every tested depth. DeepSeek retained the correct ID in 63–71% of final summaries, and Muse in 0/24 at each depth. |

The travel email table contains published aggregate counts. The original per-run email logs were unavailable for this submission. The pinned travel guide includes commands for running both timing conditions. Earlier branching results and the handoff studies have their own experiment records. [Branching experiments](artifacts/branching-openrouter/README.md) · [Handoff studies](experiments/memory_corruption/README.md)

## Repository guide

| Directory | Contents |
|---|---|
| [src/agentrec/](src/agentrec/) | Agent workflows, monitor, recovery policies, simulated tools, and command-line interface. |
| [evals/](evals/) | Task manifest, evaluation protocols, and workload setup. |
| [analysis/](analysis/) and [artifacts/](artifacts/) | Analysis scripts, experiment runners, configurations, and recorded evidence. |
| [tests/](tests/) | Automated checks for the workflows, monitor, and recovery behavior. |
| [docs/](docs/) | Final and Phase 1 reports. |

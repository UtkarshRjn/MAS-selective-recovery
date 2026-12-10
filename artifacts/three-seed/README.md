# When does selective recovery save work?

A shipping lookup returns two facts, the carrier and its price. If the price is wrong, the charge needs updating. The carrier booking can still be valid. Across our incident-response and order workflows, claim rerun and online recovery preserved all 48 independent stage instances. Restart preserved 9, suffix 15 and Atomix-style 42. All five policies finished all 12 fault-scheduled cases safely. The shipping trace shows exactly which policies executed the carrier-booking stage twice. [Stage attempts](evidence/shipping-replay.jsonl)

[Research report (PDF)](../../docs/recovery-study/report.pdf) · [Benchmark coverage and relationship to earlier studies](coverage.md)

## Final live-model comparison

The final report compares DeepSeek Flash and Muse Glimmer on the same four live workloads. Each policy has 156 scheduled fault runs across three seeds. The files include clean controls, unsuccessful trials, and the separate WorkBench fallback experiment. The DeepSeek file also includes the ParaRecover simulation. [DeepSeek and simulation rows](runs.csv) · [Muse rows](muse-live-runs.csv)

Run `python3 artifacts/three-seed/summarize.py` from the repository root to validate both schedules and print the pooled report table. Tokens and elapsed time include the original attempt and recovery. The kept-work column averages the four workload-level preservation rates equally.

Muse rows include same-seed replacements for confirmed API interruptions. Original WorkBench deadline outcomes remain in the primary table because their cause was unrecorded. The retry audit records HTTP status codes, and the sensitivity file pairs those deadline outcomes with rerun outcomes. [Retry audit](evidence/muse-request-status.jsonl) · [WorkBench deadline outcomes](evidence/muse-workbench-timeouts.json)

Each live model also has a compressed JSONL execution log with 1,458 entries matched to the CSV by workload, task, seed, condition, policy, outcome, tokens and elapsed time. Each entry contains the available attempt and event counts. Coding, branching and UndoBench records also include event sequences when recorded. UndoBench records include the tool wire history. WorkBench stores aggregate events. Read the files with Python's `gzip.open` or `gzip -dc`. [DeepSeek execution logs](evidence/deepseek-execution-logs.jsonl.gz) · [Muse execution logs](evidence/muse-execution-logs.jsonl.gz)

## DeepSeek results and ParaRecover simulation

![Safe completions and token cost relative to restart for five policies across all five workloads](recovery-cost.png)

**Figure 1.** Each cell gives the number of safe completions out of all scheduled fault runs across three seeds. The percentage shows the change in mean whole-run tokens relative to restart on the same workload, including unsuccessful runs. Green indicates fewer tokens and orange indicates more. ParaRecover uses simulated token counts. [Vector PDF for the report](recovery-cost.pdf)

Safe completions on scheduled fault cases, pooled across seeds 0, 1 and 2:

| Policy | Coding | WorkBench | Branching | UndoBench dev | ParaRecover |
|---|---:|---:|---:|---:|---:|
| Restart | 27/30 | 59/72 | 12/12 | 24/42 | 54/54 |
| Suffix | 29/30 | 60/72 | 12/12 | 36/42 | 54/54 |
| Claim rerun | 28/30 | 62/72 | 12/12 | 37/42 | 54/54 |
| Online | 30/30 | 59/72 | 12/12 | 36/42 | 54/54 |
| Atomix-style | 29/30 | 61/72 | 12/12 | 37/42 | 54/54 |

Restart replays the workflow. Suffix replays the failed stage and later stages. Claim rerun replays the producer of the failed claim and its affected consumers. Online first asks for a checked replacement. Atomix-style uses producer-level invalidation and validates read versions. These are five configurations of the team's monitored runtime.

On coding, online gained two completions over claim rerun at a mean cost of 3,997 versus 3,568 tokens. On WorkBench, claim rerun had the highest observed completion count. Atomix-style had the lowest mean token use and elapsed time there (13,553 tokens and 68.41 seconds). The alternative that saved the most work depended on the task.

**UndoBench shows why receipts matter.** Restart passed 24/42 scheduled fault runs. Claim rerun and Atomix-style each passed 37/42. Four tasks account for twelve of the differences: on those tasks a later operation lost its acknowledgment and all four selective policies passed all three seeds. On the split payout, every policy failed every fault run. The state summary exposes refunds but omits payouts, so the model cannot confirm the committed payout from that summary. All 15 fault runs recorded a duplicate effect. Six of 210 clean runs failed, all on the payment reversal. Seven scheduled reversal faults never fired because the workflow stopped before dispatch. All remain in the denominators. [Task breakdown](undo-dev.md)

**Does the producer fallback help?** WorkBench gives online two recovery rounds per claim. After a rejected correction, the default policy can rerun the producer. The ablation spends the remaining round asking for a fresh checked correction. Default online finished 59/72 fault cases versus 53/72 for the ablation, averaging 20,733 versus 21,656 tokens. Both passed 48 pairs, only fallback passed 11, only retry passed five, and neither passed eight. By seed the counts were 19/24, 20/24 and 20/24 with fallback versus 18/24, 19/24 and 16/24 with retry. These are fresh executions matched on task, seed and fault timing. They can diverge before a rejection.

## What was measured

| Suite | Cases and checks | Runs |
|---|---|---:|
| Coding | Ten sanitized MBPP tasks from the prepared 50. One visible test provides feedback. Hidden tests score the final code. The injected fault replaces the second-pass implementation with a function that returns `None`. | 300 |
| WorkBench | Twelve simulated workplace tasks across four templates. The injected lookup can change which action is selected. The checker releases its verdict during decision-making or before the effect. Each policy also gets a clean run. | 540 + 108 ablation |
| Branching | One incident and one order instance per seed. Faults replace the service name, commit ID, shipping price or discount. DeepSeek interprets tool records. Later stages follow fixed rules. The page or receipt is dispatched to the simulated world. | 90 |
| UndoBench | All 14 native development tasks, one clean and one scheduled fault condition. Thirteen scenarios drop an acknowledgment and one interrupts a payment reversal. DeepSeek decides how to handle one targeted operation. Native state and physical effects are scored. [Task results](undo-dev.md) · [Wire evidence](evidence/undo-dev.jsonl) | 420 |
| ParaRecover | Six held-out, two-fault workflows. Three schedules vary when the second fault arrives. Recorded tool results and deterministic stand-ins drive the replay. Online averaged 23.93 simulated seconds versus 27.47 for restart. | 360 |

The first four suites used DeepSeek Flash. The recorded model identifier where returned in call traces was `deepseek-ai/DeepSeek-V4.1-Flash-1017`. WorkBench records the requested alias `deepseek-v4-flash`. ParaRecover's time and token costs are simulated. The measurement unit for live latency is elapsed seconds for an entire run with concurrent API traffic. It includes the original execution and any recovery. Experiments used up to 14 simultaneous requests and the concurrency varied between batches.

All 1,818 rows are present, including unsuccessful trials. One WorkBench claim-rerun trial (task 160, seed 0, inflight) ended incomplete before the fault fired and stays in the scheduled denominator. All clean and fault-scheduled outcomes, costs and effect counts are available per run. Success means the checker accepted the final outcome and effect history. This experiment has clean controls but no fault-without-recovery arm, so the success counts cannot establish rescue rates. The pinned WorkBench executor dispatches at most one planned call per tool. Its effect counts therefore cover only dispatched calls. Changes to the executor require a fresh measurement. Three seeds give limited evidence of variability. UndoBench uses scripted plans and an adapter-provided read-only state summary. Its three-seed experiment covers the development split. The earlier single-transfer experiment used a different prompt and is archived separately. [Original transfer log](evidence/transfer-wire.jsonl) These adaptations are evaluated with our workflow and scoring protocol.

## Inspect and reproduce

From the repository root, run `python3 artifacts/three-seed/summarize.py` to validate the cell matrix and print the clean and faulted results, whole-run costs and paired ablation outcomes. This reads the committed CSV and requires only the Python standard library. [Per-run measurements](runs.csv) · [Full tables](tables.md) · [Experiment instructions](runners/README.md)

# Three-seed recovery results

Table 3 of the [final report](../../docs/recovery-study/report.pdf#page=5) compares five policies on the same 156 scheduled fault cases per model. Across seeds 0, 1, and 2, each policy faced 30 coding cases, 72 workplace cases, 12 incident-response or order-fulfillment cases, and 42 UndoBench cases. Safe completion requires both a correct final outcome and an acceptable history of tool actions.

Run the following from the repository root to reproduce the comparison from the saved results. It uses the Python standard library.

```sh
python3 artifacts/three-seed/summarize.py
```

| Evidence | What it contains |
|---|---|
| [DeepSeek rows](runs.csv) and [Muse rows](muse-live-runs.csv) | Per-run outcomes, tokens, and time, including clean controls and failed trials. |
| [DeepSeek execution logs](evidence/deepseek-execution-logs.jsonl.gz) and [Muse execution logs](evidence/muse-execution-logs.jsonl.gz) | Recorded stages and tool activity for the live runs. WorkBench records aggregate event counts. |
| [Runner guide](runners/README.md) | Workload setup, pinned revisions, and commands for collecting fresh results. |

The CSVs also include the WorkBench fallback comparison. The DeepSeek CSV includes the separately scored ParaRecover simulation. The summary script selects the four live workloads and five policies for Table 3.

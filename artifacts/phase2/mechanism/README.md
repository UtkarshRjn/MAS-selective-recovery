# Phase 2 mechanism-suite results

These are the rows behind the mechanism-suite numbers in the final report: the policy comparison, the action gate × claim invalidation ablation, the baselines without a pre-effect gate, the boundary suite, and the ParaRecover two-fault motifs. The suites use deterministic agents, so they make no model calls and cost nothing to rerun. Time and tokens are simulated by those agents. Do not compare them with the hosted-model or Qwen numbers.

```bash
uv run python analysis/phase2_tables.py            # rebuilds every table from these rows
uv run python analysis/phase2_tables.py --check    # also fails if a number quoted in the report changed
```

## What is here

Each directory holds one suite and template. It contains the run's `manifest.json` (code identity, configuration hash, and the frozen cases) and its append-only `rows.jsonl`, gzipped.

| Directory | Suite | Fault runs | Policies |
|---|---|---:|---|
| `mechanism-dev-source_check/` | Families A–F, dev templates | 1,680 | core: restart, suffix, coarse, claim_rerun, verify_before, online, advisory |
| `mechanism-test-source_check/` | Families A–F, held-out templates | 1,680 | same |
| `ablation-dev-source_check/` | Families A–F, dev templates | 3,840 | the gate × invalidation 2×2, cancellation, fencing, versioning, and boundary controls |
| `ablation-test-source_check/` | Families A–F, held-out templates | 3,840 | same |
| `extended-dev-source_check/` | Families A–F, dev templates | 1,440 | online and the "-style" adaptations, including post-hoc repair |
| `extended-test-source_check/` | Families A–F, held-out templates | 1,440 | same |
| `boundary-dev-source_check/` | G, H, lost acknowledgment, revocation, contention | 2,200 | core plus online_cas, online_no_lock, naive_retry, no_reconcile |
| `pararecover-dev-source_check/` | Twelve ParaRecover Level-2 two-fault motifs | 1,260 | core |
| **Total** | | **17,380** | |

Each family runs under four detection-timing schedules and ten seeds, with a clean twin for every fault run. Clean twins are in the rows but not in the counts above. [The evaluation guide](../../../evals/monitor-evaluation.md) describes the families, policies, and outcome classes.

## How they were produced

Code revision `6eb816f` (branch `eval-extension`, PR #28), with a clean working tree. Python 3.14 on macOS arm64.

```bash
for suite in mechanism ablation extended; do
  uv run agentrec mechanism run --suite $suite --seeds 10 --out runs/
  uv run agentrec mechanism run --suite $suite --seeds 10 --template test --out runs/
done
uv run agentrec mechanism run --suite boundary    --seeds 10 --out runs/
uv run agentrec mechanism run --suite pararecover --seeds 10 --out runs/
```

No row has an infrastructure error. A row marked `stalled: true` is an outcome, not a harness failure: the policy stopped making progress, and the run is scored as incomplete. Examples are the gate-on, invalidation-off runs whose held effects never get repaired support. Among the core policies only one `advisory` run stalls, and no clean run of a core policy does. The runs are deterministic. Rerunning the mechanism dev suite at this revision reproduced all 2,100 rows. Only the wall-clock fields `wall_s` and `lock` differed.

To use the `agentrec mechanism summary` or `compare` commands on a directory, unzip its rows first: `gunzip -k rows.jsonl.gz`.

These rows predate the review fixes merged in pull request #36. That change removed `unversioned_handoff`, which duplicated `no_applicability`, so a rerun on the current code produces 3,600 ablation fault runs per template instead of 3,840, and 16,900 fault runs in total instead of 17,380. In such a rerun every count quoted below is unchanged except one: held-out `storm_style` completes 124 of 240 runs safely instead of 125. The tables here are built from the saved rows.

## What the rows show

- **Every gated policy is safe; they differ in cost.** Six of the seven core policies complete 240/240 fault runs safely on both templates. `advisory`, which publishes corrections without invalidating, completes 239/240 on dev and 240/240 on held-out. No core policy emits a forbidden effect. Online and claim_rerun keep all independent work. Restart keeps none and wastes about twice the model time.
- **Bookkeeping is cheap.** On the dev templates each core policy other than advisory takes the monitor's lock 247–278 times per fault run and holds it for 1.1–1.5 ms in total. The longest single hold is 5.0 ms. These lock times are real wall-clock time, unlike model time and tokens. Online makes 7.7 checker calls per fault run and restart 9.3. Each makes 6.3 on a clean run. Online and verify_before restore a failed output in 5.6 simulated seconds on average, the other four in 6.4–6.8.
- **The gate gives safety; invalidation gives completion.** With the gate off, 60 of 240 runs emit a forbidden effect even with invalidation on. With invalidation off, the gate blocks every forbidden effect, but 96 runs never finish. Only both together complete 240/240. Exact McNemar tests against online give p < 1e-17 for each ablation. The held-out templates match.
- **Without a pre-effect gate, faults escape.** Post-hoc repair completes 40/240 safely, with a forbidden effect in the other 200. The STORM-style adaptation completes 126/240.
- **A report must name the code it tested.** When a test report is not bound to the artifact version it checked (`no_applicability`), family B, where a true report for one patch is reused for the next, completes 0/40 safely. 22 dev runs and 20 held-out runs emit a forbidden effect. Every other family still completes 40/40.
- **Limits.** In the boundary suite, every core policy completes only 70–74% safely, because the monitor's lock does not protect external state. Compare-and-set at the target raises online to 85%.
- **Where the boundary suite fails.** In family H, two sellers see the last unit and an address changes after its check. Online completes 1/40 safely and emits a forbidden effect in the other 39. Restart completes 7/40. Compare-and-set raises online to 30/40 with no forbidden effect. When a verified quote changes at its source, 10 of 40 online runs emit a forbidden effect. Online completes all 40 lost-acknowledgment runs. Without reconciliation, 30 of 40 end with an uncertain effect. A naive retry charges twice in 30. In G, online completes 30/40, and the other 10 stop safely without finishing.

"-style" policies are our adaptations of published mechanisms. Their failures here are failures of the adaptation, not of the published system. The ParaRecover motifs execute plans under the monitor, so they are not a ParaRecover score.

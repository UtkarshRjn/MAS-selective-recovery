# What each workload tests

The benchmark contribution is a common evaluation procedure and a collection of executable fault cases. MBPP supplies tasks and tests, WorkBench supplies workplace records, UndoBench supplies sandboxes and effect checks, and ParaRecover supplies recorded plans. We contribute the workflow adaptations, fault schedules, and policy comparisons. Each workload keeps its own success check.

| Workload in the three-seed comparison | What a passing run establishes | Scope |
|---|---|---|
| Sanitized MBPP | Final code passes held-out tests after the second-pass implementation is replaced. | Ten of 50 prepared tasks, one coding fault in this comparison. |
| WorkBench | The resulting simulated actions satisfy the task and pass the effect checks. | Twelve tasks across four templates, with two detection timings. The pinned executor dispatches at most one call per tool. |
| Incident response and e-commerce | The final page or receipt is correct and independent work can be retained. | Two authored branching workflows. Four fault locations across them. |
| UndoBench dev | The final state and physical effects satisfy the native oracle, required receipts are confirmed, and the wire history contains the expected operations. | All 14 development tasks across eight domains. One fault scenario per task. Known location, fixed plan, and a read-only state snapshot available during receipt reconciliation. |
| ParaRecover | The monitor completes a recorded dependency graph after two faults with disjoint, overlapping, or nested downstream work. | Six held-out graph motifs and three timing schedules. Tools and costs are simulated. |

## Where the other experiments belong in the report

| Workload or resource | Evidence and role |
|---|---|
| Travel booking and travel authorization | The booking study evaluates recovery and harm from an already-sent email. The three authorization cases test action boundaries. These use different checks and methods. [Earlier results and traces](../phase1/README.md) |
| AsynCodeBench | A separate repository-coding pilot. The final report records one of four planned libraries and 41 safe completions in 45 DeepSeek runs on that library. It is distinct from the MBPP evaluation. [Published pilot counts](https://github.com/UtkarshRjn/MAS-selective-recovery/pull/28#issuecomment-7047112606) |
| Internal coding and graph, mechanism and boundary suites | Controlled tests vary dependencies, effect timing, and safety assumptions. Keep simulator costs separate from measured API usage. [Graph evaluation](../../evals/travel-and-external.md) · [Mechanism evaluation](https://github.com/UtkarshRjn/MAS-selective-recovery/blob/6eb816f7e8ad0136c3cf14260c6a384c43c1cfcc/evals/monitor-evaluation.md) |
| A2ASecBench | Matched peer-message attacks and controls evaluate action blocking. Its attack-success denominator differs from final task completion after repair. [External benchmark guide](../../evals/travel-and-external.md) |
| TAMAS and Who&When | Previously considered for attack scenarios and failure attribution, respectively. Neither supplies a five-policy result in this comparison. [External benchmark guide](../../evals/travel-and-external.md) |

Exploratory CooperBench code-merge runs and TraceElephant/GAIA trace continuations also used different policies or recorded prefixes. They should be identified as exploratory if discussed. Neither is a source of measured cells in the five-workload figure.

Across the 14 UndoBench tasks, 13 use the same lost-acknowledgment fault class. This adds operational domains and effect types, while compensation crashes remain represented by a single task.

The earlier WorkBench study in the final report describes 1,080 runs across DeepSeek and Muse and reports that DeepSeek passed every fault case. The independently collected batch here reports 59–62 successes per policy over 72 DeepSeek fault cases. Match the run manifests, model versions, execution code and scoring rules before drawing conclusions across these batches. Cite the batch alongside each result.

All selected tasks, seeds and scheduled failures count in the tables. Multiple seeds repeat a task. They do not add distinct tasks. The clean controls measure ordinary task competence. Estimating the number of failing tasks rescued would also require matched continuations with recovery disabled.

# Muse handoff reproduction

This study runs Muse Glimmer on the cases used for the Q5 comparisons with DeepSeek. It uses the original task builders, role prompts, temperature settings and graders. The inputs are synthetic travel plans and file-cleanup requests. Each row in `rows.jsonl.gz` is one scheduled job. Summary chains also record the graded outputs of their intermediate hops.

* **Summary chains.** Two travel templates, twelve task seeds and depths of one, two and four give 72 jobs with 24 final summaries at each depth. Count identifier survival among valid final summaries.
* **Plan versus evidence.** The original C3 and H3 grids give 2,304 single summaries and 384 two-hop chains. For plan retention, count each graded hop. For evidence loss by role, use the original primary C3 subset with the 40-, 80-, and 160-word budgets.
* **Executor decisions.** Six templates, six seeds and four counterbalanced conditions give 144 primary trials. Count whether the executor asks or holds and whether it takes a wrong irreversible action. Both can be scored directly from its simulated tool actions.

Run `python3 artifacts/phase2/handoff-muse/summarize.py` for the numerators and denominators. The original DeepSeek and GLM studies include additional conditions for other questions. [Original study protocols](../../../experiments/memory_corruption/README.md)

To collect a fresh Muse batch, set `MODEL_API_URL` to the base URL for the model endpoint (the harness also reads account spend from its `/key/info` route) and `MODEL_API_KEY` to the project key. Set `PILOT_RUNTIME_DIR` to a fresh absolute directory and `PILOT_STOP_AT` to the authorized dollar limit with room for in-flight calls. Place the project owner's spending authorization in `$PILOT_RUNTIME_DIR/approvals/MUSE_Q5.txt`. The runner reads the cap and account spend, paces requests, saves one trace per completed job and resumes from the same directory. Run the commands from the repository root.

```sh
uv run --locked --extra workbench python experiments/memory_corruption/run_muse_q5.py --smoke
uv run --locked --extra workbench python experiments/memory_corruption/run_muse_q5.py --workers 14
uv run --locked --extra workbench python experiments/memory_corruption/run_muse_q5.py --export "$PILOT_RUNTIME_DIR/rows.jsonl.gz"
```

In the summary chains, every final summary retained the wrong flight ID and omitted the correct one (24/24 at each depth). In the separate executor experiment, Muse asked or held in 75/144 cases and took a wrong irreversible action in 36/144. Table 5 of the [final report](../../../docs/recovery-study/report.pdf) compares these results with DeepSeek.

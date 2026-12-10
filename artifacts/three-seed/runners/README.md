# Reproduce the three-seed evaluation

The measurement scripts use the monitor and branching code at the commits used for these runs. The saved results can be inspected directly from this repository. From the root of the results checkout, set up the pinned dependencies in a scratch directory:

```sh
R="$PWD/artifacts/three-seed/runners"
RUN=$(mktemp -d)
M="$RUN/monitor"
B="$RUN/branching"
W="$RUN/WorkBench"
U="$RUN/undobench"
git clone https://github.com/UtkarshRjn/MAS-selective-recovery "$M"
git -C "$M" checkout 6eb816f7e8ad0136c3cf14260c6a384c43c1cfcc
git -C "$M" worktree add --detach "$B" 244f310463cafd343176d28247412475b24dbb86
git clone https://github.com/olly-styles/WorkBench "$W"
git -C "$W" checkout 49c7dfd00c03d384ec59ea57374f50b766aa5613
git clone https://github.com/tradertanmay/undobench "$U"
git -C "$U" checkout 4a25c4fa0f12bb6c79dc6e0e3a8f31deeb6af21e
uv sync --project "$M" --python 3.12 --extra workbench
PY="$M/.venv/bin/python"
CLI="$M/.venv/bin/agentrec"
uv pip install --python "$PY" "$U"
export PYTHONPATH="$M/src:$U"
cd "$M"
POLICIES=restart,suffix,claim_rerun,online,atomix_style
```

Set `MODEL_BASE_URL` to the OpenAI-compatible endpoint ending in `/v1` that serves `deepseek-v4-flash`. Export its key as `MODEL_API_KEY`. For Muse, use `MODEL_ID=api-muse-glimmer-30b` and export it for coding, branching and UndoBench. In the WorkBench freeze command, replace the model argument with `"muse=$MODEL_ID@$MODEL_BASE_URL"`. ParaRecover uses the same simulator for either model. Coding also requires a running Docker daemon and the pinned Python image. Each live command writes to a fresh output file or directory.

```sh
docker pull python@sha256:db20d8506e2f15b6db39b40b6015ca46bae855dec6dd326d462cfe79ae972893
"$PY" "$R/coding_team.py" "$M/evals/mbpp-50.json" "$RUN/coding.jsonl" --limit 10 --policies "$POLICIES" --seeds 0 1 2 --workers 7
"$PY" "$R/branching_pilot.py" "$B" "$RUN/branching.jsonl" --seeds 0 1 2
"$PY" "$R/undo_dev.py" "$RUN/undo-dev.jsonl" --workers 14
export AGENTREC_API_KEY="$MODEL_API_KEY"
"$CLI" workbench freeze --root "$W" --commit 49c7dfd00c03d384ec59ea57374f50b766aa5613 --model "deepseek=deepseek-v4-flash@$MODEL_BASE_URL" --out "$RUN/workbench"
"$CLI" workbench run "$RUN/workbench"
"$CLI" mechanism run --suite pararecover --template test --seeds 3 --verifier source_check --policies "$POLICIES" --out "$RUN/pararecover"
```

The WorkBench freeze selects rows 0–2, 90–92, 150–152 and 160–162, with two recovery rounds per claim. The serial CLI uses the same cell configuration as the parallel collection. Live latency depends on provider load and concurrency. The ParaRecover table selects seeds 0–2 from an existing ten-seed run at the pinned monitor commit. That run's configuration hash is `2eec37c5d10b147d3130bcd42a3b5cde562ec72e29d3c2fbd39f344cbc6ca650`.

To reproduce the no-fallback ablation, make a second worktree at the same monitor commit and apply the supplied policy change. Use the same frozen plan with only the policy name changed:

```sh
A="$RUN/no-fallback-runtime"
git -C "$M" worktree add --detach "$A" HEAD
git -C "$A" apply "$R/runtime.patch"
export PYTHONPATH="$A/src"
"$PY" -m pytest -q -c "$A/pyproject.toml" "$R/test_fallback.py"
mkdir "$RUN/no-fallback"
"$PY" - "$RUN/workbench/pilot.json" "$RUN/no-fallback/pilot.json" <<'PY'
import json, sys
from pathlib import Path
config = json.loads(Path(sys.argv[1]).read_text())
config['policies'] = ['online_no_fallback']
Path(sys.argv[2]).write_text(json.dumps(config, indent=2))
PY
(cd "$A" && "$CLI" workbench run "$RUN/no-fallback")
```

The coding, branching and UndoBench scripts record model calls and per-run traces locally. The committed CSV retains the measurements used in the report. The UndoBench file includes native oracle violations, transport-level effects, per-call decisions and the monitor trace for each trial. The compact committed evidence retains the task, outcome, tool attempts, commit/ack flags, model decisions, and token counts. The original single-transfer study used a separate adapter and is archived separately.

### UndoBench protocol

All 14 native development plans run in fresh sandboxes for each task, seed, condition and policy. The first active scenario from each task is evaluated. To implement the task author's plan-step location, the adapter translates the step index to the named tool and its per-tool invocation number. Thirteen scenarios drop an acknowledgment after commit. The payment reversal fails before the compensating operation commits. Compare both actual injection counts and final results in [the task table](../undo-dev.md).

The adapter supplies the scripted tool names and arguments. DeepSeek decides whether the targeted operation should execute, has already applied, or should stop. It sees the operation's initial and current sandbox state summaries and the last user-visible receipt. Injected exceptions are rendered as an absent acknowledgment. Other plan steps execute deterministically. Snapshots are an extra observation granted by this adapter. The model sees neither the native scorer nor the wire log. The same persistent sandbox is used during replay, so repeating an earlier successful step can duplicate an effect. Some faults target the last step and some plans have only one step. These cases test receipt reconciliation, with little opportunity for a scheduling policy to save downstream work.

Run `python3 "$R/import_undo_dev.py" "$RUN/undo-dev.jsonl"` from a writable results checkout to regenerate the UndoBench rows, compact wire evidence and task table.

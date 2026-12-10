# Reproduce the three-seed evaluation

The measurement scripts use the monitor and branching code at the commits used for these runs. The results can be inspected on main without either checkout. From the root of the results checkout, set up the pinned dependencies in a scratch directory:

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

Set `MODEL_BASE_URL` to the OpenAI-compatible endpoint ending in `/v1` that serves `deepseek-v4-flash`. Export its key as `MODEL_API_KEY`. Coding also requires a running Docker daemon and the pinned Python image. Each live command writes to a fresh output file or directory.

```sh
docker pull python@sha256:db20d8506e2f15b6db39b40b6015ca46bae855dec6dd326d462cfe79ae972893
"$PY" "$R/coding_team.py" "$M/evals/mbpp-50.json" "$RUN/coding.jsonl" --limit 10 --policies "$POLICIES" --seeds 0 1 2 --workers 7
"$PY" "$R/branching_pilot.py" "$B" "$RUN/branching.jsonl" --seeds 0 1 2
"$PY" "$R/undo_transfer.py" "$RUN/transfer.jsonl" --seeds 0 1 2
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

The coding, branching and transfer scripts record model calls and per-run traces locally. The committed CSV retains the measurements used in the report. The two evidence files retain the transfer call history and the selected branching stage attempts.

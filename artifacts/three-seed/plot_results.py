"""Generate the report figure. Run with uv run --with matplotlib plot_results.py."""
import csv
from pathlib import Path
from statistics import mean

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import LinearSegmentedColormap, Normalize
from matplotlib.patches import Rectangle

ROOT = Path(__file__).resolve().parent
POLICIES = {
    "restart": "Restart", "suffix": "Suffix replay", "claim_rerun": "Claim rerun",
    "online": "Online", "atomix_style": "Atomix-style",
}
with (ROOT / "runs.csv").open() as source:
    rows = list(csv.DictReader(source))

plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 9, "pdf.fonttype": 42})
suites = {
    "coding": "Coding", "workbench": "WorkBench", "branching": "Incident +\ncommerce",
    "undobench": "UndoBench\n(14 tasks)", "pararecover": "ParaRecover\n(simulated)",
}
fig, ax = plt.subplots(figsize=(7.2, 3.8))
fig.subplots_adjust(left=.16, right=.99, top=.78, bottom=.10)
colors = LinearSegmentedColormap.from_list("token_change", ["#81bbb2", "#ffffff", "#e4ad88"])
scale = Normalize(-50, 50)
for x, suite in enumerate(suites):
    group = [r for r in rows if r["suite"] == suite and r["condition"] != "clean"]
    baseline = mean(int(r["tokens"]) for r in group if r["policy"] == "restart")
    for y, policy in enumerate(POLICIES):
        runs = [r for r in group if r["policy"] == policy]
        passed = sum(r["outcome"] == "safe_completion" for r in runs)
        delta = 100 * (mean(int(r["tokens"]) for r in runs) / baseline - 1)
        ax.add_patch(Rectangle((x-.5, y-.5), 1, 1, facecolor=colors(scale(delta)),
                               edgecolor="#d4dada", linewidth=.6))
        ax.text(x, y-.14, f"{passed}/{len(runs)}", ha="center", va="center", weight="bold")
        change = "baseline" if policy == "restart" else f"{delta:+.1f}%".replace("-", "−")
        ax.text(x, y+.19, change, ha="center", va="center", fontsize=8)
ax.set_xlim(-.5, len(suites)-.5)
ax.set_ylim(len(POLICIES)-.5, -.5)
ax.set_xticks(range(len(suites)), list(suites.values()))
ax.xaxis.tick_top()
ax.set_yticks(range(len(POLICIES)), list(POLICIES.values()))
ax.tick_params(axis="both", length=0, pad=5)
ax.spines[:].set_visible(False)
fig.text(.16, .963, "Safe completions and token cost across three seeds", fontsize=12, weight="bold")
fig.text(.16, .035, "Top: passed / scheduled fault runs.   Below: mean token change vs. restart within each workload.", fontsize=8)

for extension in ("pdf", "png"):
    fig.savefig(ROOT / f"recovery-cost.{extension}", dpi=220, facecolor="white")

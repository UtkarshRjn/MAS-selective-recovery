"""Generate the report figure. Run with uv run --with matplotlib plot_results.py."""
import csv
from pathlib import Path
from statistics import mean

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter, MultipleLocator

ROOT = Path(__file__).resolve().parent
POLICIES = {
    "restart": "Restart", "suffix": "Suffix replay", "claim_rerun": "Claim rerun",
    "online": "Online", "atomix_style": "Atomix-style",
}
with (ROOT / "runs.csv").open() as source:
    rows = list(csv.DictReader(source))

plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 9, "pdf.fonttype": 42})
fig, axes = plt.subplots(1, 2, figsize=(7.2, 2.95))
fig.subplots_adjust(left=.145, right=.91, bottom=.23, top=.79, wspace=.6)
for ax, suite, title, limit, interval in zip(
    axes, ("coding", "workbench"), ("Coding", "WorkBench"), (6500, 23000), (2000, 10000)
):
    ax.set_title(title, loc="left", weight="bold", pad=22)
    ax.text(1.02, 1.04, "Passed", transform=ax.transAxes, fontsize=8, weight="bold")
    for y, policy in enumerate(POLICIES):
        runs = [r for r in rows if r["suite"] == suite and r["policy"] == policy
                and r["condition"] != "clean"]
        tokens = mean(int(r["tokens"]) for r in runs)
        passed = sum(r["outcome"] == "safe_completion" for r in runs)
        ax.barh(y, tokens, height=.48, color="#397890")
        ax.text(tokens-130*limit/6500, y, f"{tokens/1000:.1f}k", va="center",
                ha="right", fontsize=8, color="white", weight="bold")
        ax.text(1.02, y, f"{passed}/{len(runs)}", transform=ax.get_yaxis_transform(),
                va="center", fontsize=9)
    ax.set_ylim(4.6, -.6)
    ax.set_xlim(0, limit)
    ax.set_yticks(range(5), list(POLICIES.values()) if suite == "coding" else [])
    ax.xaxis.set_major_locator(MultipleLocator(interval))
    ax.xaxis.set_major_formatter(FuncFormatter(lambda x, pos: f"{x/1000:g}k" if x else "0"))
    ax.tick_params(axis="both", length=0, pad=4)
    ax.set_xlabel("Mean tokens per run", fontsize=9, labelpad=5)
    ax.set_axisbelow(True)
    ax.grid(axis="x", color="#dddddd", linewidth=.65)
    ax.spines[:].set_visible(False)

for extension in ("pdf", "png"):
    fig.savefig(ROOT / f"recovery-cost.{extension}", dpi=220, facecolor="white")

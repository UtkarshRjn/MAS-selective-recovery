# Branching OpenRouter and UndoBench `dev` results

Raw evaluation evidence for the branching benchmarks (Incident Response and E-Commerce) and the `agentrec_saga:v2` UndoBench adapter.

```bash
PYTHONPATH=src python3 analysis/summarize.py artifacts/branching-openrouter/rows.jsonl
```

## Files

| File | Coverage | Model / Runner | Reproduction command |
|---|---|---|---|
| `rows.jsonl` | 54 live offline branching rows: `ecommerce` (`stale_discount`, `wrong_carrier`) and `incident` (`wrong_commit`, `bad_service`), seeds `0,1,2`, methods `none,restart,coarse,support`. | OpenRouter `nvidia/nemotron-3.5-super-vl:free` ($0.00 spend, temperature `0.0`, seed `0`) | `PYTHONPATH=src python3 -m agentrec.runner --llm server --base-url https://openrouter.ai/api/v1 --model nvidia/nemotron-3.5-super-vl:free --api-key-file data/openrouter_key.txt branching --domain both --mode offline --tasks 3 --faults stale_discount,wrong_carrier,wrong_commit,bad_service --methods restart,coarse,support` |
| `undobench_dev_compare.json` | 14-pair UndoBench `dev` suite comparison across `naive`, `vbr`, `saga`, `agentrec:v1`, and `agentrec_saga:v2` (seed `42`). | UndoBench scripted agent (`RecoverBench`) | `PYTHONPATH=src python3 -m agentrec.runner undobench compare --suite dev --seeds 42` |

> Note on `--mode online`: Online branching runs in `src/agentrec/branching.py` exercise `MonitorRuntime` concurrency, fencing, invalidation, and action-contract gating over scripted async tasks (12 tokens/call) rather than live LLM prompts. Live LLM evaluation in `rows.jsonl` covers offline branching (`--mode offline`).

## What the rows show

### Offline branching on OpenRouter (`rows.jsonl`)

Clean runs succeeded on 3/3 `ecommerce` seeds (mean 9,548 tokens) and 3/3 `incident` seeds (mean 10,856 tokens). On eligible fault runs where the fault changed the outcome:

| Domain | Fault | Method | n | task_ok | token/restart | latency/restart | valid_work |
|---|---|---|---:|---:|---:|---:|---:|
| ecommerce | `stale_discount@evaluate_promo` | `restart` | 3 | 100% | 1.00 | 1.00 | 0% |
| ecommerce | `stale_discount@evaluate_promo` | `coarse` | 3 | 100% | 0.72 | 0.62 | 67% |
| ecommerce | `stale_discount@evaluate_promo` | `support` | 3 | 100% | 0.60 | 0.54 | 100% |
| ecommerce | `wrong_carrier@quote_shipping` | `restart` | 3 | 100% | 1.00 | 1.00 | 0% |
| ecommerce | `wrong_carrier@quote_shipping` | `coarse` | 3 | 100% | 0.70 | 0.64 | 67% |
| ecommerce | `wrong_carrier@quote_shipping` | `support` | 3 | 100% | 0.62 | 0.58 | 100% |
| incident | `wrong_commit@inspect_deploys` | `restart` | 2 | 50% | 1.00 | 1.00 | 0% |
| incident | `wrong_commit@inspect_deploys` | `coarse` | 2 | 50% | 0.56 | 0.48 | 67% |
| incident | `wrong_commit@inspect_deploys` | `support` | 2 | 50% | 0.53 | 0.42 | 100% |

### UndoBench `dev` comparison (`undobench_dev_compare.json`)

| Method | Pairs | Control | RSR | CRSR | EOR | DER | MER |
|---|---:|---:|---:|---:|---:|---:|---:|
| `naive` | 14 | 100.0% | 35.7% | 35.7% | 35.7% | 64.3% | 0.0% |
| `vbr` | 14 | 100.0% | 64.3% | 64.3% | 64.3% | 0.0% | 21.4% |
| `saga` | 14 | 100.0% | 35.7% | 35.7% | 35.7% | 64.3% | 0.0% |
| `agentrec:v1` | 14 | 100.0% | 64.3% | 64.3% | 64.3% | 0.0% | 21.4% |
| `agentrec_saga:v2` | 14 | 100.0% | 85.7% | 85.7% | 85.7% | 0.0% | 14.3% |

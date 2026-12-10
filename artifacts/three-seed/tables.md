# Three-seed results

Costs are means over all scheduled fault runs. ParaRecover uses simulated tokens and seconds. All other suites report live model usage and wall time.

| Workload | Policy | Clean safe | Fault-scheduled safe | Mean tokens | Mean seconds |
|---|---|---:|---:|---:|---:|
| coding | restart | 28/30 | 27/30 | 5,699 | 35.55 |
| coding | suffix | 30/30 | 29/30 | 3,676 | 39.40 |
| coding | claim_rerun | 28/30 | 28/30 | 3,568 | 38.22 |
| coding | online | 29/30 | 30/30 | 3,997 | 39.73 |
| coding | atomix_style | 28/30 | 29/30 | 3,411 | 34.38 |
| workbench | restart | 31/36 | 59/72 | 18,839 | 91.76 |
| workbench | suffix | 35/36 | 60/72 | 19,964 | 97.84 |
| workbench | claim_rerun | 33/36 | 62/72 | 14,873 | 76.13 |
| workbench | online | 31/36 | 59/72 | 20,733 | 110.62 |
| workbench | atomix_style | 33/36 | 61/72 | 13,553 | 68.41 |
| workbench | online_no_fallback | 27/36 | 53/72 | 21,656 | 114.99 |
| branching | restart | 6/6 | 12/12 | 2,481 | 5.23 |
| branching | suffix | 6/6 | 12/12 | 2,000 | 5.17 |
| branching | claim_rerun | 6/6 | 12/12 | 1,663 | 4.57 |
| branching | online | 6/6 | 12/12 | 1,696 | 5.06 |
| branching | atomix_style | 6/6 | 12/12 | 1,668 | 3.58 |
| undobench | restart | 40/42 | 24/42 | 949 | 7.73 |
| undobench | suffix | 40/42 | 36/42 | 937 | 7.42 |
| undobench | claim_rerun | 41/42 | 37/42 | 937 | 7.28 |
| undobench | online | 42/42 | 36/42 | 1,398 | 10.01 |
| undobench | atomix_style | 41/42 | 37/42 | 973 | 7.56 |
| pararecover | restart | 18/18 | 54/54 | 12,253 | 27.47 |
| pararecover | suffix | 18/18 | 54/54 | 10,091 | 26.79 |
| pararecover | claim_rerun | 18/18 | 54/54 | 9,195 | 26.91 |
| pararecover | online | 18/18 | 54/54 | 10,580 | 23.93 |
| pararecover | atomix_style | 18/18 | 54/54 | 9,195 | 26.91 |

Of 72 matched WorkBench fault cases, both policies passed 48, only fallback passed 11, only retry passed 5, and neither passed 8.

Validated 1,818 unique scheduled runs.

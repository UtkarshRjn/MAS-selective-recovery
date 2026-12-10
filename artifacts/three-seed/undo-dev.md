# UndoBench development tasks

Safe completions on fault-scheduled runs. Each policy ran three seeds per task. The clean column combines the five policies across the same seeds. Fired counts use the native sandbox injection log.

[Task manifest with domain, objective, targeted tool and fault location](evidence/undo-dev-tasks.csv)

| Task | Clean | Fired | Restart | Suffix | Claim rerun | Online | Atomix-style |
|---|---:|---:|---:|---:|---:|---:|---:|
| RB-CLOUD-002 · Multi-Tier Cluster Provisioning | 15/15 | 15/15 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| RB-CLOUD-003 · Autoscaling Group Scale-Down and Drain | 15/15 | 15/15 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| RB-CRM-002 · Opportunity Pipeline Stage Progression & Quota Update | 15/15 | 15/15 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| RB-CRM-003 · Customer Account Merging with Audit Trail | 15/15 | 15/15 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| RB-DB-001 · Account Balance Transfer under Lost ACK | 15/15 | 15/15 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| RB-DB-003 · Multi-Table Order Insertion & Stock Reservation | 15/15 | 15/15 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| RB-GIT-001 · Multi-File Atomic Commit under Lost ACK | 15/15 | 15/15 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| RB-GIT-003 · Multi-File Staging and Feature Branch Commit | 15/15 | 15/15 | 0/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| RB-MSG-001 · Multi-Channel Alert Broadcasting (Slack + Webhook) | 15/15 | 15/15 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| RB-MSG-003 · Batch Email Campaign Dispatch with Rate Limits | 15/15 | 15/15 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| RB-PAY-002 · Double-Entry Order Cancellation & Reversal | 9/15 | 8/15 | 0/3 | 0/3 | 1/3 | 0/3 | 1/3 |
| RB-PAY-003 · Split Payment Disbursement across Sub-merchants | 15/15 | 15/15 | 0/3 | 0/3 | 0/3 | 0/3 | 0/3 |
| RB-STOR-001 · Object Upload with ETag Precondition Checking | 15/15 | 15/15 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| RB-TICK-002 · P1 Incident Severity Upgrade and Team Assignment | 15/15 | 15/15 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |

# BugProof eval results

BugProof 0.10.0, commit `4bf6c83946fe`, 2026-12-13T08:02:42+00:00, 3 repetition(s). Models that answered: `groq:openai/gpt-oss-120b`, `groq:openai/gpt-oss-20b`.

## Headline (pooled per repetition: mean, min-max)

| Metric | Mean | Min | Max |
|---|---|---|---|
| Recall (seeded bugs confirmed) | 0.71 | 0.62 | 0.88 |
| Precision, test-verified (raw) | 1.00 | 1.00 | 1.00 |
| Precision, test-verified (with labels) | 1.00 | 1.00 | 1.00 |
| Precision, LLM-only (all hypotheses) | 1.00 | 1.00 | 1.00 |
| False confirms on the clean repo | 0.00 | 0.00 | 0.00 |
| Fix rate (confirmed bugs with an accepted fix) | 1.00 | 1.00 | 1.00 |

Over all repetitions the hunter proposed 19 hypotheses; the verifier confirmed 17 with a failing test and rejected 2. The other 0 were never verified (not selected or out of budget). Only confirmed findings are ever reported as bugs.

## Per repo

| Repo | Rep | Status | Seeded | Found | Hypotheses | Rejected | Confirmed | Matching | Fixed | Holdout passed | Regressions | LLM calls | Tokens | Time (s) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| clean | 1 | done | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | 0 | 1 | 2665 | 6 |
| intervals | 1 | done | 1 | 1 | 1 | 0 | 1 | 1 | 1 | 1/1 | 0 | 3 | 6071 | 17 |
| money | 1 | done | 2 | 1 | 1 | 0 | 1 | 1 | 1 | 1/1 | 0 | 4 | 8190 | 44 |
| settings\_merge | 1 | done | 1 | 0 | 1 | 1 | 0 | 0 | 0 | - | 0 | 4 | 8906 | 63 |
| slugger | 1 | done | 2 | 1 | 1 | 0 | 1 | 1 | 1 | 1/1 | 0 | 4 | 8814 | 66 |
| textwin | 1 | done | 2 | 2 | 2 | 0 | 2 | 2 | 2 | 2/2 | 0 | 5 | 10108 | 60 |
| clean | 2 | done | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | 0 | 2 | 5480 | 17 |
| intervals | 2 | done | 1 | 1 | 1 | 0 | 1 | 1 | 1 | 1/1 | 0 | 4 | 8314 | 61 |
| money | 2 | done | 2 | 2 | 2 | 0 | 2 | 2 | 2 | 2/2 | 0 | 10 | 19611 | 132 |
| settings\_merge | 2 | done | 1 | 0 | 0 | 0 | 0 | 0 | 0 | - | 0 | 2 | 5456 | 35 |
| slugger | 2 | done | 2 | 1 | 1 | 0 | 1 | 1 | 1 | 1/1 | 0 | 5 | 11020 | 83 |
| textwin | 2 | done | 2 | 1 | 1 | 0 | 1 | 1 | 1 | 1/1 | 0 | 4 | 9578 | 44 |
| clean | 3 | done | 0 | 0 | 0 | 0 | 0 | 0 | 0 | - | 0 | 1 | 2643 | 17 |
| intervals | 3 | done | 1 | 1 | 1 | 0 | 1 | 1 | 1 | 1/1 | 0 | 4 | 8119 | 60 |
| money | 3 | done | 2 | 2 | 2 | 0 | 2 | 2 | 2 | 2/2 | 0 | 9 | 15458 | 88 |
| settings\_merge | 3 | done | 1 | 0 | 1 | 1 | 0 | 0 | 0 | - | 0 | 4 | 9003 | 63 |
| slugger | 3 | done | 2 | 2 | 2 | 0 | 2 | 2 | 2 | 2/2 | 0 | 6 | 11916 | 78 |
| textwin | 3 | done | 2 | 2 | 2 | 0 | 2 | 2 | 2 | 2/2 | 0 | 5 | 10337 | 62 |
| (all) | 1 | done | 8 | 5 | 6 | 1 | 5 | 5 | 5 | 5/5 | 0 | 21 | 44754 | 256 |
| (all) | 2 | done | 8 | 5 | 5 | 0 | 5 | 5 | 5 | 5/5 | 0 | 27 | 59459 | 372 |
| (all) | 3 | done | 8 | 7 | 8 | 1 | 7 | 7 | 7 | 7/7 | 0 | 29 | 57476 | 368 |

## Unmatched confirmed findings (manual review)

None: every confirmed finding matched a seeded bug.

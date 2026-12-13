# EVAL Report

Report date 2026-12-13: data as of 2026-12-13T18:34:28.648073+00:00, 266 history rows.

## Overall

| Metric | Value | Pending |
|--------|-------|---------|
| Total PRs | 69 | — |
| First-attempt success | 90% (n=71 implement runs) | pending: 1 |
| Avg cost/run | $1.05 (n=72 implement runs) | included |
| Avg review cost/run | $0.28 (n=72 implement runs) | included |
| Human edit rate | 10% (n=68 merged PRs; edited by a human PR within 7 days) | pending: 1 |

## Charts

```mermaid
xychart-beta horizontal
    title "Weekly First-Attempt Success Rate (2026)"
    x-axis ["12/13 (n=72)"]
    y-axis "Success %" 0 --> 100
    bar [90]
```

```mermaid
xychart-beta horizontal
    title "Weekly Avg Cost/PR (2026)"
    x-axis ["12/13 (n=72)"]
    y-axis "Cost ($)" 0 --> 2
    bar [1.05]
```

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'pie1': '#4CAF50', 'pie2': '#2196F3', 'pie3': '#FF9800', 'pie4': '#E91E63', 'pie5': '#9C27B0', 'pie6': '#00BCD4', 'pieTitleTextColor': '#aaa', 'pieLegendTextColor': '#aaa', 'pieSectionTextColor': '#fff'}}}%%
pie title Attempt Distribution by Module
    "01-inference-serving/ (96%, 28 impl)" : 28
    "deploy/ (90%, 21 impl)" : 21
    "lib/ (95%, 19 impl)" : 19
    "other (100%, 1 impl)" : 1
```

## Auto-Merge Gate (repo-level)

| Metric | Value | Threshold |
|--------|-------|-----------|
| Success rate | 90% | >90% |
| Edit rate | 10% | <5% |
| Clean merges | 61 | ≥10 |
| **Ready?** | **No** | |

## Per-Module Breakdown

| Module | Success | Avg Cost | Impl | Auto-merge ready? |
|--------|---------|----------|------|--------------------|
| 01-inference-serving/ | 96% (n=27 runs) | $1.27 (n=28 runs) | 28 | Yes |
| deploy/ | 90% (n=21 runs) | $1.25 (n=21 runs) | 21 | No |
| lib/ | insufficient data (n=19 runs) | insufficient data (n=19 runs) | 19 | No |
| other | insufficient data (n=1 runs) | insufficient data (n=1 runs) | 1 | No |

## Trend

| Date (UTC) | New PRs | First-attempt | Avg Cost | Human Edits |
|------|---------|---------------|----------|-------------|
| 2026-12-07 | 28 | 80% | $0.66 | 22% |
| 2026-12-08 | 0 | — | — | — |
| 2026-12-09 | 12 | 100% | $0.70 | 0% |
| 2026-12-13 | 29 | 96% | $1.61 | 4% |

## Definitions

| Metric | Numerator | Denominator | Counts | Window |
|--------|-----------|-------------|--------|--------|
| First-attempt success | implement runs that succeeded with attempts == 1 | implement runs with an outcome (pending runs excluded) | `run_history` rows with type "implement" and a non-zero issue (triage, review and issue-0 rows are excluded) | Overall: lifetime. Trend: change since the previous snapshot (snapshots without outcome counts use the attempt distribution) |
| Human edit rate | merged PRs with a non-autoloop PR merged within the fixup window that touches the same files (bookkeeping files, release and eval-report PRs are ignored) | merged PRs (open PRs are pending; closed unmerged PRs excluded) | PRs from `autoloop/` branches, up to the 500 most recent | Overall: lifetime. Trend: new edits / new merges since the previous snapshot; invalid when edits exceed merges (older PRs flagged late) |
| Avg cost/run | sum of implementation cost over implement runs: `impl_cost_usd` when logged, else `cost_usd` (rows before #451 never included review cost) | implement runs, pending included (cost is known when a run ends) | `run_history` rows with type "implement" and a non-zero issue (triage, review and issue-0 rows are excluded) | Overall: lifetime. Trend: change in total cost / change in implement runs |
| Avg review cost/run | sum of `review_cost_usd` over implement runs that logged it | implement runs with `review_cost_usd` (none is imputed for older rows) | `run_history` rows with type "implement" and a non-zero issue (triage, review and issue-0 rows are excluded); logged from #451 onward only | Overall: lifetime, shown only when n > 0 |

Pending: a successful implement run whose PR is still open, or an open PR. Pending items are left out of outcome-dependent denominators and shown as a separate pending count. Any rate whose numerator exceeds its denominator renders as invalid.

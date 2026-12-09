# EVAL Report

Report date 2026-12-09: data as of 2026-12-09T05:39:55.414690+00:00, 172 history rows.

## Overall

| Metric | Value | Pending |
|--------|-------|---------|
| Total PRs | 40 | — |
| First-attempt success | 86% (n=43 implement runs) | pending: 0 |
| Avg cost/run | $0.67 (n=43 implement runs) | included |
| Avg review cost/run | $0.22 (n=43 implement runs) | included |
| Human edit rate | 15% (n=40 merged PRs; edited by a human PR within 7 days) | pending: 0 |

## Charts

```mermaid
xychart-beta horizontal
    title "Weekly First-Attempt Success Rate (2026)"
    x-axis ["12/9 (n=43)"]
    y-axis "Success %" 0 --> 100
    bar [86]
```

```mermaid
xychart-beta horizontal
    title "Weekly Avg Cost/PR (2026)"
    x-axis ["12/9 (n=43)"]
    y-axis "Cost ($)" 0 --> 1
    bar [0.67]
```

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'pie1': '#4CAF50', 'pie2': '#2196F3', 'pie3': '#FF9800', 'pie4': '#E91E63', 'pie5': '#9C27B0', 'pie6': '#00BCD4', 'pieTitleTextColor': '#aaa', 'pieLegendTextColor': '#aaa', 'pieSectionTextColor': '#fff'}}}%%
pie title Attempt Distribution by Module
    "01-inference-serving/ (100%, 9 impl)" : 9
    "deploy/ (82%, 11 impl)" : 11
    "lib/ (95%, 20 impl)" : 20
```

## Auto-Merge Gate (repo-level)

| Metric | Value | Threshold |
|--------|-------|-----------|
| Success rate | 86% | >90% |
| Edit rate | 15% | <5% |
| Clean merges | 34 | ≥10 |
| **Ready?** | **No** | |

## Per-Module Breakdown

| Module | Success | Avg Cost | Impl | Auto-merge ready? |
|--------|---------|----------|------|--------------------|
| 01-inference-serving/ | insufficient data (n=9 runs) | insufficient data (n=9 runs) | 9 | No |
| deploy/ | insufficient data (n=11 runs) | insufficient data (n=11 runs) | 11 | No |
| lib/ | 95% (n=20 runs) | $0.48 (n=20 runs) | 20 | No |

## Trend

| Date (UTC) | New PRs | First-attempt | Avg Cost | Human Edits |
|------|---------|---------------|----------|-------------|
| 2026-12-07 | 28 | 80% | $0.66 | 22% |
| 2026-12-08 | 0 | — | — | — |
| 2026-12-09 | 12 | 100% | $0.70 | 0% |

## Definitions

| Metric | Numerator | Denominator | Counts | Window |
|--------|-----------|-------------|--------|--------|
| First-attempt success | implement runs that succeeded with attempts == 1 | implement runs with an outcome (pending runs excluded) | `run_history` rows with type "implement" and a non-zero issue (triage, review and issue-0 rows are excluded) | Overall: lifetime. Trend: change since the previous snapshot (snapshots without outcome counts use the attempt distribution) |
| Human edit rate | merged PRs with a non-autoloop PR merged within the fixup window that touches the same files (bookkeeping files, release and eval-report PRs are ignored) | merged PRs (open PRs are pending; closed unmerged PRs excluded) | PRs from `autoloop/` branches, up to the 500 most recent | Overall: lifetime. Trend: new edits / new merges since the previous snapshot; invalid when edits exceed merges (older PRs flagged late) |
| Avg cost/run | sum of implementation cost over implement runs: `impl_cost_usd` when logged, else `cost_usd` (rows before #451 never included review cost) | implement runs, pending included (cost is known when a run ends) | `run_history` rows with type "implement" and a non-zero issue (triage, review and issue-0 rows are excluded) | Overall: lifetime. Trend: change in total cost / change in implement runs |
| Avg review cost/run | sum of `review_cost_usd` over implement runs that logged it | implement runs with `review_cost_usd` (none is imputed for older rows) | `run_history` rows with type "implement" and a non-zero issue (triage, review and issue-0 rows are excluded); logged from #451 onward only | Overall: lifetime, shown only when n > 0 |

Pending: a successful implement run whose PR is still open, or an open PR. Pending items are left out of outcome-dependent denominators and shown as a separate pending count. Any rate whose numerator exceeds its denominator renders as invalid.

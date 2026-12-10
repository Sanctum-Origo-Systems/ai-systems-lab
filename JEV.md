# JEV Report

**Verdict:** too few decisions to judge (n=19 live)

**Band:** 0.15–0.85 (from config); triage.needs_decomposition: 0.35–0.85

## Charts

```mermaid
xychart-beta
    title "Triage: Jev vs Incumbent (n=19 live)"
    x-axis ["Agreed", "Disagreed", "Uncertain (fell back)"]
    y-axis "Decisions" 0 --> 18
    bar [2, 0, 17]
```

```mermaid
xychart-beta
    title "Auto-Merge Confidence by Action Zone (n=13 live)"
    x-axis ["Act: reject (below 0.15)", "Pipeline (0.15-0.85)", "Act: merge (0.85+)"]
    y-axis "Count" 0 --> 14
    bar [0, 13, 0]
```

```mermaid
xychart-beta
    title "Weekly Triage Agreement When Confident"
    x-axis ["12/7 (n=2 live)"]
    y-axis "% agreed" 0 --> 100
    bar [100]
```

## Counts

- **Total entries:** 53
- **Live entries:** 53
- **Backfilled entries:** 0
- **Date range:** 2026-12-08 to 2026-12-09

## Triage Agreement

- **Agreed:** 2 of 19
- **Disagreed:** 0 of 19
- **Uncertain (fell back):** 17 of 19
- **When confident, agreed:** 2 of 2 (too few to judge, n=19 live)

### Weekly Trends

| Week | Agreed | Disagreed | Uncertain | n |
|------|--------|-----------|-----------|---|
| 12/7 | 2 | 0 | 17 | 19 |

## Auto-Merge Agreement

- **Mean confidence:** 0.630 (n=13 live)
- **Median confidence:** 0.640 (n=13 live)
- **Agreement with incumbent decision:** not enough live data yet; n=13 live (13/13 agreed, need 20 to judge)

### Per-Zone Agreement

| Zone | Agreed | Total | Agreement |
|------|--------|-------|-----------|
| Act: reject (below 0.15) | — | 0 | no outcomes yet |
| Pipeline (0.15-0.85) | 13 | 13 | too few to judge |
| Act: merge (0.85+) | — | 0 | no outcomes yet |

## Calibration

Live rows only; shadow and backfilled rows are excluded. A suggested band edge needs Jev to match the incumbent on at least 95% of the calls beyond it, with at least n=30 calls.

### triage.well_formed

| Bin | n | % not rejected |
|-----|---|---|
| 0–0.15 | n=0 | — |
| 0.15–0.35 | n=0 | — |
| 0.35–0.5 | n=0 | — |
| 0.5–0.65 | n=0 | — |
| 0.65–0.85 | n=0 | — |
| 0.85–1 | n=19 | 84% |

- **Band:** 0.15–0.85 (from config)
- **Suggested band edges:** not enough data (n=19)
- **Baseline:** always accept: 84%, n=19 vs Jev: 84%, n=19

### triage.needs_decomposition

| Bin | n | % needs-decomposition |
|-----|---|---|
| 0–0.15 | n=1 | 0% |
| 0.15–0.35 | n=1 | 0% |
| 0.35–0.5 | n=5 | 0% |
| 0.5–0.65 | n=6 | 0% |
| 0.65–0.85 | n=6 | 33% |
| 0.85–1 | n=0 | — |

- **Band:** 0.35–0.85 (from config)
- **Suggested band edges:** not enough data (n=19)
- **Baseline:** never decompose: 89%, n=19 vs Jev: 47%, n=19

### auto-merge.meets_acceptance_criteria

| Bin | n | % approved (incumbent verdict) |
|-----|---|---|
| 0–0.15 | n=0 | — |
| 0.15–0.35 | n=0 | — |
| 0.35–0.5 | n=0 | — |
| 0.5–0.65 | n=8 | 100% |
| 0.65–0.85 | n=5 | 100% |
| 0.85–1 | n=0 | — |

- **Yardsticks:** **incumbent verdict** (approved), **final outcome** (merged), **7-day human edit** (no human edit). The incumbent's verdict is not ground truth.
- **Band:** 0.15–0.85 (from config)
- **Suggested band edges:** not enough data (n=13)
- **Baseline:** always approve: 100%, n=13 vs Jev: 100%, n=13
- **Baseline (final outcome):** no data (no live rows with a merged or closed-unmerged final_outcome)
- **Baseline (7-day human edit):** no data (run history has no 7-day human-edit signal)

## Legend

- **Incumbent decision:** the human/pipeline decision that was actually used
- **Fell back:** Jev returned an uncertain result and deferred to the incumbent
- **Pipeline:** confidence too close to call; Jev defers to the incumbent
  - triage.well_formed: 0.15–0.85
  - triage.needs_decomposition: 0.35–0.85
  - auto-merge.meets_acceptance_criteria: 0.15–0.85
- **Backfilled:** a decision reconstructed from historical data, not made live
- **n=… live / n=… backfill:** the sample behind a number; live and backfilled decisions are never pooled

---

*Generated at 2026-12-09 17:33 UTC*
# JEV Report

**Verdict:** Jev agreed on 100% (n=4 live) of confident calls

**Band:** 0.15–0.85 (from config); triage.needs_decomposition: 0.35–0.85

## Charts

```mermaid
xychart-beta
    title "Triage: Jev vs Incumbent (n=48 live)"
    x-axis ["Agreed", "Disagreed", "Uncertain (fell back)"]
    y-axis "Decisions" 0 --> 45
    bar [4, 0, 44]
```

```mermaid
xychart-beta
    title "Auto-Merge Confidence by Action Zone (n=57 live)"
    x-axis ["Act: reject (below 0.15)", "Pipeline (0.15-0.85)", "Act: merge (0.85+)"]
    y-axis "Count" 0 --> 58
    bar [0, 57, 0]
```

```mermaid
xychart-beta
    title "Weekly Triage Agreement When Confident"
    x-axis ["12/7 (n=4 live)"]
    y-axis "% agreed" 0 --> 100
    bar [100]
```

## Counts

- **Total entries:** 181
- **Live entries:** 181
- **Backfilled entries:** 0
- **Date range:** 2026-12-08 to 2026-12-14

## Triage Agreement

- **Agreed:** 4 of 48
- **Disagreed:** 0 of 48
- **Uncertain (fell back):** 44 of 48
- **When confident, agreed:** 4 of 4 — 100% (n=4 live)

### Weekly Trends

| Week | Agreed | Disagreed | Uncertain | n |
|------|--------|-----------|-----------|---|
| 12/7 | 4 | 0 | 44 | 48 |

## Auto-Merge Agreement

- **Mean confidence:** 0.592 (n=57 live)
- **Median confidence:** 0.610 (n=57 live)
- **Agreement with incumbent decision:** 51/57 — 89% (n=57 live)

### Per-Zone Agreement

| Zone | Agreed | Total | Agreement |
|------|--------|-------|-----------|
| Act: reject (below 0.15) | — | 0 | no outcomes yet |
| Pipeline (0.15-0.85) | 51 | 57 | 89% (n=57 live) |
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
| 0.85–1 | n=48 | 92% |

- **Band:** 0.15–0.85 (from config)
- **Suggested band edges:** no edge reaches 95% (n=48)
- **Baseline:** always accept: 92%, n=48 vs Jev: 92%, n=48

### triage.needs_decomposition

| Bin | n | % needs-decomposition |
|-----|---|---|
| 0–0.15 | n=2 | 0% |
| 0.15–0.35 | n=2 | 0% |
| 0.35–0.5 | n=8 | 0% |
| 0.5–0.65 | n=13 | 0% |
| 0.65–0.85 | n=23 | 57% |
| 0.85–1 | n=0 | — |

- **Band:** 0.35–0.85 (from config)
- **Suggested band edges:** no edge reaches 95% (n=48)
- **Baseline:** never decompose: 73%, n=48 vs Jev: 52%, n=48

### auto-merge.meets_acceptance_criteria

| Bin | n | % approved (incumbent verdict) |
|-----|---|---|
| 0–0.15 | n=0 | — |
| 0.15–0.35 | n=1 | 100% |
| 0.35–0.5 | n=5 | 100% |
| 0.5–0.65 | n=37 | 100% |
| 0.65–0.85 | n=14 | 100% |
| 0.85–1 | n=0 | — |

- **Yardsticks:** **incumbent verdict** (approved), **final outcome** (merged), **7-day human edit** (no human edit). The incumbent's verdict is not ground truth.
- **Band:** 0.15–0.85 (from config)
- **Suggested band edges:** low: not enough data; high 0.5 (100%, n=51)
- **Baseline:** always approve: 100%, n=57 vs Jev: 89%, n=57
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

*Generated at 2026-12-13 20:08 UTC*
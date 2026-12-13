# JEV Report

**Verdict:** Jev agreed on 100% (n=4 live) of confident calls

**Band:** 0.15–0.85 (from config); triage.needs_decomposition: 0.35–0.85

## Charts

```mermaid
xychart-beta
    title "Triage: Jev vs Incumbent (n=46 live)"
    x-axis ["Agreed", "Disagreed", "Uncertain (fell back)"]
    y-axis "Decisions" 0 --> 43
    bar [4, 0, 42]
```

```mermaid
xychart-beta
    title "Auto-Merge Confidence by Action Zone (n=42 live)"
    x-axis ["Act: reject (below 0.15)", "Pipeline (0.15-0.85)", "Act: merge (0.85+)"]
    y-axis "Count" 0 --> 43
    bar [0, 42, 0]
```

```mermaid
xychart-beta
    title "Weekly Triage Agreement When Confident"
    x-axis ["12/7 (n=4 live)"]
    y-axis "% agreed" 0 --> 100
    bar [100]
```

## Counts

- **Total entries:** 148
- **Live entries:** 148
- **Backfilled entries:** 0
- **Date range:** 2026-12-08 to 2026-12-13

## Triage Agreement

- **Agreed:** 4 of 46
- **Disagreed:** 0 of 46
- **Uncertain (fell back):** 42 of 46
- **When confident, agreed:** 4 of 4 — 100% (n=4 live)

### Weekly Trends

| Week | Agreed | Disagreed | Uncertain | n |
|------|--------|-----------|-----------|---|
| 12/7 | 4 | 0 | 42 | 46 |

## Auto-Merge Agreement

- **Mean confidence:** 0.603 (n=42 live)
- **Median confidence:** 0.615 (n=42 live)
- **Agreement with incumbent decision:** 40/42 — 95% (n=42 live)

### Per-Zone Agreement

| Zone | Agreed | Total | Agreement |
|------|--------|-------|-----------|
| Act: reject (below 0.15) | — | 0 | no outcomes yet |
| Pipeline (0.15-0.85) | 40 | 42 | 95% (n=42 live) |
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
| 0.85–1 | n=46 | 91% |

- **Band:** 0.15–0.85 (from config)
- **Suggested band edges:** no edge reaches 95% (n=46)
- **Baseline:** always accept: 91%, n=46 vs Jev: 91%, n=46

### triage.needs_decomposition

| Bin | n | % needs-decomposition |
|-----|---|---|
| 0–0.15 | n=2 | 0% |
| 0.15–0.35 | n=2 | 0% |
| 0.35–0.5 | n=8 | 0% |
| 0.5–0.65 | n=13 | 0% |
| 0.65–0.85 | n=21 | 52% |
| 0.85–1 | n=0 | — |

- **Band:** 0.35–0.85 (from config)
- **Suggested band edges:** no edge reaches 95% (n=46)
- **Baseline:** never decompose: 76%, n=46 vs Jev: 50%, n=46

### auto-merge.meets_acceptance_criteria

| Bin | n | % approved (incumbent verdict) |
|-----|---|---|
| 0–0.15 | n=0 | — |
| 0.15–0.35 | n=1 | 100% |
| 0.35–0.5 | n=1 | 100% |
| 0.5–0.65 | n=29 | 100% |
| 0.65–0.85 | n=11 | 100% |
| 0.85–1 | n=0 | — |

- **Yardsticks:** **incumbent verdict** (approved), **final outcome** (merged), **7-day human edit** (no human edit). The incumbent's verdict is not ground truth.
- **Band:** 0.15–0.85 (from config)
- **Suggested band edges:** low: not enough data; high 0.5 (100%, n=40)
- **Baseline:** always approve: 100%, n=42 vs Jev: 95%, n=42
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

*Generated at 2026-12-13 12:35 UTC*
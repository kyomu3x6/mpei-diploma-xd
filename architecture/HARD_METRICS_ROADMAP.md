# Hard Metrics Roadmap

This document captures implementation scope for advanced metrics that require
non-trivial architecture/data-model changes.

## Scope

### 1) Viral Chain Attribution (`who_invited_whom`)

#### Why hard
- Current event model stores individual events but does not keep a durable
  attribution edge between "saw value" and "invited bot to another chat".
- Existing `repeated_inviters_pct` is a useful proxy, but not a causal chain.

#### Required changes
- Add attribution events into `product_events`:
  - `value_exposure`
  - `invite_intent`
  - `bot_added_to_group` (already present; must be linked with attribution id)
- Introduce deterministic attribution rule (first-touch vs last-touch).
- Build materialized view for parent->child invite edges.

#### Estimation
- Engineering: medium/high
- Data quality hardening: high
- Rollout risk: medium

### 2) Aha-Moment Discovery

#### Why hard
- Requires cohort-level, user-journey-level analysis with stable event schema.
- Current data supports partial heuristics; not enough for robust inference.

#### Required changes
- Define cohort table (first seen date + acquisition channel).
- Build periodic job computing candidate thresholds (e.g. N tasks closed on time).
- Add retention deltas per threshold and confidence checks.

#### Estimation
- Engineering: medium
- Analytics design: medium/high
- Rollout risk: low/medium

### 3) Automatic Chat Clustering

#### Why hard
- Needs feature extraction pipeline and feature history storage.
- Requires offline clustering jobs and model/version governance.

#### Required changes
- Feature table for chat windows (2/4/8 weeks):
  - task frequency
  - initiator-vs-collab ratio
  - deadline usage
  - closure latency
- Batch job for clustering and cluster assignment snapshots.
- Cluster dimension in dashboards and downstream metrics.

#### Estimation
- Engineering: high
- Infrastructure: medium/high
- Rollout risk: medium/high

## Migration Dependencies

Before these metrics:
- complete dual-write to `product_events`;
- validate event contract coverage for onboarding/tasks/funnel;
- ensure `product_events` backfill strategy for critical historical windows.

## Delivery Order

1. Viral chain attribution baseline
2. Aha-moment cohort computations
3. Chat clustering


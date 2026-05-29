# ADR-001: Unified Product Events via Dual-Write

## Status
Accepted

## Context

Product metrics are currently split across:
- `task_metric_events`
- `funnel_events`
- denormalized snapshots in `product_metrics_daily`

This is enough for fast metrics, but slows down implementation of advanced
cross-domain analytics (viral chain, aha-moment, clustering) and increases
naming/semantics drift risk.

## Decision

Introduce a unified table `product_events` and migrate incrementally using
dual-write:

1. Keep existing writes to legacy tables untouched.
2. Add best-effort writes to `product_events` in:
   - task metrics hooks (`record_task_event`)
   - onboarding/helper/start hooks (`bot.services.analytics.hooks`)
3. Build new complex metrics on `product_events`.
4. Decommission legacy reads only after parity validation.

## Consequences

### Positive
- Single schema for cross-domain analytics.
- Faster rollout of advanced metrics.
- Easier cohort and attribution analysis.

### Negative
- Extra write load during dual-write phase.
- Need parity checks and migration observability.

### Risks and Mitigation
- **Risk:** partial write failures.
  - **Mitigation:** best-effort logging + no impact on main bot flow.
- **Risk:** semantic mismatch between legacy and unified events.
  - **Mitigation:** strict event contract in `bot/services/analytics/contracts.py`.

## Implementation Notes

- DB schema added in:
  - `database/models.py` (`ProductEvent`)
  - `database/engine.py` (safe create/index migration block)
- Initial dual-write points:
  - `bot/services/analytics/metrics.py`
  - `bot/services/analytics/hooks.py`

## Rollout Plan

1. Enable dual-write.
2. Monitor write success and volume parity.
3. Add parity dashboards (`legacy vs product_events` counts by event_type/day).
4. Migrate advanced metrics reads.
5. Decide legacy read deprecation.


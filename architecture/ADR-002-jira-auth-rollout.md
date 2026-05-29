# ADR-002: Jira Auth Rollout Strategy

## Status
Accepted

## Context

Jira synchronization currently relies on a single MCP integration endpoint and
needs an explicit auth strategy for multi-tenant rollout:

- **Option A:** per-customer/per-workspace credentials.
- **Option B:** shared integration/service account invited into customer Jira
  projects.

Both are valid, but they optimize for different priorities:

- Option B is faster to onboard and easier to operate for initial rollout.
- Option A provides stronger tenant-level isolation and is required by
  security-sensitive customers.

## Decision

Adopt a staged rollout:

1. Start with **Option B (shared service account)** as the default production
   path.
2. Keep code and data model compatible with future **Option A** introduction.
3. Implement Option A only after inbound/outbound sync paths and operator
   tooling are stabilized.

## Consequences

### Positive
- Fast initial rollout with lower onboarding friction.
- Simpler support model during early feedback cycles.
- No immediate per-tenant credential issuance flow in bot backend.

### Negative
- Centralized credential risk (larger blast radius if compromised).
- Stronger permission governance and monitoring is mandatory.

### Risks and Mitigation
- **Risk:** over-privileged shared account.
  - **Mitigation:** least-privilege project access, periodic permission audit.
- **Risk:** customer security requirements exceed shared-account model.
  - **Mitigation:** schedule Option A as next architecture increment.

## Implementation Notes

- Current integration remains aligned with shared account flow.
- Jira group binding and validation commands are used as operational guardrails.
- Outbox/conflict observability is required before adding auth-mode branching.

## Follow-up

1. Draft technical design for Option A (per-tenant credential storage and
   rotation).
2. Add auth mode discriminator to configuration/runtime after Option A scope is
   approved.
3. Roll out Option A first to enterprise tenants with explicit migration playbook.

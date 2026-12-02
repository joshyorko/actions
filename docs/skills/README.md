# Canonical Agent Guides

Repository-local operational knowledge lives here. Read root `AGENTS.md` first, then the guide matching the affected subsystem.

| Guide | Use for |
|---|---|
| [Repository operations](repository-operations.md) | Package boundaries, environments, testing, commits, releases, and evidence rules |
| [Upstream defect reporting](upstream-reporting.md) | Evidence-first ownership checks, issue deduplication, authorized reports, follow-up, and disposition receipts |
| [Work Items](work-items.md) | `actions-work-items`, adapters, queues, attachments, Action Server integration, and backend support |
| [Provenance and observability](provenance-observability.md) | Runtime evidence, audit records, OpenTelemetry, receipts, privacy, and support exports |
| [Action Server builds](action-server-builds.md) | Owned PyInstaller, Go wrapper, RCC/MCP bundles, optional signing, and build-related legacy references |

Update an existing guide before creating another. Add every new canonical guide to this index in the same commit.

For changes to Run/claim fencing, launch journals or cancellation confirmation,
use the bounded [Run lifecycle verification skill](../../.agents/skills/verify-run-lifecycle/SKILL.md).

Guidance must be supported by code, tests, command output, an observed failure, or an immutable upstream source. Remove stale or contradictory claims when evidence changes. Do not store per-run diaries here.

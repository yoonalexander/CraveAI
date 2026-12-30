# Code navigation

Agents and subagents should prefer local Graphify before broad searches for architecture, symbols, dependencies and impact. Skip it for localized tasks. Use targeted search if cheaper or if the graph is unavailable, stale, incomplete or wrong. Verify relationships in source and read code before editing.

From this worktree's root, run `python tools/graphify_status.py` before querying, including after branch switches and relevant edits. Reuse a current graph. If missing or stale, run `graphify update .` once and recheck. Refresh after indexed changes. Never copy graphs between worktrees. In PowerShell replace `graphify` with `& "$HOME\.local\bin\graphify.exe"` if off PATH.

Start with `graphify query "symbol" --depth 1 --budget 400` or `graphify path A B`. Retrieve only needed context. Avoid whole graph.json/report reads, semantic extraction, full rebuilds and extra agents for exploration.

# Recommendation engine

See the [CraveAI 2.0 roadmap](docs/craveai-2-recommendation-engine.md#roadmap) for current scope and verification results. Phases 1–3 (P1-01 through P3-01) and the P4-01 offline release audit are complete locally (435 passing Python tests, 0 expected failures). Preserve same-dish checks, explicit menu evidence for hard ingredient exclusions, session-scoped budget/distance constraints (`SESSION_CONSTRAINTS_ENABLED`, no permanent preference writes), approved catalog evidence with 90-day TTL and withdrawal tombstones (`CATALOG_VERIFIED_FACTS_ENABLED`, additive migration `0008`), and dialect-aware catalog FTS with graceful baseline fallback (`CATALOG_FTS_ENABLED`, additive migration `0009`). Hosted rollout (`0008`/`0009` migrations + optional shadow window) awaits owner execution.

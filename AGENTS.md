# Code navigation

Agents and subagents should prefer local Graphify before broad searches for architecture, symbols, dependencies and impact. Skip it for localized tasks. Use targeted search if cheaper or if the graph is unavailable, stale, incomplete or wrong. Verify relationships in source and read code before editing.

From this worktree's root, run `python tools/graphify_status.py` before querying, including after branch switches and relevant edits. Reuse a current graph. If missing or stale, run `graphify update .` once and recheck. Refresh after indexed changes. Never copy graphs between worktrees. In PowerShell replace `graphify` with `& "$HOME\.local\bin\graphify.exe"` if off PATH.

Start with `graphify query "symbol" --depth 1 --budget 400` or `graphify path A B`. Retrieve only needed context. Avoid whole graph.json/report reads, semantic extraction, full rebuilds and extra agents for exploration.

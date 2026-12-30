# CraveAI 2.0 — Recommendation engine and RAG evolution

**Phase 4–5 · [Roadmap and current status](#roadmap) · [P5-01 offline shadow & expanded eval](#p5-01-offline-shadow--expanded-eval) · [P4-01 release review](#p4-01-release-review) · [P3-01 conditional FTS integration](#p3-01-conditional-fts-integration) · [P2-01 retrieval comparison](#p2-01-retrieval-comparison) · [P1-04 approved evidence](#p1-04-approved-evidence) · [P1-03 session constraints](#p1-03-session-constraints) · [P1-02 dish verification](#p1-02-dish-verification) · [P1-01 baseline](#p1-01-baseline-results) · Phase 0 reference `875632f`**

## Decision summary

**Keep the merged local and live search. Verify constraints before expanding retrieval.** At the Phase 0 reference revision, CraveAI credited chicken from a separate entrée to a spicy noodle soup. P1-02 now rejects that combination. The request flow, failure cases and benchmarks below describe the reference revision unless a package update says otherwise.

The largest demonstrated **coverage** limit is the amount and detail of reviewed menu data. Only 12 of 10,111 listed branches have reviewed dishes in the repository. Two known misses involve dishes already present but missing ingredient evidence. The frequency of these failures in real traffic remains unknown.

| Priority | Recommendation | What would change the decision |
| --- | --- | --- |
| 1 | Preserve the deterministic ranker and correct the hard checks that run before scoring. | Require a repeatable pass on the counterexamples below, including fallback behavior. |
| 2 | Improve the facts attached to a small set of existing dishes and measure additional verified answers per review hour. | If the relevant facts already exist, trace query interpretation, candidate truncation and ranking before acquiring more data. |
| 3 | Compare structured matching and PostgreSQL full-text search on identical facts. | Test semantic retrieval only if meaningful abstract or multilingual misses persist on answerable queries. |
| 4 | Keep live supplementation and deterministic explanations. | Require paired evidence of savings without lost alternatives before skipping live calls. Require a blinded user benefit and validated claims before adding generated explanations. |

[Request flow](#request-flow) · [Failure cases](#failure-cases) · [Data feasibility](#data-feasibility) · [Benchmarks](#benchmarks) · [Operating limits](#operating-limits) · [Design](#design) · [Evaluation plan](#evaluation-plan) · [Roadmap](#roadmap) · [Risk register](#risk-register) · [Owner decisions](#owner-decisions) · [Original brief](#full-improvement-brief)

The investigation used checked-in sources, offline replays, synthetic probes and isolated tests. Historical hosted observations are labeled separately. No live provider calls, production queries, menu collection, migrations, new services or deployment were part of this investigation. The original proposal is preserved below as the historical brief. This report supersedes its assumptions where they differ.

## Request flow

```text
React chat + selected area + recent messages + eligible map candidates
  → streaming /chat route or JSON fallback
  → identity, consent, rate limit, quota, owned context and optional preferences
  → contextual intent extraction (model or local rules) + latest-turn CAD parser
  ├─ Places Text Search → legacy nearby fallback if empty → merge session pool
  └─ eligible catalog lookup → branch-specific dishes or listing metadata
  → merge branches → sanitize evidence → fetch live menus unless budgeted → sanitize
  → classify links between existing evidence and constraints (model or lexical rules)
  → deterministic gates → rank → select up to three → construct explanation
  → cards with available sources, or empty response → optional thread persistence
```

| Boundary | Verified behavior and source |
| --- | --- |
| Client and API | [App](../frontend/src/App.tsx), [ChatPanel](../frontend/src/components/ChatPanel.tsx) and [chat client](../frontend/src/api/chat.ts) supply the search area, up to 12 recent messages and up to 20 candidate venues. The stream sends progress and the completed response. A missing stream route can fall back to JSON. Cards omit provider-query links from displayed sources. |
| Request and context | [Chat router](../backend/routers/chat.py) checks access, resolves owned threads and reserves usage. [Product data](../backend/services/product_data.py) summarizes older messages into up to 4,000 characters. When personalization is enabled, bounded preferences and saved IDs enter the intent prompt. Context can influence extraction without becoming a durable preference. |
| Intent and providers | [Intent extraction](../backend/services/craving_intent.py) normalizes up to ten constraints, ten candidate dishes and four queries. [LLM adapter](../backend/services/llm.py) selects OpenAI or Gemini. Intent and evidence classification are distinct model tasks. The final explanation is assembled in code. |
| Live retrieval | [Restaurant retrieval](../backend/services/restaurant_retrieval.py) merges query results by identity, applies venue constraints and explicit bounds, and retains up to 12 candidates. A provider hit carries quality 0.55. It establishes search relevance alone. Live menu fetches and provider candidate lists remain request-scoped in this path. |
| Local retrieval | [Pipeline](../backend/services/rag_pipeline.py) checks the request and server flags, both defaulting on. [Catalog search](../backend/services/chat_catalog.py) skips large viewports, radii above 5 km, hard non-venue exclusions and unsupported intents. [Area query](../backend/services/restaurant_catalog.py) orders by distance then branch ID, with dish slot appended. The first 300 dish rows reach Python matching. Cuisine-only searches have a separate listing path. |
| Fusion | Catalog evidence joins one unambiguous match by ID or matching normalized name, compatible address number and proximity within 35 m. Up to four unmatched local venues can join. The local adapter retains up to four dish records per branch. A database error or two-second local timeout can leave only provider results. |
| Verification | [Menu evidence](../backend/services/menu_evidence.py) extracts attributable evidence. [Evidence models](../backend/services/recommendation_models.py) and [ranker](../backend/services/evidence_ranker.py) restrict assessment links to known IDs. Parsed budgets require an eligible official price on the same qualifying dish, including option and channel. |
| Scoring | Required and strong inclusions need evidence quality of at least 0.8 and 0.5 respectively. Both matched weight and multi-constraint joint weight have 70% gates. Food relevance combines coverage, joint coverage and retrieval rank at 60/30/10. The final weights are 82% food, 13% evidence and 5% rating, with up to 0.06 menu breadth bonus. The cutoff is 0.58. High confidence depends on official support and joint evidence. It is not a calibrated probability. |

### Persistence and privacy

Guest requests do not create server conversations. Temporary browser state can include messages and cards in session storage. A signed-in user can save a thread explicitly or enable history. An existing owned conversation continues receiving messages and recommendation IDs. Export, individual deletion and clearing are present in [product data](../backend/services/product_data.py). The blanket statement that chat content is never stored in [security operations](security_operations.md) is outdated.

[Feedback](../backend/routers/feedback.py) stores user-linked reactions and recommendation metadata including rank, score and confidence. The traced ranker does not directly learn from these reactions. Keep feedback analysis separate from opt-in personalization and exclude private chats, precise locations and account data from a shared search index.

The guest age dialog names OpenAI while the general notice lists both providers. Verify the active provider and disclosures together before changing processing. The OpenAI adapter requests `store=False`. That field alone does not establish provider retention. Preserve [security policy](../SECURITY.md), ownership checks, deletion and export when introducing any new state.

## Failure cases

These are controlled reproductions and source findings. They establish possible behavior, without estimating how often users encounter it.

| Probe | Observed result | Required behavior for a future release |
| --- | --- | --- |
| Required soup, spicy, noodles and chicken | One official item supported the first three and a separate grilled chicken supported the fourth. The ranker displayed only “Spicy noodle soup,” marked all four matched and assigned medium confidence. | All required dish facts must refer to the same dish or an explicitly evidenced combination. Venue facts can come from the same branch separately. |
| Required soup with a peanut exclusion | A menu entry named “Soup” with no ingredient information returned high confidence. No explicit peanut-free claim was generated, but the unknown did not block the result. | Distinguish verified absence, known presence and unknown. For safety-sensitive unknowns abstain from a verified match, explain the gap and direct the user to the restaurant. Never infer cross-contact safety. |
| Lexical assessment of a pork exclusion | The fallback treats both “No pork” and “Pork broth” as violations and accepts missing detail. | Cover negation, conflicting evidence and missing facts in both model and fallback paths. |
| “Something within 3 kilometres.” | [Budget parser](../backend/services/dish_budget.py) returns an inclusive CA$3 cap. “Within 3 km” returns no budget. The false cap suppresses menu enrichment. | Separate distance, price, portion and time units. Confirm the location center and enforce the actual radius on every source. |
| “Beef burger under $15” then “Closer to me” | A mocked CA$27 burger failed the first turn but passed the second when extraction omitted the prior cap. The deterministic parser sees only the latest message. | Keep the explicit cap, portion and ordering channel until replaced, cleared or expired. Test changing one without erasing the others. |

To reproduce the first two ranker results, call `rank_evidence_candidates` with one venue, quality-1 `official_menu` items, all strengths `required` and only the positive `supports` links shown. Use `dish_type` for soup/noodles, `taste` for spicy and `ingredient` for chicken/peanut. Set peanut to `exclude`. The non-budget path collects support across items before testing joint coverage. Three of four equally weighted constraints clear 70%. The exclusion gate removes linked violations and leaves unknowns eligible.

Geography has a second issue independent of parsing. A viewport uses its rectangle directly. Without one, local search checks circular distance while provider text search sends a bounding rectangle. The intent schema has no distance dimension. A typed radius therefore needs a defined intersection with the map area and a shared final distance check.

## Data feasibility

Counts come from the [catalog reader](../scripts/import_restaurant_catalog.py) and [reviewed menu reader](../scripts/import_catalog_menus.py). Six retired records remain among 10,117 rows. The city breakdown uses the reconciled base and municipal admissions described in the [catalog roadmap](toronto-mississauga-catalog-roadmap.md) and [data notes](../data/README.md).

| Area | Listed branches | Branches with reviewed dishes | Branch coverage | Dishes |
| --- | ---: | ---: | ---: | ---: |
| Toronto | 8,266 | 6 | 0.073% | 22 |
| Mississauga | 1,845 | 6 | 0.325% | 26 |
| Total | 10,111 | 12 | 0.119% | 48 |

- The snapshot has 6,489 populated addresses, 5,797 cuisine fields, 2,466 websites, four phone fields and five hours fields. A website is only a lead. A listing cannot establish current opening hours. Five normalized name/address collisions warrant branch review before merging.
- The [reviewed seed](../data/gta-menu-reviewed.json) has 64 price options across 48 priced dishes from 15 URLs, all checked on 2026-11-21. There are 38 published-menu and ten dine-in dishes. Coverage of priced items within this selected seed says little about other restaurants.
- [Models](../backend/models.py) and [migration 0007](../backend/migrations/versions/0007_catalog_menu_index.py) store source checks separately from dishes. Branch and slot identify a row, with a unique normalized dish key per branch and ten slots maximum. There are no dedicated ingredient, allergen, dietary, expiry or reuse-permission fields. The chat adapter drops the check date and dish key while assigning quality 1.
- The importer validates the active branch set, serializes PostgreSQL refreshes, rejects older replacements and replaces supplied branches transactionally. Omitting a branch from a later reviewed seed can leave its old dishes intact. Retiring a listing hides it from local search. Source withdrawal needs explicit removal from all derived stores.
- The [source checker](../scripts/check_catalog_menus.py) can resume prior checks. Resumption alone cannot prove a fresh observation. The [historical pilot](menu-index-pilot.md) tested extraction, while the later roadmap records importing selected facts and prices. They represent different stages.

### Source and storage decisions

| Source | Suitable starting use | Evidence still required |
| --- | --- | --- |
| OSM and municipal records | Branch identity, geography and attributable listing data under the documented source terms | Keep source-specific attribution, version and restrictions. The [data notes](../data/README.md) distinguish ODbL, Toronto licensing and Mississauga directory sources. Listing provenance does not establish menu rights. |
| Reviewed official menu facts | Reproduce the existing offline comparison using the checked-in seed | For each new use record the owner, terms or grant, permitted fields, retention, indexing, external processing, embeddings, display, attribution, withdrawal and refresh responsibility. |
| Merchant-provided or licensed menus | Preferred small pilot if coverage, review effort and permission are acceptable | Obtain evidence of branch applicability and terms. Record cost, update frequency and deletion contact. No partnerships are assumed. |
| Places, public web pages and user submissions | Retain current bounded retrieval or treat as leads for review | No blanket permission for permanent storage, redistribution or embedding was established. Exclude unapproved content and unverified submissions from the corpus. |

The historical hosted report measured 81,920 bytes for dishes and indexes and 1,179,648 for source checks at the first import. The later restaurant catalog occupied 2.28 MB. These observations are from different snapshots. At ten dishes per listed branch, the present cap permits 101,110 rows. A hypothetical 768-dimensional float32 vector per row would consume about 296 MiB for values alone, before metadata, indexes, backups or parallel versions. Verify actual database headroom and plan limits before any vector trial.

## Benchmarks

### Quality and coverage

The [chat replay](../scripts/evaluate_chat_catalog.py) runs 28 [historical cases](../evaluation/menu_index_holdout.json) plus six additional cases against in-memory SQLite. Prepared intents, a query-independent provider fixture within geographic bounds, fixture enrichment and lexical classification replace live operations.

| Across 34 requests | Catalog disabled | Current merged path |
| --- | ---: | ---: |
| At least one recommendation | 6 | 16 |
| Matching dish plus official menu evidence | 6 | 15 |
| Empty responses | 28 | 18 |
| Mock provider invocations | 34 | 34 |

Nine gains (`t06`, `t12`, `t14`, `m01`, `m07`, `m08`, `m09`, `p01`, `p03`) cover eight distinct dishes. Two cases ask about the same pizza. The extra result in `b02` comes from cuisine metadata. No baseline venue name meeting the evidence check disappeared. This comparison cannot detect a wrong branch, a changed dish at the same venue or an alternative missing from both arms. The proxy even counts the broad cuisine query `b01`. Do not interpret 15/34 as precision or recall.

**The best first experiment is already in the fixtures.** Compare the [earlier menu detail](../evaluation/menu_index_pilot.json) with the reviewed seed.

| Case | Evidence and outcome | Why it matters |
| --- | --- | --- |
| `m02` mozzarella salad under CA$12 | Regular Caprese costs CA$11.99. The local name and option omit mozzarella. Both arms return nothing. | A synonym cannot verify an ingredient. |
| `m05` pork dumplings under CA$10 | The CA$8 three-piece fried gyoza has a dumpling alias, but its price option does not establish pork. Both arms return nothing. | Improve the approved factual record before changing similarity search. |
| `m06` grilled six-piece gyoza and `p02` 16-inch pizza under CA$15 | The requested variants cost CA$15.50 and CA$18.50. Both correctly abstain. | Keep these negative controls when increasing recall. |

The [ranking evaluator](../scripts/evaluate_recommendations.py) uses 20 [synthetic cases](../evaluation/craving_cases.json). The legacy arm scored 0.4333 Precision@3, 0.6500 Recall@3 and 0.4307 NDCG@3. Evidence ranking returned 40/40 relevant items with 0.6667 Precision@3 and 1.0 Recall@3 and NDCG@3. Each case provides exactly two relevant answers, so two hits divided by three is the ceiling. **The proposed 85% target cannot be evaluated on this fixture.** Constraint satisfaction, strong-item rate and the unsupported-claim proxy share the same relevance labels. A zero proxy error does not verify individual claims.

### Latency

Local wall-clock observations, in milliseconds. Percentiles use sorted sample number `ceil(n × percentile)`. The p99 of a small sample often equals its maximum.

| Measurement | Samples | p50 | p95 | p99 |
| --- | ---: | ---: | ---: | ---: |
| Catalog lookup in SQLite replay | 170 | 2.93 | 6.75 | 8.59 |
| In-process JSON chat including synthetic 50 ms pipeline | 40 | 78.08 | 180.28 | 201.52 |
| Same JSON harness excluding first request per process | 35 | 77.93 | 79.87 | 91.06 |

For local lookup, time the awaited `rag_pipeline.find_chat_catalog_candidates` with `perf_counter` across five sequential `evaluate_chat_catalog.evaluate()` runs, retaining all 34 merged calls per run. Each produced the same totals. For JSON, collect `run_benchmark(8)` in five fresh processes. The median first request was 180.28 ms. A single 45-request run hit HTTP 429. The [benchmark script](../scripts/benchmark_latency.py) uses temporary SQLite and substitutes the entire recommendation pipeline. Its built-in p95 for fewer than 20 samples is the maximum.

Neither timing measures hosted PostgreSQL, Render startup, Google, menu downloads, models, streaming or browser rendering. Do not add these measurements together or claim either latency target passed. The [PRD](PRD.md) specifies under two seconds and the brief proposes local-first p95 under three seconds. Agree on the user-visible endpoint and traffic cohort before using either as a release gate.

### Reproduction

Use the repository Python environment and an isolated test configuration from the root. The six focused suites passed **120 tests in 18.61 seconds**. The probes above are additional observations outside that suite.

```powershell
python -m scripts.evaluate_recommendations
python -m scripts.evaluate_chat_catalog
python -m scripts.benchmark_latency -n 8
python -m pytest -q -p no:cacheprovider tests/test_chat_catalog.py tests/test_catalog_menu_import.py tests/test_menu_index.py tests/test_recommendation_evaluation.py tests/test_recommendation_quality.py tests/test_chat_pipeline.py
```

```python
from scripts.evaluate_chat_catalog import SNAPSHOT, REVIEWED, read_catalog_rows, read_reviewed
from backend.services.dish_budget import parse_dish_budget

active = {row["id"]: row for row in read_catalog_rows(SNAPSHOT) if row["listed"]}
menus = read_reviewed(REVIEWED, active)
items = [dish for dishes in menus.values() for dish in dishes]
print(len(active), len(menus), len(items), sum(len(d["prices"]) for d in items))
print({k: sum(bool(r[k]) for r in active.values()) for k in ("address", "website", "cuisine", "hours", "phone")})
for phrase in ("Something within 3 kilometres.", "Something within 3 km."):
    print(phrase, parse_dish_budget(phrase))
```

The city totals reconcile 6,468 and 1,388 November 21 listings plus 1,798 and 457 [municipal additions](../data/gta-municipal-admissions.json), respectively. A separate polygon check using the matching local November 14 OSM extract reproduced the split.

## Operating limits

[Configuration defaults](../backend/config.py) describe code behavior. Active environment overrides, hosting tier, invoices, quota utilization and remaining storage were unavailable in this offline review.

| Resource | Observed control | Operational consequence |
| --- | --- | --- |
| Chat | [Route](../backend/routers/chat.py) admits 10 guest or 20 signed-in requests per minute per burst key. Defaults are 9/25 chats per day and 100,000 global. [Usage accounting](../backend/services/usage_limits.py) reserves one unit per admitted message across bound identities. | A chat unit does not measure tokens. [Entitlements](../backend/services/entitlements.py) permit an actor exemption while global limits remain. |
| Places | [Places endpoints](../backend/routers/places.py) use separate reservations with defaults of 60/100 daily and 1,000 global. Chat counts outbound attempts via HTTP hooks. The traced chat retrieval path does not reserve a Places unit for each call. | Up to four Text Search requests with ten results each, then up to three legacy lookups if empty. A chat can therefore represent up to seven attempts on these paths. Verify provider-side limits and reconcile accounting before expanding traffic. |
| Models | Intent and assessment each make one structured request when configured and reached, with output caps of 900 and 2,400. Default client retries are zero. | The combined 3,300 output cap is neither actual consumption nor an input limit. Model fallback can alter behavior. Additional generation would introduce another latency and billing stage. |
| Menus | Up to ten websites, five concurrent tasks, a homepage plus two menu links per site, up to three redirects per fetch, 1.5 MB HTML limit and five-second HTTP timeout. | Potentially 30 logical page fetches before redirects. Strict budget searches skip this stage. Measure document count, bytes, parsing time, failures and useful evidence yield separately. |
| Deadlines | Intent up to 8 s, Text Search 8 s, legacy HTTP 10 s, assessment up to 10.5 s, and overlapping pipeline and route deadlines of 20 s by default. | Sequential stages can exhaust the overall deadline. The inner handler can return an empty result and the outer handler can produce a 504. Track timeouts apart from legitimate abstentions. |

The [November live pilot](toronto-mississauga-catalog-roadmap.md) recorded 3, 2, 3 and 2 Places attempts across four requests. Both paths still searched live and model query counts varied. This is historical evidence of fan-out, insufficient for a savings estimate.

**Cost baseline.** Offline replays incurred zero external calls. For production, sum attempts actually billed by Places SKU, provider input and output tokens at the applicable model rates, incremental compute and network, and amortized ingestion, review and storage. Divide by admitted requests and separately by verified successful requests. Include failed and empty requests in the numerator. No defensible current dollar figure or savings percentage is available.

Use existing stage logs and JSON response counters as a starting point. The normal stream carries progress without the same JSON response counters. For a separately approved measurement, correlate redacted stage timings, first event, final card, fallback, provider SKU, billable volume and quota rejection by anonymous request ID. Separate warm/cold, price/non-price and catalog eligibility. Never log prompts, menu bodies, identities or exact locations. Reconcile aggregate usage to billing before claiming savings.

## Design

### Alternatives and decision records

The older [PRD](PRD.md) lists vector retrieval and LangChain. The [technical design](technical_design.md) and [earlier overhaul](recommendation_engine_overhaul.md) describe why that assumption changed. The repository now has persistent structured dishes and merged retrieval. It has no demonstrated need for a persistent embedding service.

| Alternative | Expected benefit and evidence | Hosting, cost and scale | Security, maintenance and reversibility | Decision |
| --- | --- | --- | --- | --- |
| A. Improve the existing merged pipeline | Directly addresses the reproduced false matches and parser errors with existing fixtures. | Lowest change cost on current FastAPI and PostgreSQL. Live fan-out remains. | Preserve the provider boundary and deterministic fallback. Isolate verifier changes and regression-test each. | **First choice for correctness.** |
| B. Structured local search plus full text | Addresses missing fields and term matching on permissioned facts. Real gains depend on coverage. | Moderate ingestion and review cost. Existing SQLAlchemy/Alembic stack fits. Measure plans, write overhead and index size. | Add source withdrawal and expiry. Use additive fields and switch reads back to current matching. | **Next experiment alongside live search.** |
| C. Conventional hybrid RAG | Could help abstract cravings and prose quality. No measured advantage on this seed. | Highest near-term storage, processing, model and evaluation burden. Hosted extension and compute headroom unknown. | Embedding rights, mixed versions, prompt injection and fabricated claims require separate controls. Disable vector reads and generation independently. | Defer. |
| D. Adaptive hybrid | Could avoid calls for well-covered cohorts. Earlier index-first search hid alternatives on three queries. | Additional routing rules and monitoring. Costs improve only if bypass is safe and frequent. | Stale coverage and routing regressions. Retain a forced merged path and per-cohort rollback. | Reconsider after paired shadow evidence. |

**Decision 1 — preserve the working stack.** Keep React/Vite, the [Vercel proxy](../frontend/vercel.json), FastAPI, the documented Render backend, Supabase Auth, PostgreSQL and the existing [SQLAlchemy connection layer](../backend/database.py). Keep provider adapters and deterministic response construction. No component merits removal on current evidence. Instrument legacy fallback yield before considering retirement. PostgreSQL is a plausible pilot host. Production throughput still needs representative query plans and load data. Existing area queries and [coordinate index](../backend/migrations/versions/0005_restaurant_catalog.py) justify starting without PostGIS.

**Decision 2 — separate searchable hints from verified facts.** Proposed offline jobs would validate permissions, identify branch and stable dish independently of slot, deduplicate by source version and content hash, retain portion/channel prices, record observation and expiry, and quarantine conflicts. Keep verified facts, user reports, inferred descriptors, unverified claims and unknown values distinct. A refresh failure must not extend validity. An explicit removal should invalidate the fact, search entries and any derivative vectors. Verify duplicate imports, stale updates, retirement and restoration against a disposable copy.

**Decision 3 — make verification independent of retrieval.** Parse typed session constraints with explicit replace, remove and reset operations. Preserve the original request and intersect geography. Merge by branch and dish while retaining evidence IDs, fact status, source, version and freshness. Recheck all mandatory dish facts together, then rank preferences. When facts conflict or expire, use authorized live verification if within budget or explain the missing evidence. Keep “open now” separate from ordinary business status. Return zero to three results with claim-level source links.

**Decision 4 — isolate optional experiments.** Begin with SQL filters, then normalized full text and aliases. Compare candidate union to reciprocal rank fusion before a learned ranker. If residual misses justify it, compare one licensed local multilingual encoder and one approved provider on retrieval lift, CPU/RAM, latency, privacy, dimensions, model stability and full lifecycle cost. No model winner is established. Prefer exact search in PostgreSQL if pgvector is available. Hash changed records, version batches, rebuild separately, switch one model version atomically and keep the previous index for rollback. Consider approximate indexes only after measuring a bottleneck.

For any later generation trial, pass only selected facts, source IDs and matched or missing constraints. Treat retrieved content as data and prohibit tool execution. Validate every claim and citation against the selected facts. On any mismatch, use the deterministic explanation or abstain. Do not introduce agents, a second database, queues, cross-encoders, semantic caching or personalization changes in the first comparison.

## Evaluation plan

1. **Freeze the reference.** Record revision, seed hash, parser, prompt, model, flags, region and provider fixtures. Use today's merged behavior as the reference. Preserve the 34 known cases for regression testing. They have been inspected and cannot serve as a new blind holdout.
2. **Label independently.** Start with a proposed 120 new scenarios balanced by city and split 60 development / 60 sealed by branch and query family. Cover dense and sparse areas, exact and abstract cravings, multilingual aliases, budgets, negative constraints, ambiguous and multi-turn requests, outages, stale sources and no valid answer. Two reviewers should independently label expected branches, dish variants, constraint facts, supporting IDs and acceptable abstentions. Resolve disagreements before running the holdout. This pilot size is exploratory. Increase it if uncertainty is too large.
3. **Diagnose losses.** For each request distinguish missing approved evidence, extraction error, geographic exclusion, prefilter cap, absent retrieval, ambiguous merge, verification rejection, lower rank and misleading display. Count losses at 300 scanned dish rows, four appended local venues and three displayed results separately. Include a dense synthetic area where the correct dish falls beyond row 300.
4. **Run paired comparisons.** Compare the merged baseline with structured local, full text, vector-only, full text plus vector and hybrid plus live supplementation. Vector arms are conditional on permission, resources and unresolved lexical failures. Hold the corpus, eligibility, ranker, queries and replayed provider results fixed wherever possible. Report local-only and supplemented results separately. Evaluate explanations on identical ranked evidence.
5. **Make the decision reproducible.** Publish raw numerator/denominator counts, paired gains and losses, and uncertainty intervals clustered by branch or query family. Report city, intent and failure slices. Lock thresholds on development data. Do not tune after opening the holdout.

| Question | Metric and proposed promotion rule |
| --- | --- |
| Can the question be answered? | Fraction of all queries with a current, authorized matching dish. Separately report coverage by branch, verified option, source age, ingestion success and review effort. |
| Did retrieval find it? | On answerable queries measure dish-level Recall@20, Precision@K, MRR, NDCG and geographic validity before ranking. For a fair top-20 comparison capture pre-cap dish IDs, since today's final list contains at most three venues. The 90% recall objective remains provisional. |
| Was the response correct? | Measure relevant returned items divided by returned items, fixed-slot Precision@3, diversity, missed alternatives, valid abstentions and false empty results separately. Require zero controlled hard violations, zero unsupported factual claims and source support for every factual claim. Human reviewers inspect claims independently of rank labels. |
| Is the change worth shipping? | Require repeatable gains on the declared primary metric with no unexplained loss of valid alternatives, no safety regression and acceptable uncertainty. Measure latency p50/p95/p99, timeout and fallback rates, provider volume, tokens, cost, database load and storage. Review the provisional 300 ms local and 3 s end-to-end p95 targets against hosted measurements. Hold deployment if evidence is inconclusive. |

Use the existing Python evaluators and pytest for deterministic checks. A model judge may assist with explanation preference only. No separate evaluation framework is necessary for this comparison.

## P1-01 baseline results

**Complete · Verified and reviewed.** The full Python suite finished with **274 passed, 7 expected failures and no unexpected failures** in 31.31 seconds. A diagnostic run with `--runxfail` and the environment's catalog flag disabled reproduced exactly the same seven failures and 29 passing controls in the new suites. The tests explicitly enable the pilot where required.

**Scope** · Offline regression fixtures and claim labels only. Seven failures were recorded before P1-02. No live model, account, live menu, hosted database or provider traffic is needed to reproduce the baseline.

| Test group | Passed | Strict expected failures | What was checked |
| --- | ---: | ---: | --- |
| [Catalog labels](../evaluation/p101_catalog.json) and [tests](../tests/test_p101_catalog.py) | 17 | 0 | Nine historical gains, two over-budget variants, two missing ingredients and four paired retrieval controls. |
| [Dish evidence](../evaluation/p101_evidence.json) and [tests](../tests/test_p101_evidence.py) | 6 | 4 | Required facts for each item, evidence attribution, exclusions, negation and conflicting descriptions. |
| [Conversation cases](../evaluation/p101_turns.json) and [tests](../tests/test_p101_turns.py) | 6 | 3 | Typed distance, explicit limits, strict and inclusive boundaries, follow-up, replacement and reset. |
| **P1-01 total** | **29** | **7** | **36 checks.** These are regression cases selected from known behavior. They cannot estimate live accuracy. |

### What the failures establish

| Future package | Reproduced behavior | Acceptance condition |
| --- | --- | --- |
| P1-02 | `split_dish` credits chicken from a different entrée. | Reject the split evidence while keeping the coherent chicken soup. |
| P1-02 | `peanut_unknown` and `pork_unknown` return high-confidence cards without exclusion evidence. | Distinguish unknown from explicit absence. Do not present unknowns as verified matches. A recipe statement alone cannot establish cross-contact safety. |
| P1-02 | `pork_negated` rejects “No pork.” | Recognize explicit negation while rejecting known presence and conflicting statements. |
| P1-03 | `kilometres-are-not-currency` creates an inclusive CA$3 cap and skips menu lookup. | Treat the long and abbreviated distance units alike while still enforcing the real CA$3 control. |
| P1-03 | `typed-radius-excludes-far-branch-inside-map-area` includes a branch about 3.89 km away. | For a 3 km request within a 5 km map area, keep only the branch about 1.11 km away. |
| P1-03 | `burger-nearer-follow-up-keeps-cap` admits a CA$27 burger after “Closer to me.” | Keep the prior CA$15 ceiling until an explicit update or reset. Preserve the distinction between “under” and “at most.” |

### Review and reproduction

The [catalog replay](../scripts/evaluate_chat_catalog.py) still runs all 34 historical queries. The new labels check 13 selected cases against branch IDs, dishes, source links and applicable portions, prices and channels. For `m02` and `m05`, dropping the unsupported ingredient makes the priced item retrievable. For `m06` and `p02`, raising only the ceiling retrieves the requested variant. These four controls run directly against the local lookup. Recovering the original ingredient requests still requires approved evidence.

The evidence suite uses supplied assessment links or the lexical fallback. It maps displayed citations back to the exact fixture items and checks each constraint against independent labels. Conflicting pork evidence may be treated as a violation for abstention. The turn suite freezes model responses, provider results, catalog rows and menu documents while running the real context builder, retrieval, parsing and ranking. The mocked model deliberately omits the prior cap. This isolates deterministic enforcement from model reliability.

The technical review added the four paired controls and moved the distance-label check ahead of expected-failure handling. The radius labels are calculated independently from the fixture coordinates. The tests allow only the recorded failure signatures through dedicated exception types. A different mismatch or an unexpected pass fails the suite. When a fix lands, remove its expected-failure marker and recorded failure after reviewing the positive and negative controls. Preserve the desired assertion.

```powershell
python -m pytest -q -p no:cacheprovider -rx tests/test_p101_catalog.py tests/test_p101_evidence.py tests/test_p101_turns.py
python -m pytest -q -p no:cacheprovider tests
```

At P1-01, `--runxfail` exposed seven defects as ordinary failures. After P1-02 only the three turn cases retain expected-failure markers. The original [Phase 0 measurements](#benchmarks) remain above. For a historical comparison use the catalog and menu files from the reference revision. New source facts or deliberate behavior changes require reviewing the labels before updating them.

## P1-02 dish verification

**Complete · Verified and reviewed locally.** The full Python suite finished with **340 passed, 3 expected failures and no unexpected failures** in 31.11 seconds. All 26 dual-path and direct evidence checks and all 32 ingredient phrase cases passed. The remaining expected failures cover the false CA$3 limit, the out-of-radius branch and the dropped follow-up budget. They belong to P1-03.

**What changed.** The [ranker](../backend/services/evidence_ranker.py) now checks each item before scoring. All required and strong dish characteristics must be supported together. A separate entrée cannot supply a missing ingredient, contribute to the qualifying menu count or appear as a partial match. Branch cuisine and venue tags may accompany a qualifying item. Price and portion checks still run against the same item. Ranking weights, confidence thresholds and the three-card limit are unchanged.

The [ingredient evidence helper](../backend/services/ingredient_evidence.py) distinguishes explicit absence, presence, unknown and conflicting statements. For hard ingredient, diet and health exclusions, a recommendation needs an attributable official menu item with explicit absence for every exclusion. A search hit, a venue tag, a classifier assertion or silence cannot prove absence. Contradictory same-name menu entries block the disputed item. A different qualifying dish at the branch can still pass.

The [intent parser](../backend/services/craving_intent.py) now recognizes peanut terms and common exclusion phrasing in fallback mode. A nearby hedge cannot demote an already identified hard exclusion. [Chat responses](../backend/services/rag_pipeline.py) preserve the ingredient caution even when a budget applies or no candidates are returned. The response asks users to check ingredients and cross-contact directly with the restaurant.

### Evidence review

| Baseline defect | P1-02 outcome |
| --- | --- |
| Chicken credited from another dish | The split pair is rejected. The single spicy chicken noodle soup still passes. |
| Peanut or pork status unknown | Both cases abstain. Explicit recipe absence can pass. Presence, conflicting text and unsupported model claims fail closed. |
| “No pork” rejected by lexical fallback | Explicit absence passes. “Pork broth” and mixed statements remain ineligible. |

All four former expected failures are ordinary assertions in the [dual-path suite](../tests/test_p101_evidence.py). The [fixture](../evaluation/p101_evidence.json) preserves all ten original cases. Each runs once through lexical fallback and once through structured model responses supplied by the test. Six additional checks challenge the gate with unsupported or incomplete links. These tests verify handling of classifier output. They do not measure a live model's interpretation accuracy.

Review also added [phrase-level tests](../tests/test_ingredient_evidence.py) and [ranker and pipeline controls](../tests/test_recommendation_quality.py). The old breadth test implicitly treated “Spicy fish” as pork-free. Its qualifying fish now has explicit evidence. A separate unknown stew must stay out of both the count and the recommendation. Additional controls cover multiple exclusions, contradictory sources, positive requests for an explicitly absent ingredient, branch tags, hedging and budget abstention.

### Results and limits

The paired 34-query [catalog replay](../scripts/evaluate_chat_catalog.py) used the same SQLite seed, lexical inputs and fixture providers for the reference and revised rankers. No branch or displayed dish was lost in either arm. The provider-only arm still returned results on 6 queries and the merged arm on 16, with menu evidence on 6 and 15 respectively. Each arm invoked the simulated provider 34 times.

The only score change was `t15` in both arms. The Beef Rice Bowl fell from 0.908 to 0.888. Boat Noodles mentioned braised beef but lacked rice, so it no longer earned an additional menu breadth bonus. The bowl remained selected. The [20-case synthetic benchmark](../scripts/evaluate_recommendations.py) retained 0.6667 Precision@3 and 1.0 Recall@3 and NDCG@3.

**Limits.** These checks operate on extracted constraints and available evidence. The fallback vocabulary and English phrase rules are deliberately limited. They cannot guarantee extraction of every allergy, recognize every ingredient derivative, verify restaurant practices or establish cross-contact safety. The catalog still skips hard food exclusions and budget requests still skip live enrichment. Some valid requests will therefore return no result. No new provider, database migration, paid call or deployment was involved.

```powershell
python -m pytest -q -p no:cacheprovider tests/test_p101_evidence.py tests/test_ingredient_evidence.py tests/test_recommendation_quality.py
python -m pytest -q -p no:cacheprovider -rx tests
python -m scripts.evaluate_chat_catalog
python -m scripts.evaluate_recommendations
```

## P1-03 session constraints

**Complete · Verified and reviewed locally.** The full Python suite finished with **395 passed, 0 failed and 0 expected failures** in 29.83 seconds. All nine regression cases in [tests/test_p101_turns.py](../tests/test_p101_turns.py) now run as ordinary passing assertions, alongside dedicated unit and pipeline tests in [tests/test_session_constraints.py](../tests/test_session_constraints.py).

**What changed.** The [budget parser](../backend/services/dish_budget.py) now excludes distance (`km`, `kilometres`, `kilometers`, `m`, `metres`, `meters`, `mi`, `miles`, `blocks`, `ft`, `feet`, `yards`), time and portion/count units from both before- and after-amount budget patterns, and exposes `parse_dish_portions` and `parse_dish_channel` for partial follow-up updates.

A new [session constraints resolver](../backend/services/session_constraints.py) folds user-authored turns oldest-to-newest without writing permanent preferences. It strips `ASSISTANT:` messages, older context summaries and `SECONDARY PERSONALIZATION DATA` before parsing. Explicit budget caps, strict/inclusive bounds, portions, ordering channels and typed distances carry across follow-up turns such as “Closer to me” until replaced, explicitly cleared (“no price limit”, “any distance”, “dine in or takeout”) or reset (“start over”).

The [pipeline](../backend/services/rag_pipeline.py) intersects any active typed distance with both the map radius and viewport bounds before provider and catalog retrieval, and enforces a shared final area filter across merged candidates prior to live menu enrichment. `SESSION_CONSTRAINTS_ENABLED` in [config](../backend/config.py) defaults to `True` and disables the resolver independently for rollback.

### Evidence review

| Baseline defect | P1-03 outcome |
| --- | --- |
| “Something within 3 kilometres.” parsed as CA$3 cap | Returns no budget, preserves live menu enrichment and parses a 3,000 m inclusive distance constraint. Explicit “Soup within CA$3.” still enforces the CA$3 cap. |
| 3 km request inside 5 km map admitted a ~3.89 km branch | Intersects typed radius with map radius/bounds in both directions and filters out-of-radius branches before menu fetches. |
| Follow-up “Closer to me” dropped CA$15 burger cap | Retains the CA$15 strict cap across turns, rejecting the CA$27 burger until explicitly replaced (“at most CA$27”) or cleared (“start over” / “no price limit”). |

### Results and limits

The paired 34-query [catalog replay](../scripts/evaluate_chat_catalog.py) retained every previously displayed branch and dish: baseline returned 6 recommendations (6 with menu evidence) and merged returned 16 (15 with menu evidence), with zero displaced verified venues. The [20-case synthetic benchmark](../scripts/evaluate_recommendations.py) retained 0.6667 Precision@3, 1.0 Recall@3 and NDCG@3 and 0.0 unsupported claim rate.

**Limits.** Turn parsing uses deterministic English phrase rules over the bounded session transcript (`context_messages`). Ambiguous natural-language refinements outside these patterns remain unparsed rather than guessed. No database migration, permanent preference write, paid call or deployment was involved.

```powershell
python -m pytest -q -p no:cacheprovider tests/test_p101_turns.py tests/test_session_constraints.py tests/test_chat_catalog.py
python -m pytest -q -p no:cacheprovider -rx tests
python -m scripts.evaluate_chat_catalog
python -m scripts.evaluate_recommendations
```

## P1-04 approved evidence

**Complete · Verified and reviewed locally.** The full Python suite finished with **404 passed, 0 failed and 0 expected failures** in 24.34 seconds. Nine new tests in [tests/test_p104_approved_evidence.py](../tests/test_p104_approved_evidence.py) cover additive migration rehearsal, 90-day TTL enforcement, withdrawal tombstones, idempotence, option-scoped ingredient isolation and feature-flag rollback.

**What changed.** Additive Alembic migration [0008_catalog_dish_evidence.py](../backend/migrations/versions/0008_catalog_dish_evidence.py) and [models](../backend/models.py) add nullable `expires_at`, `verified_facts` and `provenance` columns to `catalog_dishes` and create `catalog_dish_withdrawals` (with PostgreSQL RLS and restricted grants, plus a clean downgrade).

The [importer](../scripts/import_catalog_menus.py) defaults `expires_at` to `checked_on + 90 days`, validates structured `verified_facts` (both dish-level `ingredients` and option-scoped `option_ingredients` matched against declared price keys), computes a deterministic SHA-256 `content_hash` in `provenance`, and supports explicit `withdrawn` entries that hard-delete matching rows from `catalog_dishes` and record tombstones blocking stale re-insertion (`withdrawn_on >= checked_on`).

The [reviewed seed](../data/gta-menu-reviewed.json) remains limited to the 12 reviewed branches (48 dishes) with approved factual ingredient tags added for Mama Molinaro's `Caprese Salad` (`tomatoes`, `mozzarella`, `basil`) and Kamen Ramen's `Gyoza` (option-scoped `pork` on the three pork options and `vegetable` on `"Deep-fried vegetable 6 pieces"`, preventing cross-option leakage).

The [catalog read path](../backend/services/chat_catalog.py) excludes expired rows (`expires_at < today`), matches option-scoped verified ingredients behind `CATALOG_VERIFIED_FACTS_ENABLED` in [config](../backend/config.py) (default `True`), formats verified ingredients into `EvidenceItem.detail` for downstream ranking, and preserves P1-02's fail-closed exclusion guard.

### Evidence review

| Baseline gap | P1-04 outcome |
| --- | --- |
| `m02` mozzarella salad under CA$12 missed due to missing ingredient fact | Recovered (`Caprese Salad`, Regular, CA$11.99, Mama Molinaro's) via approved `verified_facts`. Abstains when `CATALOG_VERIFIED_FACTS_ENABLED=False`. |
| `m05` pork dumplings under CA$10 missed due to missing option ingredient | Recovered (`Gyoza`, Deep-fried 3 pieces, CA$8.00, Kamen) via option-scoped `verified_facts`; `"Deep-fried vegetable 6 pieces"` never inherits `pork`. |
| Negative controls `m06` and `p02` | Both still abstain on price. |
| Expiry, idempotence, withdrawal and migration rollback | Verified on disposable SQLite (`0007` → `0008` → `0007` → `0008`), expired rows filtered, tombstones purge and block stale re-import. |

### Results and limits

On the 34-query [catalog replay](../scripts/evaluate_chat_catalog.py), the merged path rose from **16 to 18 recommendations** and from **15 to 17 matches with official menu evidence** (`m02` and `m05` recovered), with zero displaced verified venues; baseline remained 6 / 6. The [20-case synthetic benchmark](../scripts/evaluate_recommendations.py) retained 0.6667 Precision@3, 1.0 Recall@3 and NDCG@3 and 0.0 unsupported claim rate.

**Limits.** Coverage remains 12 reviewed branches; no automated crawling, embeddings or production database migrations were run. Migration `0008` has been rehearsed locally on SQLite and has not yet been applied to hosted PostgreSQL.

```powershell
python -m pytest -q -p no:cacheprovider tests/test_p104_approved_evidence.py tests/test_p101_catalog.py tests/test_catalog_menu_import.py tests/test_chat_catalog.py
python -m pytest -q -p no:cacheprovider -rx tests
python -m scripts.evaluate_chat_catalog
python -m scripts.evaluate_recommendations
```

## P2-01 retrieval comparison

**Complete · Verified and reviewed locally.** The full Python suite finished with **419 passed, 0 failed and 0 expected failures** in 23.02 seconds (15 new tests in [tests/test_p201_retrieval_comparison.py](../tests/test_p201_retrieval_comparison.py)). Production `/chat` behavior is unchanged; all experimental retrieval arms live in [backend/services/retrieval_experiments.py](../backend/services/retrieval_experiments.py) and are evaluated offline by [scripts/evaluate_retrieval_comparison.py](../scripts/evaluate_retrieval_comparison.py).

**What was compared.** Three isolated local retrieval arms ran against the exact same approved Phase 1 corpus, 90-day TTL expiry filter, option-scoped ingredient rules, fail-closed hard exclusions and fixed Phase 1 ranker:
- `baseline`: current `chat_catalog` (`ORDER BY distance_squared, restaurant.id, slot LIMIT 300` + Python `_tokens_match`).
- `sql_pushdown`: pushes expiry and normalized term/alias predicates into SQL before the 300-row scan cap.
- `fts`: isolated SQLite FTS5 virtual table (`catalog_dishes_fts`, `tokenize='porter unicode61'`, 48 rows / 1,944 text bytes, excluding active withdrawal tombstones) joined with area and expiry filters before the 300-row cap, paired with a documented PostgreSQL `tsvector` + GIN DDL/query specification (`POSTGRES_FTS_SPEC`) for P3-01 rehearsal.

### Paired benchmark results

On the **34-case historical replay**, all three arms matched identically: **18/34 recommendations**, **17/34 with official menu evidence**, and **zero displaced verified venues**.

On the **19-case P2-01 query-family & truncation suite** ([evaluation/p201_retrieval_cases.json](../evaluation/p201_retrieval_cases.json), 15 answerable + 4 negative controls, 5 timed iterations per case):

| Arm | Recall@20 | MRR | Truncation (`@300` / `@4` / `@3`) | Neg-Control FP | Latency p50 / p95 (ms) |
| --- | ---: | ---: | --- | ---: | ---: |
| `baseline` | 0.5333 (8/15) | 0.5333 | 3 / 0 / 0 | 0 | 1.43 / 20.24 |
| `sql_pushdown` | 0.7333 (11/15) | 0.7333 | 0 / 0 / 0 | 0 | 2.11 / 6.05 |
| `fts` | **1.0000 (15/15)** | **1.0000** | **0 / 0 / 0** | **0** | **1.19 / 2.41** |

- **By family (`hits_at_20 / answerable`):** `exact_dish` 4/4 across all arms; `ingredient_budget` 4/4 across all arms; `morphological_alias` (`braising`↔`braised`, `roast`↔`roasted`, `potatoes`↔`potato`, `fries`↔`fried`) 0/4 on `baseline` and `sql_pushdown` vs **4/4 on `fts`**; `dense_truncation` (400 closer non-matching filler rows) 0/3 on `baseline` (all 3 lost at `@300`) vs **3/3 on `sql_pushdown` and `fts`**; `negative_control` (over-budget `m06`/`p02`, hard exclusion, expired dish) **0 false positives** across all arms.
- **Query plans:** SQLite `EXPLAIN QUERY PLAN` confirms `baseline` and `sql_pushdown` scan `ix_catalog_restaurants_lat_lng` then `catalog_dishes`, whereas `fts` drives from `catalog_dishes_fts` (`VIRTUAL TABLE INDEX 0:M7`) before joining `catalog_restaurants` and `catalog_dishes` by primary key, cutting dense p95 latency from ~20 ms to ~2.4 ms.

**Recommendation for P3-01.** Promote **Full-Text Search** (`fts`: PostgreSQL `tsvector` + GIN with a read feature flag and deterministic fallback, keeping mandatory Python option-scoped verification, live supplementation and deterministic explanations). No embeddings, pgvector or LLM generation are justified on current evidence.

```powershell
python -m pytest -q -p no:cacheprovider tests/test_p201_retrieval_comparison.py
python -m pytest -q -p no:cacheprovider -rx tests
python -m scripts.evaluate_retrieval_comparison
python -m scripts.evaluate_chat_catalog
```

## P3-01 conditional FTS integration

**Complete · Verified and reviewed locally.** The full Python suite finished with **430 passed, 0 failed and 0 expected failures** in 25.46 seconds (11 new tests in [tests/test_p301_fts_integration.py](../tests/test_p301_fts_integration.py)). Semantic retrieval (embeddings/pgvector), LLM-generated explanations and live Places bypass remain excluded.

**What changed.** Shared FTS utilities live in a leaf module [backend/services/catalog_fts.py](../backend/services/catalog_fts.py) (reused by `chat_catalog.py`, `retrieval_experiments.py` and `import_catalog_menus.py` with zero circular imports).

Additive Alembic migration [0009_catalog_dish_fts.py](../backend/migrations/versions/0009_catalog_dish_fts.py) adds a PostgreSQL stored generated `tsvector` column (`search_vector`) and GIN index (`ix_catalog_dishes_search_vector`) on `catalog_dishes`, with a reversible `downgrade()` that drops the index before the column. Because `search_vector` is `GENERATED ALWAYS ... STORED`, PostgreSQL inserts, updates and P1-04 withdrawals stay synchronized automatically. On SQLite, [import_catalog_menus.py](../scripts/import_catalog_menus.py) refreshes `catalog_dishes_fts` at the end of `import_index` when present so withdrawals immediately disappear from FTS.

The production [catalog read path](../backend/services/chat_catalog.py) now executes dialect-aware FTS behind `CATALOG_FTS_ENABLED` in [config](../backend/config.py) (default `True`): PostgreSQL `search_vector @@ websearch_to_tsquery('english', :fts_q)` or SQLite `catalog_dishes_fts MATCH :fts_q`, both with expiry pushed before `.limit(300)`. If the flag is disabled, the FTS table/column is missing, or FTS raises `SQLAlchemyError`, the handler calls `db.rollback()`, logs a redacted warning (no query text or PII) and falls back seamlessly to the Phase 1 baseline scan. Mandatory Python option-scoped ingredient verification, same-dish checks, 90-day TTL and fail-closed hard exclusions remain unchanged.

### Validation summary

- **18 unseen blind cases** ([evaluation/p301_blind_cases.json](../evaluation/p301_blind_cases.json), zero dish overlap with P1-01/P2-01): 8 exact/multi-constraint, 4 morphological (Porter1), 2 dense-area stress (400 closer filler rows) and 4 negative controls — all passed with exact `(branch_id, dish_name, source_url)` citations and **0 negative-control false positives**.
- **Outage & fallback controls:** verified missing FTS table fallback, simulated FTS `OperationalError` rollback + redacted warning, `CATALOG_FTS_ENABLED=False` bypass, Google Places 503 outage in `rag_pipeline.generate_recommendations` still serving verified local FTS citations, hostile FTS syntax sanitization, and immediate withdrawal removal from SQLite FTS.
- **Migration rehearsal:** verified disposable SQLite Alembic `0008 → 0009 → 0008 → 0009` round-trip and offline PostgreSQL SQL (`upgrade --sql` / `downgrade --sql`) emitting `GENERATED ALWAYS AS`, `USING GIN`, `DROP INDEX IF EXISTS ix_catalog_dishes_search_vector`, and `DROP COLUMN IF EXISTS search_vector`.
- **Regression replays:** `evaluate_chat_catalog` retained 18 recommendations / 17 menu-evidence matches / 0 displaced venues; `evaluate_recommendations` retained 0.6667 Precision@3, 1.0 Recall@3 and NDCG@3 and 0.0 unsupported claim rate.

**Limits.** Migrations `0008` and `0009` have been rehearsed locally and have not yet been applied to hosted PostgreSQL. Hosted query plans, latency, quota accounting and shadow telemetry remain for **P4-01 Release review**.

```powershell
python -m pytest -q -p no:cacheprovider tests/test_p301_fts_integration.py tests/test_p201_retrieval_comparison.py tests/test_p104_approved_evidence.py tests/test_p101_catalog.py
python -m pytest -q -p no:cacheprovider -rx tests
python -m scripts.evaluate_chat_catalog
python -m scripts.evaluate_recommendations
```

## P4-01 release review

**Offline audit complete · Hosted rollout pending owner execution.** Automated release-readiness checks in [tests/test_p401_release_readiness.py](../tests/test_p401_release_readiness.py) (5 tests) and frontend `ChatPanel.test.tsx` (16 tests) passed alongside the full Python suite (**435 passed, 0 failed, 0 expected failures**).

### Offline release-readiness audit

| Area | Verified status |
| --- | --- |
| Migration chain & RLS | Linear 9-step Alembic chain (`0001_supabase_security` → `0009_catalog_dish_fts`). Offline PostgreSQL SQL generation confirms `0008` enables RLS and `REVOKE ALL FROM PUBLIC, anon, authenticated` on `catalog_dish_withdrawals`, `0009` creates stored generated `search_vector` + GIN index, and `0009 → 0007` downgrade drops index before column before table. |
| Independent rollback flags | `SESSION_CONSTRAINTS_ENABLED`, `CATALOG_VERIFIED_FACTS_ENABLED` and `CATALOG_FTS_ENABLED` all default to `True` and disable independently via environment variables. `CATALOG_FTS_ENABLED` also falls back gracefully to the Phase 1 baseline scan if `search_vector` is absent or errors. |
| Security & disclosure alignment | Updated [docs/security_operations.md](security_operations.md) to accurately document opt-in signed-in conversation storage (guest chats stay ephemeral; signed-in threads save only on explicit save or History opt-in with export/delete/clear). Aligned [ChatPanel.tsx](../frontend/src/components/ChatPanel.tsx) guest age dialog with the general notice (`OpenAI or Gemini`). FTS fallback logs record only the dialect name (no prompts, coordinates or PII). |
| Quota & timeout guardrails | Verified `AUTO_CREATE_SCHEMA` defaults `False`, `CHAT_PIPELINE_TIMEOUT_SECONDS >= CHAT_RANKING_TIMEOUT_SECONDS`, and guest/account/global daily chat and Places limits are strictly ordered and positive. |

### Production rollout & rollback runbook (Render + Supabase PostgreSQL)

1. **Snapshot backup:** Take a Supabase PostgreSQL backup/snapshot before schema changes.
2. **Deploy application code:** Safe to deploy ahead of migrations because `CATALOG_FTS_ENABLED` falls back automatically to the Phase 1 baseline scan if `search_vector` does not exist yet.
3. **Apply additive migrations:** Run `python -m alembic upgrade head` against production PostgreSQL (applies `0008_catalog_dish_evidence` and `0009_catalog_dish_fts`).
4. **Refresh reviewed dishes:** Re-run `python -m scripts.import_catalog_menus --checks <latest-checks.jsonl>` so `expires_at` (90-day TTL), `verified_facts`, `provenance`, and generated `search_vector` populate cleanly.
5. **Verify hosted query plan & health:** Confirm `/api/health` returns 200, check `EXPLAIN ANALYZE` on a sample FTS query to confirm `ix_catalog_dishes_search_vector` GIN index usage, and monitor redacted `fts_fallback` warnings and `X-Places-Requests` counters.
6. **Rollback order (if needed):**
   - Set `CATALOG_FTS_ENABLED=false` (and/or `CATALOG_VERIFIED_FACTS_ENABLED=false`, `SESSION_CONSTRAINTS_ENABLED=false`) in Render env vars and verify error rates return to baseline.
   - Only if schema rollback is required after disabling flags: `python -m alembic downgrade 0007_catalog_menu_index` (drops GIN index → drops `search_vector` → drops `catalog_dish_withdrawals` and `0008` columns).

### Remaining owner-gated items before full production sign-off
- Execute the hosted migration (`0008` + `0009`), re-import `gta-menu-reviewed.json`, and run `python -m scripts.verify_hosted_rollout --database-url <PROD_DATABASE_URL> --health-url <PUBLIC_API_URL>/health` on Supabase PostgreSQL + Render.
- *(Optional)* Review aggregate-only redacted counters from [backend/services/observability.py](../backend/services/observability.py) during a hosted measurement window.

### Completed operational & quality hardening
- **Security hygiene:** Resolved all 17 frontend `npm audit` vulnerabilities (2 critical, 3 high, 12 moderate → **0 vulnerabilities**); all 146 frontend Vitest tests, TypeScript typecheck, ESLint (`--max-warnings=0`) and Vite production build pass.
- **Hosted rollout verifier & redacted telemetry:** Added read-only [scripts/verify_hosted_rollout.py](../scripts/verify_hosted_rollout.py) (checks revision `0009`, schema columns/tables, PostgreSQL RLS & grants, GIN `EXPLAIN`, freshness counts and `/api/health`) and thread-safe, aggregate-only [backend/services/observability.py](../backend/services/observability.py) (bounded stage latency ring buffers + request/FTS/Places/timeout counters; zero prompts, PII or coordinates).
- **Catalog freshness & collision audits:** Added [scripts/check_catalog_freshness.py](../scripts/check_catalog_freshness.py) (48/48 reviewed dishes active, 52 days remaining until `2027-02-19` as of `2026-12-29`) and [scripts/audit_catalog_collisions.py](../scripts/audit_catalog_collisions.py) (classified all 5 normalized `(name, address)` collisions across 10,111 listed branches: 1 likely duplicate at 10.6 m [`Veggie D'Light`], 2 nearby/multi-unit [`Harvey's`, `Red Lobster`], 2 distinct/address-reuse [`McDonald's`, `Subway`]; none have reviewed dishes).

## P5-01 offline shadow & expanded eval

**Offline shadow evaluation complete · `always_merged` confirmed.** Built [evaluation/p501_expanded_blind_cases.json](../evaluation/p501_expanded_blind_cases.json) (40 deterministic offline scenarios split `20 dev` / `20 sealed` across 8 slices: `exact_dish`, `morphological`, `multilingual_alias`, `ingredient_budget`, `negative_exclusion`, `multi_turn_session`, `stale_expired`, `provider_outage`) and [scripts/evaluate_p501_shadow.py](../scripts/evaluate_p501_shadow.py) (covered by [tests/test_p501_shadow_and_blind_eval.py](../tests/test_p501_shadow_and_blind_eval.py)).

- **Expanded 40-case blind suite:** **40/40 passed** (`20/20 dev`, `20/20 sealed`; `5/5` on all 8 slices), **0 false positives**, **0 citation mismatches**.
- **Adaptive local-first bypass shadow (34 historical cases):**
  - `adaptive_bypass_min_1` saved 14/34 Places replays but **displaced verified alternatives on `m08` and `m09`** (`safe_to_enable: false`).
  - `adaptive_bypass_min_2` and `adaptive_bypass_min_3` saved 0 calls on the 12-branch catalog (`safe_to_enable: false`).
  - **Decision:** Keep production on `always_merged` until reviewed branch coverage expands materially.
- **Diversity (`always_merged`):** 11 unique venues, 17 unique dishes, 1.1667 avg recommendations per hit, **0 duplicate venue cards**.

## Roadmap

**Phases 1–3, P4-01 offline audit/tooling, and P5-01 offline shadow evaluation are complete locally.** Hosted migration execution (`0008`/`0009`) on Supabase PostgreSQL remains owner-gated.

| Package and dependency | Scope and exclusions | Acceptance evidence | Migration, cost and rollback |
| --- | --- | --- | --- |
| P1-01 · Baseline fixtures · **Complete** | Added three fixture files and three test modules. No runtime changes or real user data. | [Results and review](#p1-01-baseline-results) cover known failures, successes and appropriate abstentions. | Local only. Revert the six additions to remove the tests. The Phase 0 report remains above. |
| P1-02 · Dish verification · **Complete** | Enforce joint dish evidence and explicit exclusions without retuning scores. | [Verification and comparison](#p1-02-dish-verification) cover both assessment paths and all historical replay results. | No schema change. Roll back the parser, helper, ranker and pipeline together if needed. Retain regression tests and block unverified exclusion responses. |
| P1-03 · Session constraints · **Complete** | Separate distance and price, carry explicit limits across turns and respect corrections. No permanent preference writes. | [Verification and review](#p1-03-session-constraints) cover units, bounds intersection, reset, channel, portion, rollback flag and all nine turn cases. | Session-scoped only. Disable `SESSION_CONSTRAINTS_ENABLED` independently to roll back to single-turn budget parsing. |
| P1-04 · Approved evidence · **Complete** | Extended schema, importer and read path for verified facts, 90-day TTL and withdrawal tombstones across the 12 reviewed branches. No automated expansion. | [Verification and review](#p1-04-approved-evidence) cover disposable migration rehearsal, expiry, idempotence, withdrawal, option scoping and `m02`/`m05` recovery. | Additive Alembic migration `0008` rehearsed locally (not applied to production). Disable `CATALOG_VERIFIED_FACTS_ENABLED` independently to roll back to name-only matching. |
| P2-01 · Retrieval comparison · **Complete** | Compared `baseline`, `sql_pushdown` and `fts` offline with the fixed ranker. Excluded live bypass, embeddings and production `/chat` changes. | [Paired benchmark report](#p2-01-retrieval-comparison) covers 34 historical cases, 5 query families, 300-row truncation losses, query plans and latency. | Isolated offline index only. Zero runtime `/chat` changes; PostgreSQL `tsvector`/GIN DDL documented for P3-01 rehearsal. |
| P3-01 · Conditional integration · **Complete** | Integrated FTS into `chat_catalog.py` behind `CATALOG_FTS_ENABLED` with graceful fallback and SQLite importer sync. Excluded embeddings, generated explanations and live bypass. | [Validation summary](#p3-01-conditional-fts-integration) covers 18 unseen blind citation cases, outage/fallback tests, withdrawal sync and `0009` migration rehearsal. | Additive Alembic migration `0009` rehearsed locally (not applied to production). Disable `CATALOG_FTS_ENABLED` to revert to the Phase 1 baseline scan before dropping indexes. |
| P4-01 · Release review · **Offline audit & tooling complete** | Audited security/RLS, fixed disclosures, resolved 17 npm audit vulns, added `verify_hosted_rollout.py`, redacted `observability.py`, freshness & collision audits. Hosted migration execution remains owner-gated. | [Release review & runbook](#p4-01-release-review) plus `test_p401_release_readiness.py`, `test_hosted_rollout_and_telemetry.py` and `test_catalog_freshness_and_collisions.py`. | Follow the ordered flag-first rollback before any `alembic downgrade 0007_catalog_menu_index`. |
| P5-01 · Optional follow-up · **Offline shadow evaluated** | Built 40-case dev/sealed blind suite and offline adaptive-bypass + diversity shadow harness. Confirmed `always_merged` must remain active; embeddings and live bypass remain deferred. | [P5-01 shadow & blind eval](#p5-01-offline-shadow--expanded-eval) plus `test_p501_shadow_and_blind_eval.py`. | Strictly offline/experimental. Zero runtime `/chat` bypass or paid services enabled. |

## Risk register

Likelihood is qualitative for the current design. Reproduced means a controlled input triggers the issue. Traffic prevalence is unknown.

| Risk | Likelihood / impact | Detection and mitigation | Remaining uncertainty |
| --- | --- | --- | --- |
| Separate dishes satisfy one request | Reproduced / high | Compare required IDs per dish and reject unsupported combinations. | Legitimate bundles and substitutions need labels. |
| Unknown exclusion treated as acceptable | Reproduced / high | Test presence, absence, unknown and contradictory sources. Require explicit evidence or abstain. | Source scope and cross-contact remain uncertain. |
| Budget or radius changes between turns | Reproduced / high | Replay typed updates, corrections and viewport edges. Preserve explicit constraints. | Real language variants and provider behavior. |
| Stale price, wrong branch or withdrawn source | Plausible / high | Audit date, branch, source version and deletion propagation. Suppress invalid evidence. | Update cadence and permitted retention by source. |
| Unapproved reuse or private context exposure | Plausible / high | Review source grants, provider disclosure, session isolation, export and erasure. Keep private data outside shared indexes. | Hosted settings and provider agreements. |
| Malicious retrieved content or excessive ingestion | Plausible / high | Preserve public-address and redirect checks, type and byte caps, bounded concurrency, restricted parsing and known-ID validation. Test hostile fixtures without external calls. | Network egress controls and new parser behavior. |
| Provider outage or unbounded cost | Plausible / high | Track attempts versus reservations, stage deadlines, failures and billed volume. Stop additional work at approved limits and return an honest partial result. | Current provider caps, unit prices and traffic mix. |
| Retrieval gains hide lost alternatives | Observed in prior pilot / medium | Compare branch plus dish identities before and after merge. Keep parallel supplementation until proven safe to skip. | Sparse coverage and fixture bias. |
| Migration or index exceeds capacity | Conditional / high | Measure relation size, plan changes, rebuild headroom and restore time. Preserve PostgreSQL RLS, restricted grants, parameterized access and server-only writes. | Available extensions, CPU, memory, storage and connection limits. |

## Owner decisions

Phase 0 supports a direction and a small next step. The following decisions remain open.

1. **Product policy.** Confirm how strict exclusions, uncertain ingredients, distance versus viewport, currency and freshness should be communicated. Default to explicit uncertainty when evidence is missing.
2. **Data rights.** Identify which branches and fields have documented permission for new processing. Assign an owner for review, refresh and removal. No new source or embedding permission is assumed.
3. **Production evidence.** Approve an aggregate-only measurement window and spending ceiling if hosted verification is wanted. Confirm provider quotas, billing rates, hosting resources and the latency objective. A live estimate cannot be reconstructed from mock calls.
4. **Implementation.** Phases 1–3 and the P4-01 offline release audit are complete locally. Hosted migration execution (`0008`/`0009`), Dependabot triage, and any aggregate-only shadow measurement window await owner action. Paid services, embeddings, broad collection and live experiments remain outside the approved scope.

## Full improvement brief

The following 28 sections preserve the original scope, exploratory targets and authorization boundaries. The proposal's initial status describes the starting point of this investigation.

<details>
<summary>Expand the complete original proposal</summary>

## 1. Document status

- **Status:** Proposed, pending technical investigation
- **Project:** CraveAI
- **Initiative:** Recommendation engine modernization
- **Scope:** Data engineering, information retrieval, recommendation quality, retrieval-augmented generation, production reliability
- **Repository:** https://github.com/yoonalexander/CraveAI

This document represents an initial engineering proposal. It does not constitute an approved implementation plan.

All architectural recommendations must be validated against the current repository, database schema, deployment environment, provider restrictions, operating costs, and measurable product requirements.

## 2. Engineering mandate

Act as a senior software engineer, AI engineer, and technical architect responsible for improving CraveAI.

The objective is to evolve CraveAI into a reliable, scalable, evidence-grounded food recommendation platform capable of understanding natural-language cravings and identifying relevant dishes at nearby restaurants.

An additional objective is to investigate whether CraveAI would benefit from a more conventional Retrieval-Augmented Generation (RAG) architecture incorporating persistent knowledge retrieval, vector embeddings, hybrid search, context construction, and grounded language model generation.

However, implementing RAG is not itself the definition of success.

The primary objective is improving the product.

Every proposed architectural change should address at least one of the following:

- Recommendation accuracy.
- Dish and restaurant coverage.
- Retrieval relevance.
- Evidence quality.
- Data freshness.
- User experience.
- Response latency.
- Operational reliability.
- Operating costs.
- Maintainability.
- Scalability.
- Security and privacy.

Do not introduce architectural complexity solely to make the project appear more technically sophisticated.

## 3. Current understanding of CraveAI

CraveAI is a location-aware restaurant recommendation application that translates natural-language food cravings into evidence-backed recommendations.

The documented technology stack includes:

- React, TypeScript, and Vite.
- Python and FastAPI.
- OpenAI and Gemini integrations.
- Google Places API.
- Official restaurant menu retrieval.
- Supabase Auth.
- PostgreSQL.
- SQLAlchemy and Alembic.
- Vercel frontend hosting.
- Render backend hosting.

The existing recommendation pipeline is understood to approximately follow this sequence:

```text
User craving and location
    -> Structured intent extraction
    -> Dish-oriented search query generation
    -> Google Places retrieval
    -> Local restaurant catalog retrieval
    -> Official menu evidence acquisition
    -> Model-assisted evidence classification
    -> Deterministic constraint scoring
    -> Evidence and confidence thresholds
    -> Grounded restaurant recommendations
```

The repository documentation also indicates that:

- Recommendations prioritize actual dish evidence.
- The engine returns zero to three restaurants rather than filling slots with weak recommendations.
- Dietary requirements, exclusions, preferences, and required constraints receive different treatment.
- Multiple unrelated dishes cannot be combined to manufacture a coherent match.
- Restaurant ratings contribute only a small portion of the final score.
- Final explanations are constructed from attributable evidence.
- A Toronto and Mississauga restaurant catalog already exists.
- Persistent vector embeddings are intentionally absent.
- The current evaluation framework contains a limited synthetic dataset.

These statements must be verified against the latest implementation.

Do not assume that the README or historical design documents perfectly represent the current code.

## 4. Initial engineering principles

The following principles should govern the investigation.

### 4.1 Product quality over architectural novelty

Do not adopt vector databases, agents, orchestration frameworks, or additional language models unless they solve an identified problem.

### 4.2 Preserve existing strengths

CraveAI already contains potentially valuable deterministic recommendation logic.

Do not discard working constraint validation, evidence attribution, confidence gating, security controls, or provider budgets merely to adopt a conventional RAG architecture.

### 4.3 Evidence before inference

Verified restaurant and menu information must take precedence over model-generated assumptions.

A semantically similar dish is not necessarily a valid recommendation.

### 4.4 Incremental modernization

Prefer extending and improving existing components over rewriting the application.

### 4.5 Measure before optimizing

Establish a baseline before proposing performance or quality improvements.

### 4.6 Cost-conscious development

Prefer existing infrastructure, open-source tooling, and available free-tier resources.

Do not introduce paid services, increase existing spending commitments, or authorize automatic overages without explicit approval.

### 4.7 Production safety

Every significant architectural change must have a migration strategy, testing strategy, rollback mechanism, and clearly defined acceptance criteria.

## 5. Phase 0: Comprehensive repository investigation

Before proposing implementation changes, thoroughly inspect the repository.

Review relevant:

- README files.
- AGENTS.md and repository instructions.
- Architecture documentation.
- Product requirements.
- Historical design proposals.
- Backend services.
- Frontend recommendation flows.
- Database models.
- Database migrations.
- Catalog import scripts.
- Evaluation scripts.
- Tests.
- Deployment configuration.
- Environment configuration.
- Security policies.
- Provider integration boundaries.
- Data retention policies.

Pay particular attention to the following documented files, if they still exist:

```text
backend/services/craving_intent.py
backend/services/restaurant_retrieval.py
backend/services/menu_evidence.py
backend/services/evidence_ranker.py
backend/services/rag_pipeline.py
backend/services/recommendation_models.py

docs/technical_design.md
docs/recommendation_engine_overhaul.md
docs/PRD.md

evaluation/craving_cases.json

scripts/evaluate_recommendations.py
scripts/benchmark_latency.py
scripts/import_restaurant_catalog.py

data/README.md
SECURITY.md
```

Identify additional relevant files independently.

### Required investigation outputs

Determine:

1. How recommendation requests actually execute.
2. Which components are deterministic and which depend on language models.
3. Where external information enters the system.
4. What restaurant and dish information is persisted.
5. What information is intentionally ephemeral.
6. How the existing local catalog participates in recommendations.
7. How retrieval candidates are generated and merged.
8. How constraints are classified and enforced.
9. How evidence is verified.
10. How confidence scores are calculated.
11. How recommendations are generated and displayed.
12. How failures, timeouts, and provider outages are handled.
13. How quotas and API budgets are enforced.
14. How conversation context affects recommendations.
15. How feedback and preferences are stored and used.
16. Whether architectural documentation matches implementation.
17. Which existing components should be preserved, extended, replaced, or removed.

Produce a current-state architecture diagram supported by actual code references.

## 6. Problem identification

Investigate the following potential problems without assuming they are all present.

### 6.1 Data coverage

Determine whether CraveAI has sufficient restaurant and dish information to produce consistently useful recommendations.

Investigate:

- Restaurant catalog size.
- Geographic coverage.
- Number of indexed dishes.
- Restaurants with verified menus.
- Cuisine coverage.
- Price coverage.
- Ingredient and dietary information coverage.
- Duplicate records.
- Missing metadata.
- Menu freshness.

Identify whether data coverage is currently a greater limitation than retrieval algorithms.

### 6.2 Retrieval limitations

Determine whether the existing retrieval system misses relevant dishes because it depends on restaurant-oriented search providers.

Investigate:

- Abstract cravings.
- Synonyms.
- Dish aliases.
- Multilingual dish names.
- Taste and texture descriptions.
- Cuisine-independent requests.
- Complex multi-constraint queries.
- Geographic restrictions.
- Negative constraints.

### 6.3 Latency

Identify the most expensive stages of the recommendation pipeline.

Potential sources include:

- Intent extraction.
- Google Places requests.
- Menu downloading.
- HTML and structured-data parsing.
- Evidence classification.
- Candidate ranking.
- Database queries.
- Language model generation.
- Network overhead.
- Hosting cold starts.

Do not optimize based on intuition alone.

### 6.4 Operating costs

Determine the current cost structure and scaling limitations.

Investigate:

- Google Places requests per recommendation.
- Language model requests per recommendation.
- Input and output token consumption.
- Database storage.
- Compute requirements.
- Menu ingestion requirements.
- Free-tier limits.
- Quota enforcement.

### 6.5 Recommendation quality

Investigate whether existing scores correlate with recommendations that users would actually consider relevant.

Identify failure modes such as:

- Relevant restaurants being excluded.
- Irrelevant restaurants being recommended.
- Incorrect dish associations.
- Overly restrictive thresholds.
- Unsupported dietary claims.
- Inaccurate prices.
- Stale menus.
- Weak explanations.
- Repetitive recommendations.
- Excessive empty results.

## 7. Proposed target architecture

Investigate the feasibility of separating CraveAI into two logical pipelines.

These are logical responsibilities, not a requirement to introduce separate services.

### 7.1 Offline data pipeline

```text
Authorized restaurant and menu sources
    -> Data acquisition
    -> Parsing and extraction
    -> Normalization
    -> Deduplication
    -> Data quality validation
    -> Provenance assignment
    -> Structured dish storage
    -> Search indexing
    -> Optional embedding generation
    -> Freshness monitoring
```

### 7.2 Online recommendation pipeline

```text
User query
    + Location
    + Conversation context
    + Authorized preferences
        |
        v
Structured intent extraction
        |
        v
Retrieval planning
        |
        +---------------------------+
        |                           |
        v                           v
Local knowledge retrieval      Live external retrieval
        |                           |
        +-------------+-------------+
                      |
                      v
Candidate fusion and deduplication
                      |
                      v
Hard constraint filtering
                      |
                      v
Evidence verification
                      |
                      v
Recommendation ranking
                      |
                      v
Grounded response construction
                      |
                      v
Output validation
                      |
                      v
Recommendations and citations
```

The intended architecture should support local-first retrieval where reliable data exists, while preserving live retrieval for coverage gaps and freshness-sensitive information.

## 8. Data acquisition and knowledge base

A reliable dish corpus is likely the most important prerequisite for meaningful RAG adoption.

Investigate how the existing restaurant catalog can be extended into a persistent, structured dish knowledge base.

### 8.1 Data source investigation

Evaluate potential sources:

- Existing reviewed catalog records.
- Restaurant-provided menu data.
- Official restaurant websites where persistence and indexing are permitted.
- Licensed or open datasets.
- Restaurant partnerships.
- Manually curated records.
- User-submitted information with appropriate verification and consent.
- Other authorized public data sources.

For every proposed source, document:

- Ownership.
- Licensing.
- Terms of service.
- Storage permissions.
- Indexing permissions.
- Embedding permissions.
- Redistribution restrictions.
- Attribution requirements.
- Expected coverage.
- Freshness.
- Acquisition cost.
- Maintenance burden.

Public accessibility does not automatically authorize persistent storage, redistribution, or embedding.

Do not assume Google Places content can be permanently stored or incorporated into an embedding corpus.

### 8.2 Proposed dish schema

Investigate a structured representation containing fields such as:

```text
dish_id
restaurant_id
menu_id
name
normalized_name
description
category
cuisine
ingredients
dietary_attributes
allergen_information
taste_attributes
texture_attributes
temperature_attributes
price
currency
portion
availability
source_id
source_url
source_type
evidence_quality
verified_at
observed_at
expires_at
content_hash
embedding_model_version
```

This is a conceptual schema, not an approved database design.

Determine which fields should be normalized, optional, versioned, or represented through relational tables.

### 8.3 Evidence classification

Explicitly distinguish between:

- Verified source facts.
- User-submitted claims.
- Model-inferred characteristics.
- Unverified information.
- Unknown information.

For example:

```text
Restaurant menu states:
    Contains tofu and vegetables.

Model inference:
    May be suitable for a vegetarian diet.

Verified vegetarian status:
    Unknown unless sufficient evidence exists.
```

Inferred attributes may assist retrieval but must not automatically satisfy hard factual or safety-sensitive constraints.

### 8.4 Ingestion requirements

Investigate:

- Idempotent ingestion.
- Incremental updates.
- Stable dish identifiers.
- Duplicate detection.
- Content hashing.
- Source versioning.
- Menu change detection.
- Deleted or discontinued dishes.
- Price changes.
- Location-specific menus.
- Seasonal menus.
- Ingestion retries.
- Failure isolation.
- Manual review workflows.
- Data quality reporting.
- Source removal and deletion propagation.

Do not require large-scale automated crawling for the initial prototype.

A small, high-quality, permissioned corpus may be sufficient to evaluate the architecture.

## 9. Retrieval engineering

Evaluate multiple retrieval approaches independently.

### 9.1 Structured retrieval

Use relational queries and explicit metadata filters for information such as:

- Geographic location.
- Price.
- Cuisine.
- Verified ingredients.
- Dietary attributes.
- Restaurant identity.
- Availability.

### 9.2 Full-text search

Investigate PostgreSQL full-text search for:

- Exact dish names.
- Ingredient names.
- Cuisine terminology.
- Restaurant names.
- Keyword relevance.
- Dish descriptions.

Consider whether additional normalization or trigram matching is beneficial.

### 9.3 Semantic retrieval

Investigate vector embeddings for conceptual food similarity.

Example:

```text
User query:
    Something warm, comforting, rich and slightly spicy.

Potential semantic matches:
    Spicy ramen
    Gamjatang
    Thai curry
    Spicy beef noodle soup
```

The objective is to identify relevant candidates that keyword search alone might miss.

Evaluate whether semantic retrieval improves actual dish-level recall.

Do not treat cosine similarity as recommendation confidence or evidence of constraint satisfaction.

### 9.4 Hybrid retrieval

Investigate combining:

- Structured metadata filtering.
- Full-text search.
- Vector similarity.
- Geographic filtering.
- Existing local catalog retrieval.
- Live Google Places retrieval.

Potential fusion methods include:

- Reciprocal Rank Fusion.
- Weighted score fusion.
- Candidate union followed by deterministic ranking.
- Learned fusion, if sufficient evaluation data eventually exists.

Start with the simplest approach that demonstrates measurable improvement.

### 9.5 Geographic retrieval

Investigate whether PostgreSQL geographic queries or PostGIS would improve:

- Radius filtering.
- Distance calculations.
- Geographic indexing.
- Search expansion.
- Location-aware ranking.

Evaluate whether PostGIS is necessary at the current catalog size.

### 9.6 Retrieval experiments

Compare at minimum:

| Experiment | Retrieval approach |
|---|---|
| Baseline | Existing production recommendation pipeline |
| A | Structured local retrieval |
| B | Full-text local retrieval |
| C | Vector semantic retrieval |
| D | Hybrid full-text and vector retrieval |
| E | Hybrid local retrieval with live external supplementation |

Use the same corpus and evaluation cases where possible.

Document the quality, latency, cost, complexity, and operational implications of each approach.

## 10. Embedding architecture investigation

If vector retrieval is justified, investigate embedding options.

Potential approaches:

- Open-source local embedding models.
- BGE-family embedding models.
- Sentence Transformers.
- Gemini embedding APIs.
- OpenAI embedding APIs.

These are candidates for evaluation, not approved dependencies.

Compare:

- Food-domain retrieval quality.
- Multilingual performance.
- Embedding dimensions.
- Model size.
- CPU and memory requirements.
- Inference latency.
- Batch processing support.
- Hosting compatibility.
- API costs.
- Privacy implications.
- Licensing.
- Model version stability.

Investigate using the existing Supabase PostgreSQL database with pgvector.

Avoid introducing a separate vector database unless PostgreSQL cannot satisfy demonstrated requirements.

### Embedding lifecycle

The design should account for:

- Model versioning.
- Re-embedding changed dishes.
- Content hash comparisons.
- Embedding failures.
- Incremental indexing.
- Batch generation.
- Model migration.
- Mixed-version prevention.
- Index rebuilds.
- Storage growth.

Consider exact vector search for small datasets before introducing approximate nearest-neighbor indexes.

Evaluate HNSW or IVFFlat only when dataset size and measured performance justify them.

## 11. Recommendation ranking

The existing deterministic ranker should be treated as an important architectural asset.

Investigate whether it can consume candidates from multiple retrieval sources without losing existing guarantees.

Potential ranking signals include:

- Semantic relevance.
- Keyword relevance.
- Required constraint satisfaction.
- Preference satisfaction.
- Dish coherence.
- Evidence quality.
- Data freshness.
- Geographic distance.
- Price suitability.
- Restaurant ratings.
- User preferences.
- Recommendation diversity.

Hard constraints must remain distinct from soft ranking signals.

A highly relevant semantic match must not override a required exclusion.

Investigate whether the current scoring weights and thresholds remain appropriate after introducing additional retrieval sources.

Do not introduce a cross-encoder reranker until simpler retrieval and ranking approaches have been benchmarked.

## 12. Conventional RAG integration

If justified by the investigation, evolve CraveAI toward a conventional RAG architecture.

The proposed stages are:

```text
Query understanding
    -> Query transformation
    -> Knowledge retrieval
    -> Candidate reranking
    -> Evidence selection
    -> Context construction
    -> Grounded generation
    -> Citation and factual validation
```

### 12.1 Query transformation

Investigate:

- Query rewriting.
- Synonym expansion.
- Dish-oriented search generation.
- Multi-constraint decomposition.
- Ambiguity resolution.
- Conversation-aware retrieval queries.

Preserve the original user intent and required constraints.

### 12.2 Context construction

The language model should receive only the information necessary to construct a useful recommendation.

Potential context:

- Original user query.
- Validated structured intent.
- Selected dishes.
- Verified restaurant information.
- Relevant menu evidence.
- Source identifiers.
- Price information.
- Matched and unmatched constraints.
- Evidence quality indicators.

Do not provide the model with unrestricted raw web content.

### 12.3 Grounded generation

Investigate whether generated explanations improve the user experience compared with existing deterministic explanations.

The model must not invent:

- Restaurants.
- Dishes.
- Ingredients.
- Prices.
- Dietary certifications.
- Opening hours.
- Availability.
- Distances.
- Evidence sources.

Use structured generation and explicit validation.

Preserve deterministic response construction as a fallback.

### 12.4 Citation validation

Generated claims must reference actual retrieved evidence.

Investigate claim-level validation and whether source identifiers can be used to prevent invented citations.

### 12.5 Abstention

The system must be able to communicate that it cannot find sufficient evidence.

Do not force recommendations when the available knowledge is inadequate.

## 13. Conversational retrieval

Investigate the current conversation architecture before proposing changes.

CraveAI should ideally support follow-up requests such as:

```text
User:
    I want something spicy and comforting.

User:
    Make it cheaper.

User:
    Actually, no pork.

User:
    Something within 3 kilometres.
```

The system should preserve relevant constraints while updating explicitly changed requirements.

Investigate:

- Conversation state representation.
- Constraint inheritance.
- Constraint replacement.
- Negative preferences.
- Context expiration.
- User corrections.
- Explicit versus inferred preferences.
- Query rewriting.
- Context window limits.
- Privacy and retention requirements.

Do not automatically convert temporary conversational preferences into permanent user preferences.

## 14. Adaptive retrieval

Investigate a retrieval planner that selects the least expensive reliable retrieval strategy for a request.

Examples:

| Request | Potential strategy |
|---|---|
| Find ramen nearby | Structured and full-text local retrieval |
| Something comforting and spicy | Hybrid semantic retrieval |
| Is this restaurant open now? | Live provider verification |
| Find dishes under $15 | Verified price filtering |
| Does this dish contain peanuts? | Official evidence verification or abstention |
| No reliable local matches | Expand to authorized live retrieval |

Avoid introducing autonomous agents for straightforward retrieval decisions.

A deterministic retrieval planner may be sufficient.

## 15. Personalization

Investigate personalization as a later-stage enhancement.

Potential signals:

- Explicit cuisine preferences.
- Saved restaurants.
- Favorite dishes.
- Feedback.
- Price preferences.
- Dietary requirements.
- Previously rejected recommendations.
- Discovery preferences.

Distinguish between:

- Required constraints.
- Temporary preferences.
- Long-term preferences.
- Inferred preferences.

Respect existing consent, account deletion, export, and privacy boundaries.

Do not prioritize personalization before establishing reliable general recommendation quality.

## 16. Performance and cost optimization

Investigate optimization opportunities based on measured bottlenecks.

Potential approaches:

- Local-first retrieval.
- Parallel independent provider requests.
- Bounded concurrency.
- Request deduplication.
- Batch embedding generation.
- Incremental ingestion.
- Database indexes.
- Connection pooling.
- Reduced language model context.
- Smaller models for classification tasks.
- Provider fallback strategies.
- Permitted caching.
- Semantic caching where appropriate.

Semantic caching must account for location, hard constraints, user context, data freshness, provider restrictions, and privacy.

A similar query does not necessarily authorize reuse of another user's recommendation.

Do not introduce Redis, message brokers, dedicated worker infrastructure, or additional hosting services without demonstrating a requirement.

## 17. Evaluation framework

Expand the existing evaluation framework before making major architectural changes.

### 17.1 Evaluation dataset

Investigate creating a geographically representative, human-labeled dataset containing:

- Exact dish searches.
- Abstract cravings.
- Multi-constraint requests.
- Price restrictions.
- Dietary restrictions.
- Ingredient exclusions.
- Geographic restrictions.
- Multilingual terminology.
- Ambiguous requests.
- Conversational refinements.
- Queries with no valid answer.
- Stale menu scenarios.
- Provider failure scenarios.

Separate development cases from held-out evaluation cases.

Avoid tuning exclusively against the final evaluation dataset.

### 17.2 Retrieval metrics

Measure:

- Precision@K.
- Recall@K.
- Mean Reciprocal Rank.
- NDCG@K.
- Candidate coverage.
- Relevant dish retrieval rate.
- Geographic validity.
- Retrieval latency.

### 17.3 Recommendation metrics

Measure:

- Recommendation Precision@3.
- Recommendation relevance.
- Required constraint satisfaction.
- Exclusion violation rate.
- Dish coherence.
- Evidence coverage.
- Unsupported factual claim rate.
- Citation validity.
- Empty-result rate.
- Appropriate abstention rate.
- Recommendation diversity.

### 17.4 Operational metrics

Measure:

- P50 latency.
- P95 latency.
- P99 latency.
- Provider calls per recommendation.
- Language model tokens per recommendation.
- Estimated cost per recommendation.
- Timeout rate.
- Provider failure rate.
- Database resource consumption.
- Embedding storage requirements.
- Ingestion success rate.
- Data freshness.

### 17.5 Evaluation methodology

Investigate whether existing tools are sufficient before introducing RAGAS or other evaluation frameworks.

Domain-specific deterministic evaluation should remain the primary mechanism for hard constraint and factual correctness testing.

LLM-based evaluation may supplement human judgments but must not be the sole authority.

### 17.6 Provisional targets

The following are exploratory targets and must be revised after baseline measurement.

| Metric | Proposed target |
|---|---|
| Retrieval Recall@20 | At least 90% |
| Recommendation Precision@3 | At least 85% |
| Hard constraint violations | Zero on controlled tests |
| Unsupported factual claims | Zero on controlled tests |
| Recommendation evidence coverage | 100% |
| Local retrieval P95 latency | Under 300 ms |
| Local-first end-to-end P95 latency | Under 3 seconds |
| External API calls | Reduction against baseline |
| Cost per recommendation | Reduction against baseline |

Do not claim these targets are achievable until supported by experimentation.

## 18. Security and privacy

Preserve all existing security boundaries.

Investigate additional risks introduced by persistent knowledge retrieval and grounded generation.

### 18.1 Retrieved-content prompt injection

Restaurant websites and menu descriptions must be treated as untrusted data.

Retrieved content must not be able to override system instructions, trigger unauthorized tools, expose secrets, or modify application behavior.

### 18.2 Data acquisition security

Investigate:

- SSRF protection.
- Redirect validation.
- DNS and network restrictions.
- Request timeouts.
- Response size limits.
- Content type validation.
- Malicious HTML.
- Unsafe file parsing.
- Ingestion resource exhaustion.

### 18.3 Database security

Preserve appropriate:

- Authentication.
- Authorization.
- Row-level security.
- Least-privilege access.
- Parameterized queries.
- Migration safety.
- Separation of public and private information.

### 18.4 User privacy

Ensure retrieval and personalization respect:

- User consent.
- Conversation retention settings.
- Location privacy.
- Account deletion.
- Data export.
- Preference clearing.
- Provider disclosure requirements.

### 18.5 Dietary and allergy information

Semantic similarity and language model inference must not be treated as verified allergy-safety information.

Where evidence is insufficient, the system must communicate uncertainty and advise users to verify requirements directly with the restaurant.

## 19. Production reliability

Investigate the following capabilities:

- Feature flags.
- Shadow retrieval.
- Controlled rollout.
- Provider circuit breakers.
- Bounded retries.
- Timeout budgets.
- Graceful degradation.
- Structured logging.
- Request tracing.
- Model and prompt versioning.
- Data ingestion monitoring.
- Embedding index monitoring.
- Database migration rollback.
- Cost and quota monitoring.
- Regression detection.

Introduce only the operational complexity justified by the deployment environment.

The existing production recommendation pipeline should remain available while experimental retrieval approaches are evaluated.

## 20. Technology constraints

Prefer extending the current stack.

| Responsibility | Initial candidate |
|---|---|
| API | Existing FastAPI |
| Frontend | Existing React and Vite |
| Database | Existing PostgreSQL |
| Vector retrieval | pgvector, if justified |
| Keyword retrieval | PostgreSQL full-text search |
| Geographic retrieval | PostgreSQL or PostGIS |
| ORM | Existing SQLAlchemy |
| Migrations | Existing Alembic |
| Authentication | Existing Supabase Auth |
| Language models | Existing provider integrations |
| Ranking | Existing deterministic ranker |
| Evaluation | Existing evaluation framework |
| Ingestion | Python jobs or scripts |

Avoid premature adoption of:

- Microservices.
- Kubernetes.
- Dedicated vector database services.
- LangChain.
- LangGraph.
- Autonomous multi-agent architectures.
- Distributed message queues.
- Additional paid hosting.
- Complex learned ranking systems.

These technologies are not prohibited, but their adoption requires a documented justification.

## 21. Architectural alternatives

Produce a comparative analysis of at least the following alternatives.

### Alternative A: Improve the existing pipeline

Retain live retrieval and deterministic recommendations while improving coverage, parsing, evaluation, and latency.

### Alternative B: Structured local-first retrieval

Expand the persistent catalog and use structured database queries and full-text search without vector embeddings.

### Alternative C: Conventional hybrid RAG

Introduce persistent dish embeddings, hybrid retrieval, reranking, context construction, and grounded generation.

### Alternative D: Adaptive hybrid architecture

Combine structured retrieval, semantic retrieval, existing deterministic ranking, and selective live verification through an adaptive retrieval planner.

For each alternative, document:

- Expected product improvements.
- Implementation complexity.
- Data requirements.
- Operational costs.
- Security implications.
- Maintenance burden.
- Hosting compatibility.
- Scalability.
- Migration risk.
- Reversibility.
- Evidence supporting the approach.

Recommend an alternative only after completing the investigation.

## 22. Preliminary development roadmap

The following roadmap is a starting hypothesis.

### Phase 0: Investigation and baseline

- Repository audit.
- Architecture reconstruction.
- Data source audit.
- Existing catalog assessment.
- Performance baseline.
- Cost baseline.
- Evaluation baseline.
- Architecture alternatives.
- Initial architecture decision records.

### Phase 1: Knowledge foundation

- Authorized source acquisition.
- Structured dish schema.
- Provenance and freshness model.
- Ingestion prototype.
- Data normalization.
- Data quality validation.
- Small verified dish corpus.

### Phase 2: Retrieval experiments

- Structured retrieval.
- Full-text retrieval.
- Geographic filtering.
- Embedding experiments.
- Vector retrieval prototype.
- Hybrid retrieval comparison.
- Integration feasibility with the existing ranker.

### Phase 3: Recommendation engine integration

- Candidate fusion.
- Hard constraint enforcement.
- Evidence verification.
- Ranking calibration.
- Grounded generation experiments.
- Citation validation.
- Deterministic fallback.
- Conversational retrieval.

### Phase 4: Production readiness

- Feature flags.
- Shadow evaluation.
- Regression testing.
- Performance optimization.
- Security review.
- Cost validation.
- Migration and rollback testing.
- Controlled rollout.

### Phase 5: Advanced capabilities

- Adaptive retrieval.
- Preference-aware ranking.
- Feedback-based improvement.
- Recommendation diversity.
- Permitted caching.
- Geographic expansion.

Do not automatically authorize every phase.

Each phase should be justified by the findings and outcomes of the preceding phase.

## 23. Implementation governance

Following approval of the final architecture, divide implementation into independently reviewable work packages.

Each work package should contain:

- Unique identifier.
- Objective.
- Problem being addressed.
- Scope.
- Explicit exclusions.
- Dependencies.
- Expected files or components.
- Architectural constraints.
- Security considerations.
- Cost implications.
- Testing requirements.
- Acceptance criteria.
- Migration requirements.
- Rollback strategy.
- Completion evidence.

Use the following status lifecycle:

```text
Proposed
    -> Authorized
    -> In Progress
    -> Implemented
    -> Verified
    -> Reviewed
    -> Complete
```

Implementation agents must not mark work complete solely because code was written or tests passed.

Technical review is required before advancing dependent work packages.

Avoid bundling unrelated architectural changes into a single implementation task.

## 24. Required investigation deliverables

Before implementation, produce the following artifacts.

### Deliverable 1: Current-state engineering audit

Document the actual architecture, code paths, existing strengths, limitations, risks, and technical debt.

Include repository file references supporting findings.

### Deliverable 2: Data feasibility report

Document existing catalog coverage, potential data sources, permission restrictions, data quality, storage requirements, and ingestion feasibility.

Identify unresolved data acquisition blockers.

### Deliverable 3: Architecture alternatives and recommendation

Compare viable approaches and recommend a target architecture.

Explain why rejected alternatives are less suitable.

### Deliverable 4: Evaluation and benchmarking plan

Define baseline measurements, evaluation datasets, retrieval experiments, quality metrics, latency measurements, cost measurements, and promotion criteria.

### Deliverable 5: Proposed technical design

Include:

- Component responsibilities.
- Data model.
- Retrieval flow.
- Ranking flow.
- RAG flow, if justified.
- Provider boundaries.
- Failure handling.
- Security considerations.
- Deployment compatibility.
- Migration strategy.
- Rollback strategy.

### Deliverable 6: Implementation roadmap

Produce a phased, dependency-aware roadmap with independently reviewable work packages.

Identify what can be completed using existing infrastructure and what requires additional approval.

### Deliverable 7: Risk register

For every significant risk, document:

- Description.
- Likelihood.
- Impact.
- Mitigation.
- Detection mechanism.
- Remaining uncertainty.

## 25. Questions requiring explicit investigation

The investigation must answer the following questions.

1. What is currently the largest limitation of CraveAI?
2. Is insufficient menu coverage more important than retrieval sophistication?
3. Can the existing catalog support a meaningful RAG prototype?
4. Which data sources can legally and reliably be persisted and embedded?
5. Would full-text search alone solve a substantial portion of the retrieval problem?
6. Do embeddings materially improve abstract craving retrieval?
7. Which embedding approach best fits the existing hosting and budget?
8. Can PostgreSQL support the expected retrieval workload?
9. Is PostGIS necessary?
10. Can the existing ranker be reused without major modifications?
11. Does grounded LLM generation improve the product enough to justify its risks and costs?
12. How should verified facts and inferred attributes be separated?
13. How should local and live retrieval interact?
14. How should stale information be detected and handled?
15. How should retrieval quality be measured independently of generation quality?
16. What existing features or infrastructure would become redundant?
17. Which proposed improvements are premature?
18. What is the smallest implementation that demonstrates meaningful product improvement?
19. What would prevent the proposed architecture from operating within existing infrastructure limits?
20. What should explicitly remain out of scope?

## 26. Definition of success

CraveAI 2.0 should not be considered successful merely because it contains a vector database or follows a conventional RAG architecture.

Success requires demonstrated improvements in one or more of the following without unacceptable regressions elsewhere:

- Relevant dish retrieval.
- Recommendation accuracy.
- Evidence quality.
- Natural-language understanding.
- Data coverage.
- Constraint satisfaction.
- User experience.
- Response latency.
- Operating costs.
- Production reliability.
- Maintainability.

Any architectural complexity introduced must be proportionate to its demonstrated benefit.

## 27. Initial authorization

You are authorized to:

- Inspect the repository.
- Read relevant documentation.
- Trace implementation paths.
- Inspect existing schemas and migrations.
- Analyze existing evaluation and testing infrastructure.
- Review existing deployment and provider constraints.
- Identify architectural problems.
- Develop technical alternatives.
- Propose experiments.
- Produce investigation documents.
- Identify additional questions requiring owner approval.

You are not authorized to:

- Rewrite the recommendation engine.
- Modify production behavior.
- Apply database migrations.
- Modify production database records.
- Introduce new production dependencies.
- Install additional infrastructure.
- Purchase services.
- Increase API spending.
- Perform unauthorized menu scraping.
- Persist restricted third-party information.
- Generate embeddings at scale.
- Deploy experimental functionality.
- Begin implementation work packages without approval.

## 28. Final instructions to the investigating engineer

Approach this initiative as a critical senior engineer rather than an implementation agent attempting to satisfy a predetermined architectural solution.

Challenge this document where appropriate.

Identify incorrect assumptions, unnecessary features, missing requirements, alternative approaches, and opportunities to simplify the design.

Do not merely restate this proposal.

Distinguish between:

- Verified findings.
- Engineering hypotheses.
- Recommendations.
- Unresolved questions.
- Decisions requiring owner approval.

Wherever possible, support findings with repository references, existing tests, reproducible measurements, and explicit architectural reasoning.

If required information is unavailable, document the limitation rather than inventing an answer.

The expected outcome of this initial assignment is a defensible technical direction and an actionable engineering roadmap, not immediate implementation.

Begin with Phase 0 only.

</details>

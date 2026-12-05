# MediConnect Backend Benchmark Report — API Response Time

Method: same machine/container/seed, sequential direct timing (30 req/endpoint, 3 warmup excluded),
patient `aarav@example.org`, `GET /hospitals`, `GET /doctors`, `GET /availability?doctor_id=1&days_ahead=7`.
Locust file (`locustfile.py`) included for concurrent check. Formula: `((Before-After)/Before)*100`.

## Measured values (n=30 per endpoint, 3 warmup excluded)

| Endpoint | Before avg (ms) | After avg (ms) | Avg reduction % | Before P95 (ms) | After P95 (ms) | P95 reduction % |
|---|---|---|---|---|---|---|
| GET /hospitals | 30.61 | 9.75 | 68.15% | 53.99 | 12.99 | 75.94% |
| GET /doctors | 59.74 | 11.65 | 80.50% | 105.54 | 18.14 | 82.81% |
| GET /availability | 509.87 | 13.77 | 97.30% | 598.15 | 18.38 | 96.93% |

Overall mean across 3 endpoints: before 200.07 ms → after 11.72 ms = 94.14% reduction.

### Full latency detail (all 5 stats)

**Before:**

| Endpoint | n | avg (ms) | p50 (ms) | p95 (ms) | min (ms) | max (ms) |
|---|---|---|---|---|---|---|
| GET /hospitals | 30 | 30.61 | 27.92 | 53.99 | 22.03 | 63.15 |
| GET /doctors | 30 | 59.74 | 53.65 | 105.54 | 40.94 | 127.26 |
| GET /availability | 30 | 509.87 | 503.93 | 598.15 | 446.03 | 656.12 |

**After:**

| Endpoint | n | avg (ms) | p50 (ms) | p95 (ms) | min (ms) | max (ms) |
|---|---|---|---|---|---|---|
| GET /hospitals | 30 | 9.75 | 8.81 | 12.99 | 7.43 | 26.89 |
| GET /doctors | 30 | 11.65 | 10.51 | 18.14 | 8.45 | 18.50 |
| GET /availability | 30 | 13.77 | 13.46 | 18.38 | 10.71 | 22.21 |

Raw files: `before.json` (baseline, pre-optimization), `after.json` (post-optimization).

Concurrent sanity (Locust, 10 users / 60s, after): 0 failures, avg hospitals ~28ms / doctors ~30ms / availability ~39ms.

## What was changed (business logic preserved)

1. `app/api/v1/hospitals.py:list_h` — batched `doctor_count` + review `count/avg` via 2× `GROUP BY` (was 2N queries). Same filters/tenant checks, same response shape.
2. `app/api/v1/doctors.py:list_d` — batched `Specialty`/`Hospital` via `WHERE id IN (...)` + 1× review `GROUP BY` (was 3N queries).
3. `app/scheduling/engine.py:compute_slots_range()` (new) + `app/api/v1/scheduling.py:availability` uses it — preloads doctor/calendars/rules/blocks/leaves/appointments once per range call, in-memory overlap + hours check replicating `is_slot_free` truth-table. Old `compute_slots/is_slot_free/validate_slot` untouched for booking/tests.
4. `app/db/session.py` — pool `pool_size=20, max_overflow=10, pool_timeout=30, pool_recycle=1800` (was defaults 5/10).
5. Postgres — `CREATE INDEX IF NOT EXISTS`: `appointments(doctor_id,status,starts_at)`, `leaves(doctor_id,starts_at,ends_at)`, `blocked_slots(calendar_id,starts_at,ends_at)`, `availability_rules(calendar_id,weekday)`, `reviews(doctor_id,status)`, `reviews(hospital_id,status)`, `doctors(hospital_id,status)`.
6. Incidental: reverted accidental corruption in `app/ai_assistant/graph/graph.py` (`...response")route_after_router` → `...response")`) back to HEAD; no AI logic changed.

Not changed: slot truth-table, `VALID_TRANSITIONS`, `tenant_hospital_id`/`scope_check`, auth, response schemas.

## AI layer latency (complete LangGraph execution, measured 2026-12-03)

Method: `POST /api/v1/ai/chat` as `aarav@example.org`, 2 repeats/prompt, 125s timeout,
wall-clock via `measure_ai.py`. Raw: `ai_after.json` (Muse disabled) + `ai_muse.json` (Muse enabled).
Same backend code + seed for both; only `.env MUSE_SPARK_ENABLED` flipped + backend restarted.

| Prompt | n | ok | avg e2e (ms) | min (ms) | max (ms) | powered_by | trace (last run) |
|---|---|---|---|---|---|---|---|
| greeting ("Hi, I need help finding a doctor.") | 2 | 2 | 30255.4 | 29249.0 | 31261.8 | mercury-2.5 | conversation→context→classify→safety→scope→clarification→tool_router⇄result (2x search_doctors)→response→memory |
| discovery ("shoulder pain this week") | 2 | 2 | 29061.1 | 28478.7 | 29643.5 | mercury-2.5 | ...→clarification:date_hint→response→memory (no tool, asked missing date_hint) |
| availability ("slots for doctor 1") | 2 | 2 | 24493.7 | 22958.0 | 26029.3 | mercury-2.5 | ...→clarification:doctor_id(,date_iso)→response→memory (no tool, asked missing fields) |

Breakdown (from DB for the same conversations):
- MCP tool execution (`capability_executions.latency_ms`): 34 ms, 40 ms per `search_doctors` call.
- Tool message rows (`ai_messages role=tool`): 38 ms, 61 ms.
- Response LLM generation (`ai_messages role=assistant latency_ms`): 4608 ms (conv 82), 5528 ms (conv 84), 7705 ms (conv 80).
- Remainder of the 23–31 s e2e = sequential LLM calls: `classify_with_safety` (quality) + `clarification` (speed) + `tool_router` (quality, when routed) + `build_ui_llm` (speed, now parallel with reply) + `_llm_options` (speed) + `memory` gate + (when important) `rewrite_summary + extract_entities` in parallel. Powered_by shows Mercury fallback served all turns (Muse primary not used).

Bottleneck: LLM network time dominates (~99%); MCP/DB is ~0.1–0.2 s total after backend optimization.

### Muse-enabled vs Mercury-only (same prompts, n=2 each, `((Muse-Mercury)/Mercury)*100`)

| Prompt | Mercury-only avg (Muse disabled) | Muse-enabled avg | Delta |
|---|---|---|---|
| greeting | 30255.4 ms (powered_by mercury-2.5) | 39754.7 ms (powered_by muse-spark-1.3-contributor) | +31.4% slower |
| discovery | 29061.1 ms (mercury-2.5) | 40627.6 ms (muse-spark-1.3-contributor) | +39.8% slower |
| availability | 24493.7 ms (mercury-2.5) | 39493.7 ms (muse-spark-1.3-contributor) | +61.2% slower |

Raw: `ai_muse.json`. Quality-tier calls (classify/router/main reply) used Muse when enabled;
speed-tier calls (clarification/UI/audit/memory) stay Mercury by design. Conclusion on this
snapshot: Mercury fallback is faster than Muse primary for these prompts (high run-to-run
variance: e.g. greeting 51723 ms vs 27786 ms on Muse) — keep Muse for quality, Mercury for
latency-sensitive speed calls, as currently coded.

### Optimization round (memory-bg + parallel UI/reply/options + router-repeat + clarify trim)

Changes (all LLM-first, safety preserved):
- `graph.py`: `response→END`; memory runs as background task in `assistant.py` with fresh session (`memory:background` in trace, no longer awaited).
- `response.py`: UI-LLM + main reply + options-LLM gathered concurrently; main reply capped `max_tokens=1200`, hints `3500→2000`.
- `tool_router.py`: repeat guard extended — same single tool already in `step_outputs` now returns `router:repeat` instead of re-executing (greeting trace proves 1 tool call vs 2 before).
- `clarification.py`: prompt trimmed (cls 500/tx 400/user 400/catalog 2500), `max_tokens 1000→400`.
- `orchestration.py:build_ui_llm`: heavy-field strip, payload `3000→2000`, `max_tokens 1200→800`, 12s cap (kept).

Re-measured fresh build (`ai_opt.json`, Muse enabled, n=2):
| Prompt | Mercury baseline | Muse baseline | Optimized | vs Mercury | vs Muse |
|---|---|---|---|---|---|
| greeting | 30255.4 | 39754.7 | 49071.3 (gpt-oss fallback) | +62.2% | +23.4% |
| discovery | 29061.1 | 40627.6 | 25058.1 | -13.8% | -38.3% |
| availability | 24493.7 | 39493.7 | 33824.2 (49.2s + 18.4s runs) | +38.1% | -14.4% |

Target ~15s NOT met. Honest read: structural savings are real (`memory:background`, `router:repeat`, parallel overlap confirmed in traces) but LLM run-to-run variance (18s–61s across identical prompts/providers) dominates — provider latency, not code path, is the floor. Reaching ~15s avg would require cutting quality LLM calls (Mercury-only for router/reply, skip clarification, deterministic greeting fast-path) or provider-side change, all with quality tradeoffs — not done here per your no-deterministic constraint.

## How to reproduce

```bash
docker compose up --build -d
python3 backend/benchmark/measure_direct.py --base http://localhost:8002 --n 30 --out after.json
locust -f backend/benchmark/locustfile.py --host http://localhost:8002 --users 10 --spawn-rate 2 --run-time 60s --headless
docker compose run --rm backend pytest -q   # 96 passed, 1 pre-existing failure (test_catalog_has_34_tools: expects 34, registry has 32)
```

## Bottlenecks removed / remaining

- Removed: per-slot DB storm in availability (dominant), N+1 review/lookup fan-out, pool queueing.
- Remaining (not optimized): `GET /doctors/{id}` still calls `compute_slots` per-day loop; `GET /reviews` `_serialize` still N+1; `ilike %tok%` can't use btree (needs `pg_trgm` later).

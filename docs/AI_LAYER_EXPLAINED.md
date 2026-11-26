# AI Layer — Detailed Explanation

> Location: `backend/app/ai_assistant/` + entry API `backend/app/api/v1/ai.py`
> Stack: **LangGraph** (`StateGraph`) for the graph, **LangChain `ChatOpenAI`** for all LLM calls, **Postgres / in-memory checkpointer** for thread state, **MCP registry** for tools.
> This file explains: the graph first, then each node — its **purpose**, **what we do in it**, **how we do it** (LLM vs rule vs DB), and the approach details.

---

## 1. Big picture — what the AI layer is

The AI layer is a **stateful, tool-using conversational agent** for the MediConnect healthcare platform. It does NOT answer from LLM knowledge. It:

1. Understands the user message (intent + safety).
2. Plans which backend capability to call (search doctors, check slots, book, cancel, questionnaires, etc.).
3. Executes tools against the real database via the MCP registry (never raw SQL from the LLM).
4. Replies in the user's language, grounded only in verified tool output.
5. Remembers conversation summary + transactional entities across turns.

**Golden rules:**
- **Never diagnose / prescribe / change medication** → deny or escalate.
- **Never invent doctors, slots, IDs, booking confirmations** → only claim what a tool returned with `verified=true` / proven status.
- **Fail-closed:** if all LLMs are down → raise `AINotAvailable` → API returns `503 ai_unavailable`. Never fabricate a reply.

---

## 2. LLM setup — the "brain" all nodes share

File: `backend/app/ai_assistant/services/llm.py`

| Concept | Details |
|---|---|
| Primary model | `MUSE_SPARK_MODEL` (Muse Spark 1.3), OpenAI-compatible via `base_url + api_key` from env |
| Fallback 1 | `INCEPTION_MODEL` (Mercury), used for speed chores first |
| Fallback 2 | `GROQ_MODEL` (gpt-oss-120b on Groq) |
| Client | `langchain_openai.ChatOpenAI`, cached per `(provider, model, base_url, timeout, max_tokens, key-suffix)` |
| Settings | `temperature=0.4`, `timeout=LLM_TIMEOUT_S`, per-call `max_tokens` cap |
| Tiers | `tier="quality"` → try Muse → Mercury → gpt-oss. `tier="speed"` → Mercury → gpt-oss (skips Muse to save cost/latency) |
| Return | `LLMResult{content, powered_by, latency_ms}` — `powered_by` records which model actually answered |
| Failure | All providers fail / no keys / empty reply → raise `AINotAvailable` |

Helper wrappers (so nodes don't build prompts by hand):

- `classify(text, history)` — single intent JSON (`CLASSIFY_SYSTEM`, quality, ~1000 tokens).
- `classify_with_safety(text, history)` — merged intent + safety verdict in ONE call (`UNDERSTAND_SYSTEM`, quality, ~1200 tokens). Raises `ValueError` if JSON has no intent.
- `importance_gate(summary, new_texts)` — `{important: bool}` (`GATE_SYSTEM`, speed, 600 tokens). Returns `False` on parse error; raises only on `AINotAvailable`.
- `rewrite_summary(old, new_turns)` — ≤150-word summary (`SUMMARIZE_SYSTEM`, speed, 800 tokens).
- `extract_entities(turns, prior)` — merge entity JSON (`ENTITY_SYSTEM`, speed, 800 tokens). Degrades to `{}` on non-AI errors.
- Raw `generate(messages, system, max_tokens, tier)` — used by safety, router, clarification, response, UI-builder, options nodes.

JSON parsing is defensive everywhere: `json.loads` → else extract first `{...}` substring → else `{}`.

---

## 3. State — what flows between nodes

File: `backend/app/ai_assistant/state/state.py` → `AssistantState(TypedDict, total=False)`, ~37 fields. The graph schema; every node reads a slice and returns a partial update. DB tables `ai_conversations / ai_messages / ai_contexts` are source of truth; `_runtime` is never persisted and never sent to the LLM.

| Group | Fields | Who writes / reads |
|---|---|---|
| Identity / flow | `conversation_id, user_id, channel, messages[{role,content}], history_text, conversation_summary` | `conversation` writes; everyone reads |
| Understanding | `intent, classification{...}, safety{verdict,reason_category}, context_refs{conversational,transactional,user_ctx,workflow_state,prefs}, scope_hint` | `classification, safety, context, scope` |
| Clarification | `pending_clarification_fields[]` | `clarification` |
| Planning / execution | `selected_tool, tool_args, plan_steps[{id,tool,args,depends_on}], plan_batch[], completed_step_ids[], approved_step_ids[], pending_approval{tool,args,step_id,reason,remaining_plan}, pending_confirmation{tool,args,idempotency_key}, missing_tool{wanted,reason,alternatives}, tool_result{ok,code,error,data}, tool_status, tool_call_id, step_outputs[{tool,data,step_id}], last_tool, last_args, hop_count, chain_hint` | `tool_router`, `tool_result` |
| Terminal | `transfer{escalated,queue,summary}, reply, trace[], data{card/ui/options}, powered_by` | `human_transfer, response` |
| Ephemeral | `_runtime{db,user,text,conversation,corr,max_hops,window}, _safety_prefetched` | `services/assistant.py` injects; never to LLM |

`trace: list[str]` is the observability log, e.g. `classify:book_appointment/clinical?`, `safety:allow/ok`, `router:create_appointment`, `result:create_appointment/ok/success[hop=1]`.

---

## 4. Graph — nodes and edges first

File: `backend/app/ai_assistant/graph/graph.py` → `build_graph(checkpointer)` + `get_graph()` singleton. **No business logic here — only wiring.**

```
entry: conversation -> context -> classify -> safety_check -+-> human_transfer -> response -> memory -> END
                                                allow | | deny(other)          ^          |
                                                 scope| v                     |          v
                                                 clarification -> tool_router ⇄ result
                                                 (missing)   (no tool)———^    |
                                                    |________response <--------/
```

### 4.1 Node registration (11 nodes)

```python
g.add_node("conversation", conversation.run)
g.add_node("context", context.run)
g.add_node("classify", classification.run)
g.add_node("safety_check", safety.run)
g.add_node("scope", scope.run)
g.add_node("clarification", clarification.run)
g.add_node("tool_router", tool_router.run)
g.add_node("result", tool_result.run)
g.add_node("human_transfer", human_transfer.run)
g.add_node("response", response.run)
g.add_node("memory", memory.run)
```

### 4.2 Edges

**Linear (always):**

| From → To | Meaning |
|---|---|
| `conversation → context` | persist user turn + hydrate window, then load durable context |
| `context → classify` | then understand intent |
| `classify → safety_check` | then verdict |
| `human_transfer → response` | escalation always still gets a user reply |
| `response → memory` | reply is persisted before memory update; reply never waits on nothing after memory |
| `memory → END` | |

**Conditional (router functions):**

| Node | Router function | Mapping | Meaning |
|---|---|---|---|
| `safety_check` | `safety.route_after_safety` | `escalate→human_transfer`, `deny→response`, `allow→scope` | emergency/human-request goes to transfer; clinical denial answers directly; else continue |
| `scope` | `scope.route_after_scope` | `scope_hint?→response : →clarification` | unrelated/unsupported ends with redirect hint |
| `clarification` | `clarification.route_after_clarification` | `pending_fields?→response : greeting?→response : →tool_router` | missing info → ask; greeting → answer; else plan tools |
| `tool_router` | `tool_router.route_after_router` | `pending_approval?→response : selected_tool?→result : →response` | approval needed → ask; planned → execute; nothing plannable → answer |
| `result` | `tool_result.route_after_result` | `approval_pending/tool failed?→response : remaining plan + hops left?→tool_router : chain_hint + hops left?→tool_router : →response` | multi-step loop bounded by `LLM_MAX_HOPS` |

The `tool_router ⇄ result` loop is how multi-step plans (e.g. `search_doctors → check_availability → create_appointment`) and chained follow-ups execute without another LLM plan call when steps are already queued.

Entry: `services/assistant.py:run_turn` builds `{channel, _runtime:{db,user,text,conversation,corr,max_hops,window}}` and calls `graph.ainvoke(state, config={thread_id: conv-<id>})` with a Postgres (or in-memory fallback) checkpointer — see §10.

---

## 5. Nodes — one by one

Each section follows the same format: **Purpose → What we do → How (approach: LLM / rule / DB) → Inputs → Outputs → Next**.

### 5.1 `conversation` — persist turn, hydrate window

File: `nodes/conversation.py`. **Approach: DB only, no LLM.**

- **Purpose:** Durable thread + short-term memory window for all downstream nodes.
- **What we do:** (a) create `AIConversation + AIContext + AIMessage(user)` in one transaction if first turn, else append `AIMessage(user, text[:4000])`; (b) load last `AI_SHORT_WINDOW` messages (query `window*3`, reverse, trim); map `role==tool` rows to `{role:system, content:"[tool:name] ..."}` because OpenAI APIs require `tool_call_id` which rows lack; (c) load `AIContext.conversational.summary`.
- **How:** Pure SQLAlchemy. Rollback + raise on error (avoids orphan conversation on legacy `integration_state` NOT NULL issues).
- **Inputs:** `_runtime{db,user,text,conversation,corr}`. **Outputs:** `conversation_id, user_id, messages[], history_text ("role: content[:500]" joined), conversation_summary, hop_count=0, trace+=conversation:<id>`.

### 5.2 `context` — load durable slices

File: `nodes/context.py`. **Approach: DB only, no LLM.**

- **Purpose:** Give downstream nodes memory without dumping full records.
- **What we do:** Load `AIContext` row for conversation → `json.loads` each of `conversational / transactional / user_ctx / workflow_state` (try/except → `{}`); load `UserContextPref` for user → `prefs`.
- **How:** Two small queries, never bulk records.
- **Inputs:** `_runtime{db,user}, conversation_id`. **Outputs:** `context_refs{...}, trace+=context:loaded`. Consumers: clarification (transactional entities), router (entities + prefs), response, memory.

### 5.3 `classification` — intent (+ safety verdict), fail-closed

File: `nodes/classification.py`. **Approach: LLM (1 merged call, fallback to 1+1).**

- **Purpose:** Single source of `intent` + `classification` + prefetched `safety` verdict.
- **What we do:** Take last user text + prior 4 turns (`role: content[:300]`) + summary (`history[:2000]`). Try `llm.classify_with_safety(text, history)` (`UNDERSTAND_SYSTEM`, quality tier → Muse first). On success unpack `classification{intent,category,specialty,doctor_name,hospital_name,date_text,date_iso,days,time_window,language,timezone,urgency,dates,safety_flag,repaired_*}` + `safety{verdict,reason}` and set `_safety_prefetched=True`. On generic exception fall through to `llm.classify(text, history)` (safety node then does its own verdict call).
- **How / approach:** LLM-only, no keyword lists. `AINotAvailable` is re-raised (→ 503, never fabricate). `ValueError` (no intent in JSON) also falls through to the single classifier.
- **Inputs:** `messages, conversation_summary`. **Outputs:** `intent, classification, safety, powered_by, trace+=classify:<intent>/<category>, _safety_prefetched`.

### 5.4 `safety_check` — allow / deny / escalate, LLM-driven

File: `nodes/safety.py`. **Approach: LLM verdict; code only routes.**

- **Purpose:** Medical-safety gate. No regex/keyword lists — code persists and routes, never overrides wording.
- **What we do (`run`):** If `_safety_prefetched` and valid `verdict ∈ {allow,deny,escalate}` → reuse, `trace+=safety:<verdict>/<reason>`. Else call `llm.generate(user_text[:2000], system=SAFETY_SYSTEM, max_tokens=800, tier=quality)`; robust parse (`json.loads` → brace-extract → `{}`), default `allow/ok`.
- **Prompt logic (`SAFETY_SYSTEM`):** `deny` = diagnosis / prescription / treatment / medication-change / clinical assessment; `allow` = admin (scheduling, availability, reminders, questionnaires, records); `escalate` = emergency or human explicitly requested, any language.
- **Routing (`route_after_safety`):** `escalate → human_transfer`; `deny + reason==urgent → human_transfer` else `deny → response`; `allow → scope` (missing verdict defaults to `deny → response`, fail-closed).
- **Inputs:** `messages, _safety_prefetched, safety`. **Outputs:** `safety{verdict,reason_category}, trace`.

### 5.5 `scope` — unrelated / unsupported ends here

File: `nodes/scope.py`. **Approach: rule on `classification.category`, no LLM.**

- **Purpose:** Stop off-topic or unsupported requests early with a hint the response node words.
- **What we do (`run`):** `category = classification.category`; if `unrelated | unsupported` → `scope_hint=category` else `""`; `trace+=scope:...`.
- **Routing:** `scope_hint ? response : clarification`.
- **Inputs:** `classification.category`. **Outputs:** `scope_hint, trace`.

### 5.6 `clarification` — LLM missing-field detection

File: `nodes/clarification.py`. **Approach: LLM detection + one thin deterministic doctor lookup. No slot tables / regex.**

- **Purpose:** Decide if we must ask the user ONE short question before planning tools.
- **What we do (`run`):** If `intent==greeting` → skip LLM, `pending_clarification_fields=[]`. Else: load `classification + context_refs.transactional`; enrich: if a doctor name is known (`cls.doctor_name or tx.doctor_name`) but no `tx.doctor_id`, run `_resolve_doctor_by_name` (query active doctors, token-containment score, language-agnostic) and merge `doctor_id/name` into transactional refs. Build prompt `Intent + Classification[:1000] + Transactional[:800] + Last user[:800] + tool catalog (orch.build_catalog())`; call `llm.generate(prompt, system=CLARIFY_SYSTEM, max_tokens=1000, tier=speed)` → parse `{missing[], question}` → filter runtime-only keys `{patient_id,conversation_id,user_id,idempotency_key}` (never ask these).
- **Prompt logic (`CLARIFY_SYSTEM`):** greeting/lookup/questionnaire/admin need nothing unless schema requires; booking needs doctor-or-specialty + time hint; slot follow-up with known doctor needs nothing; reschedule/cancel need appointment ref.
- **Routing:** `pending_fields? → response (asks question) : greeting? → response : → tool_router`.
- **Inputs:** `intent, classification, context_refs, messages`. **Outputs:** `pending_clarification_fields[], context_refs?, trace+=clarification:missing,...|complete`.

### 5.7 `tool_router` — generic LLM planner, code validates

File: `nodes/tool_router.py`. **Approach: LLM proposes `plan[]`; Python validates + resolves + enforces policy. No hardcoded tool names/branches.**

- **Purpose:** Turn understanding + context into an executable, authorized tool plan.
- **What we do (`run`):** (1) If `plan_steps` has pending multi-step work: compute `orch.ready_steps(pending, completed)` (deps satisfied) → `_dispatch` with NO new LLM call. (2) Else build planner prompt: `Intent + Classification[:1000] + Summary[:800] + Context[:1500] + Entities[:600] + Normalized date + Candidates[:1200] + Pending approval + History[-2000:] + Chain` and call `llm.generate(prompt, system=ROUTER_SYSTEM(catalog injected), max_tokens=1500, tier=quality)`. Parse `plan[{id,tool,args,depends_on}]` (or single `{tool,args}`). (3) `orch.validate_plan` (known tool, unique IDs, `depends_on` exist, no self-loop/cycle). (4) Repeat guard: same single tool as `last_tool` with no new `step_outputs` → fail `already called this turn`. (5) Carry approval: planner re-emitted step with `approved:true` → mark approved. (6) `_dispatch`: for each ready step → `orch.resolve_args` (explicit > `$prev/$step` refs > transactional > history candidates > runtime identity > verified slots; hospital/doctor disambiguation via `guards` with hospital scope; never spoof LLM `patient_id` — patient role resolves from JWT) → `adapter.validate` (schema) → check `needs_approval` (→ pend) and `parallel_safe` (exclusive runs alone, rest deferred). Emit `selected_tool + tool_args + plan_batch + pending_confirmation{idempotency_key=uuid4}`.
- **Prompt logic (`ROUTER_SYSTEM`):** direct / compose / unavailable; `$prev` / `$step_<id>` refs; candidate-ID mapping; per-request hospital scope; normalized ISO date; approval re-emit; typo-repair preference; exact slot refs; omit runtime IDs.
- **Routing:** `pending_approval? → response : selected_tool? → result : → response`. `_fail` sets `missing_tool{wanted,reason,alternatives}` for the response node to word.
- **Inputs:** `intent, classification, summary, context_refs, history_text, chain_hint, plan_steps, completed/approved ids, pending_approval`. **Outputs:** `selected_tool, tool_args, plan_steps, plan_batch, missing_tool, plan_active, pending_confirmation, pending_approval?, trace`.

### 5.8 `result` — generic executor + evaluator

File: `nodes/tool_result.py`. **Approach: deterministic execution + policy; no LLM, no tool names.**

- **Purpose:** Execute what the router selected, persist results, decide: more plan → router, actionable + hops left → router (chain), else response.
- **What we do (`run`):** If no `selected_tool` → `skipped`. Approval gate: `pending_approval.tool==tool` and step not approved → `approval_pending`, hop unchanged. Build batch = selected + `plan_batch` filtered by `parallel_safe` + approved-only; execute via `adapter.call → mcp_client.invoke → registry.invoke` (timeout `orch.timeout_for`, default 25s; `find_next_available` 30s) with `asyncio.gather` when parallel. Persist each as `AIMessage(role=tool, content=json(data)[:4000], tool_name, tool_call_id, latency)`. On `ok`: append `step_outputs{tool,data,step_id}`, `completed_step_ids`, keep last `AI_STEP_KEEP(4)`. Compute `hops+1`, `outcome=outcomes.derive_outcome(...)`, `trace+=result:<tool>/<status>/<outcome>[hop=N]`. Chain only if `ok and outcome==success and hops<max_hops and no remaining plan and has_actionable_data` → `chain_hint="after <tool>: continue..."`, clear `selected_tool`.
- **Routing:** `approval_pending / status!=ok → response; remaining plan + hops<MAX → tool_router; chain_hint + hops<MAX → tool_router; else → response`.
- **Inputs:** `selected_tool, tool_args, plan_batch, pending_confirmation/approval, plan_steps, completed ids, hop_count`. **Outputs:** `tool_result, tool_status, hop_count, last_tool/args, step_outputs, completed_ids, chain_hint, trace` + DB `AIMessage(role=tool)`.

### 5.9 `human_transfer` — escalate with context

File: `nodes/human_transfer.py`. **Approach: deterministic MCP call, no LLM, never counsels.**

- **Purpose:** Create a tracked care-team request for emergencies / human-requested / urgent-denied turns.
- **What we do:** `summary = "Escalation(<reason>): intent=... classification=..."`; `adapter.call(transfer_to_human, {summary[:2000], reason})` → `transfer={escalated:True, queue:care_team, summary, ...data}`; `trace+=transfer:care_team`.
- **Inputs:** `safety, intent, classification`. **Outputs:** `transfer`. Always → `response` (which cites the reference number, never "live agent / handoff / callback").

### 5.10 `response` — LLM reply + LLM card UI, code enforces truth

File: `nodes/response.py` (~640 lines, largest). **Approach: LLM words everything; Python enforces invariants.**

- **Purpose:** One patient-facing reply in the user's language + optional card/options UI, grounded only in verified facts.
- **What we do (`run`):**
  1. Identity-missing guard: `missing_tool.reason` contains `Patient identity missing` → deterministic reply about logged-in account, persist, return (no LLM).
  2. Build card BEFORE reply: `card_tool = selected_tool or last_tool`; find list payload (current data else last step outputs); `orch.build_ui_llm(tool, data, language)` (UI designer LLM, speed) → `validate_ui` (**every id/date in button text must exist in verified output**; drop invalid actions) → `trace_ui=ui:llm|fallback`; `_card()` (paginated `AI_CARD_PAGE10` + `Book <slot>` for `starts_at` items) else deterministic fallback.
  3. Build `hints{safety,intent,classification,language,scope,clarify_fields,tool,status,outcome,code,error,data[:1500],prior_steps,missing_tool,transfer,summary,card}`; call `llm.generate(last3 history, system=ADMIN_SYSTEM + RESPONSE_SYSTEM(hints[:3500]), tier=quality, uncapped)`.
  4. Proof: `tool_ok`, `booking_proven = is_proven_result(tool,data) and outcome==success` (verified flag OR appointment `id` + success status; bare search listings never count), `has_data`. Simple turns (no tool/missing/clarify/scope + allow) skip audit unless they claim success.
  5. Audit: `_needs_rewrite` (deterministic fail signals + LLM audit `JSON {rewrite}`) → optional rewrite call (`ADMIN_SYSTEM`, speed: ground facts, card→ONE line, no invent) → `sanitize_reply` (strip fences/tool names/`*_id:val`, humanize `Missing required args`, fallback `Done — reference #id` / `I couldn't complete...`) → if `violations` (false-success / false-booking via `_claims_success` regex + `is_proven_result`) → safe fallback.
  6. Persist `AIMessage(assistant, reply)` (+ `data_json[:8000]` on last assistant row); `options = _llm_options(card)` (≤4 tappable, speed LLM; fallback doctors/appointments) else sync compat; `data={ui?,card+items?,options?}`.
- **Prompts:** `ADMIN_SYSTEM` (global admin assistant, user's language, verified-output only, ISO dates + timezone) + `RESPONSE_SYSTEM` (grounding, `tool_outcome==success` = only proof, partial/pending/empty/missing/unsupported handling, slot wording, unrelated→redirect, clinical→refuse, emergency→local services, escalation→tracked request + ref, repaired spelling→`Did you mean?`, `SLOT_TAKEN→alternatives` etc., never ask `patient_id`).
- **Inputs:** all state + DB. **Outputs:** `reply, powered_by, data{card,ui,options}, trace+=response:<model>+<ui-trace>`.

### 5.11 `memory` — LLM importance gate, concurrent rewrite

File: `nodes/memory.py`. **Approach: 1 gate LLM + (on important) 2 concurrent LLMs; stays on critical path (reply waits).**

- **Purpose:** Update long-term summary + transactional entities only when the turn mattered.
- **What we do (`run`):** (1) Deterministic skip: no summary + ≤2 messages + greeting → `trace+=memory:skip`, return (saves a call). (2) `important = llm.importance_gate(summary, last3)` (`GATE_SYSTEM`, speed: important = new intent/entity change/decision/verified booking/cancel/reschedule/new dates/doctor change/safety/pending confirmation; NOT greetings/thanks/repeats). Raise propagates (fail-closed). If not important → return. (3) Load last 3 `AIMessage` + `AIContext.transactional` as `prior_tx`. (4) `asyncio.gather(rewrite_summary(old, turns), extract_entities(turns, prior_tx))` — `SUMMARIZE_SYSTEM` (≤150 words, keep intents/entities/decisions/outcomes/pending/safety, minimize PHI, no diagnoses) + `ENTITY_SYSTEM` (`{doctor_id,doctor_name,hospital_id,hospital_name,specialty,date_iso,days,time_window,language,timezone}`, merge non-empty, copy IDs from tool rows, never invent). (5) `new_summary[:1200]` + merged transactional persisted together (`db.commit()`).
- **Inputs:** `messages, intent, conversation_summary, _runtime, conversation_id`. **Outputs:** `conversation_summary, context_refs.transactional?, trace+=memory:important|skip` + DB `AIContext` writes.

---

## 6. Orchestration helpers (no tool names — all from registry at runtime)

File: `backend/app/ai_assistant/orchestration.py` (~770 lines). Used by router / result / response / clarification.

- `build_catalog()` — `registry.tool_names + describe_catalog` (`- name: desc [required: ...]`) for planner + clarification prompts.
- `validate_plan(plan)` — list of `{id,tool,args,depends_on}`; known tool, unique IDs (`step_i` default), deps exist, no self-loop, DFS cycle check → `(steps, error{wanted,reason})`.
- `ready_steps(plan, completed)` — steps whose deps ⊆ completed (drives the `router ⇄ result` loop).
- `resolve_args(tool, raw, state, entities)` — precedence explicit > `$prev/$step` refs (`_lookup_ref`) > transactional > history candidates (`collect_candidates`, last `AI_CANDIDATE_KEEP12` tool messages, `id→<list>-1_id` alias) > runtime identity (`patient_id` from JWT for patient role; `Patient identity missing` error, never spoof LLM id; `conversation_id` inject) > verified slots (`_find_verified_slot` honoring `time_range`, else `registry.pick_verified_slot`). Aliases `date←date_iso/days/day_part←time_window/time_range/q←names`; hospital/doctor disambiguation via `guards` with hospital scope; int coercion; required check → `Missing required arguments:...`.
- `policy_for / timeout_for / needs_approval` — from `registry.get_policy` (e.g. `create/reschedule parallel_safe=False retryable=False`, `cancel approval=True`, `find_next_available timeout=30`).
- `has_actionable_data / is_proven_result / _PROVEN_STATUSES{confirmed,rescheduled,cancelled,...}` — verified flag OR appointment id + success status = proof; bare IDs / listings never count.
- Cards/UI: `build_card` (first list payload → page `AI_CARD_PAGE10` + `actions_for_item` (required ⊆ have, skip appointment-scoped unless `appointment_id`) + `Book <slot>`), `build_ui_llm` (`UI_SCHEMA_SYSTEM` with `__PAGE__/__DATA__`, speed, fence-strip), `validate_ui` (shape + caps + every `#digits` / 3+digit / ISO date in actions must exist in verified set), `sanitize_card_item`, `collect_known_values`.

---

## 7. MCP tools — what the LLM is allowed to touch

Files: `mcp/registry.py` (31 capabilities + schemas + policies + audit), `mcp/adapter.py` (validate + route), `mcp/client.py` (timeout + `tool_call_id`), `mcp/outcomes.py` (generic `success|failed|partial|empty|missing|unsupported|pending|unverified`).

- AI never touches DB directly — every invoke writes `CapabilityExecution{conv,capability,status,input[:4000],output[:4000],error,user,idempotency,corr,latency}`.
- Capabilities include: `search_hospitals/doctors, get_doctor/hospital_details, check_availability, find_next_available, lookup_patient, get/create/reschedule/cancel_appointment, list_my_appointments, get_appointment_details, get/list/submit_questionnaire, send_notification, get_notifications, start_workflow, get_context, update_preferences, transfer_to_human, get_reviews, submit_review, get_hospital_info, list_specialties/departments/appointment_types, get_my_profile/update_my_profile/get_my_dashboard`.
- `adapter.validate` → `missing / unsupported / invalid` without calling; `client.invoke` normalizes `denied / pending(timed out — nothing confirmed) / invalid / failed`.
- `outcomes.derive_outcome` maps `{code,error,ok} + data` → outcome used by `result` (chain?) and `response` (proof?).

---

## 8. Runner + checkpointer + API

- `services/assistant.py:run_turn(db, *, user, conversation_id?, text, channel, corr)` — loads + permission-checks `AIConversation` (`ValueError`→400, `PermissionError`→403 patient-owner / hospital cross-tenant), injects `_runtime{db,user,text,conversation,corr,max_hops=LLM_MAX_HOPS,window=AI_SHORT_WINDOW}`, `graph.ainvoke(state, {thread_id: conv-<id|new>})`, post-guard (`_claims_success(reply) and not tool_result.ok` → sanitize). `AINotAvailable` propagates.
- `checkpointer.py` — `PostgresSaver` when `USE_POSTGRES_CHECKPOINTER=true` (from `DATABASE_URL`), else `MemorySaver`; cached per type in `assistant._GRAPH_BY_CHECKPOINTER`.
- `api/v1/ai.py` — `POST /ai/chat{conversation_id?,message,channel}` (roles patient/doctor/hospital_admin/platform_admin; 400 empty; 503 on `AINotAvailable`; 500 rollback otherwise) → returns `{reply,conversation_id,correlation_id,trace,data,powered_by}`; `GET /ai/conversations`, `GET /ai/conversations/{id}/messages`, `DELETE` (close), `POST /ai/stt` (Groq Whisper `whisper-large-v3-turbo`, 10 MB cap, never logs audio — PHI), `GET /ai/voice-config`.

---

## 9. End-to-end example — "Book dentist tomorrow morning"

1. `conversation`: persist user msg, hydrate window (first turn → create conv/ctx).
2. `context`: load `{}` refs (new thread).
3. `classify`: `classify_with_safety` → `intent=book_appointment, category=booking, specialty=dentist, date_iso=<tomorrow>, time_window=morning, safety=allow`.
4. `safety_check`: prefetched `allow` → `scope`.
5. `scope`: category `booking` → no hint → `clarification`.
6. `clarification`: transactional empty; LLM `missing=[]` (specialty + time present; hospital resolved per-request by router) → `tool_router`.
7. `tool_router`: LLM plan `[{search_doctors}, {check_availability depends_on}]` → validate → dispatch `search_doctors` (+ parallel-safe batch) with `pending_confirmation` idempotency key.
8. `result`: execute, persist tool msgs, `outcome=success`, `has_actionable_data` → `chain_hint` → back to `tool_router` (hops < MAX).
9. `tool_router` (2nd pass): ready `check_availability` with `$prev` doctor IDs → dispatch → `result` executes → slots verified → chain again → router plans `create_appointment` (exclusive, `parallel_safe=False`) → result executes; if `cancel`-type needed approval, `pending_approval` would have routed to `response` to ask first.
10. `response`: `build_ui_llm` slots → `validate_ui` → main LLM reply grounded in verified slot/appointment (`booking_proven` only if verified/id+confirmed) + card + options → persist assistant msg.
11. `memory`: gate `important=True` (verified booking) → concurrent `rewrite_summary + extract_entities` → commit summary + transactional `{specialty:dentist, date_iso, doctor_id...}`.

---

## 10. Failure / fallback matrix

| Situation | Behavior |
|---|---|
| No keys / all LLMs down (any node) | `AINotAvailable` → `503 ai_unavailable`, no fabricated reply |
| Merged classify fails | Fall back to `classify` + separate `safety` LLM call |
| Router reply not JSON | `missing_tool{wanted:unknown/unavailable, reason:planner reply not valid JSON}` → response words it (not 500) |
| Clarification parse fail | `missing=[]` (ask nothing, try planning) |
| Entity extract fail | `{}` (keep prior transactional) |
| UI / options LLM fail | deterministic `build_card` / candidate options |
| Tool timeout | `code=pending, "timed out — nothing was confirmed"` → response, never claim success |
| Tool missing/unsupported/invalid | coded `missing/unsupported/invalid` → response words alternatives |
| Plan deadlocked / repeat call | `wanted=<tool>, reason=deadlocked/already called` → response |
| Reply claims success but `tool_result.ok==False` | `sanitize_reply` / safe fallback in `response` + post-guard in `assistant.run_turn` |
| Approval required (`cancel`, etc.) | `pending_approval` → `response` asks; router re-emit with `approved:true` continues |

---

## 11. Where to read code next

| Question | File |
|---|---|
| Graph wiring | `ai_assistant/graph/graph.py` |
| State fields | `ai_assistant/state/state.py` |
| Any node logic | `ai_assistant/nodes/<name>.py` + router fn at bottom |
| Prompts (wording) | `ai_assistant/prompts/system.py` (`ADMIN/SAFETY/ROUTER/RESPONSE/UI_SCHEMA/CLARIFY`) + `services/llm.py` (`CLASSIFY/UNDERSTAND/GATE/SUMMARIZE/ENTITY`) |
| LLM failover | `ai_assistant/services/llm.py:generate` |
| Catalog/validation/arg resolution/cards | `ai_assistant/orchestration.py` |
| Tool schemas/policies/impls | `ai_assistant/mcp/registry.py` |
| Validation/timeout | `ai_assistant/mcp/adapter.py`, `mcp/client.py` |
| Outcome mapping | `ai_assistant/mcp/outcomes.py` |
| Turn runner + post-guard | `ai_assistant/services/assistant.py` |
| Persistence | `ai_assistant/checkpointer.py`, `api/v1/ai.py` |
| Architecture overview | `docs/ARCHITECTURE.md` (+ `AI_USAGE.md`, `VOICE.md`) |

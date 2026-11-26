# MCP Toolchain — Detailed Reference
### `Tool Router → Orchestration → MCP Adapter → MCP Registry → Result`

> Codebase: `backend/app/ai_assistant/`
> Files: `nodes/tool_router.py` → `orchestration.py` → `mcp/adapter.py` → `mcp/registry.py` (+ `mcp/client.py`) → `nodes/tool_result.py` (+ `mcp/outcomes.py`)
> Companion docs: `docs/AI_LAYER_EXPLAINED.md`, `docs/ARCHITECTURE.md`

---

## 0. One-line mental model

```
LLM proposes a PLAN (tool + args, may contain $prev / $step refs)
  → Orchestration validates plan + resolves args (memory, candidates, JWT, verified slots)
  → Adapter validates schema (required + int coercion)
  → Registry invokes real service fn + audits CapabilityExecution
  → Client enforces timeout + normalizes {ok, code, error, data}
  → Result persists AIMessage(role=tool), computes outcome, decides: loop | chain | answer
```

**Golden rules enforced by this chain:**

1. LLM never touches DB / EHR directly. Only `registry.invoke` touches services.
2. No tool names hardcoded in Router / Orchestration / Result / Response. Everything is read from `registry` at runtime. Adding a tool = registry-only change.
3. Fail-closed: LLM down → `AINotAvailable` → `503 ai_unavailable`. Timeout → `pending`, never claim success.
4. Every call is audited (`CapabilityExecution`), correlated (`correlation_id`), idempotent where required, and proof-checked before the user sees "booked".

---

## 1. End-to-end sequence

```mermaid
sequenceDiagram
  participant R as Tool Router<br/>nodes/tool_router.py
  participant O as Orchestration<br/>orchestration.py
  participant A as MCP Adapter<br/>mcp/adapter.py
  participant C as MCP Client<br/>mcp/client.py
  participant RG as MCP Registry<br/>mcp/registry.py
  participant S as Services<br/>discovery/appointments/etc
  participant RS as Result<br/>nodes/tool_result.py

  R->>O: build_catalog() (live tool list)
  R->>R: LLM generate plan JSON
  R->>O: validate_plan(raw)
  R->>O: resolve_args(tool, rawArgs, state, tx)
  R->>A: validate(tool, resolved)
  A-->>R: coerced, error
  R->>RS: selected_tool + tool_args + plan_batch + idempotency_key
  RS->>O: timeout_for(tool), policy_for(tool)
  RS->>A: call(db, tool, args, user, corr, timeout)
  A->>C: invoke(db, tool, args, timeout_s)
  C->>RG: invoke(db, tool, args, user, corr, idem)
  RG->>S: delegate fn (e.g. appointments_svc.create)
  S-->>RG: verified payload dict
  RG->>RG: _audit CapabilityExecution(success/failed/denied)
  RG-->>C: {ok, capability, corr, data}
  C-->>A: + latency_ms + tool_call_id
  A-->>RS: normalized result
  RS->>RS: persist AIMessage(role=tool), derive_outcome()
  RS-->>R: plan_steps remaining? → loop to Router
  RS-->>R: chain_hint? → loop to Router
```

Graph wiring (`graph/graph.py`):

```
tool_router ⇄ result
route_after_router: pending_approval? → response
                    selected_tool?   → result
                    else             → response
route_after_result: approval_pending / status!=ok → response
                    remaining plan + hops<MAX    → tool_router
                    chain_hint + hops<MAX        → tool_router
                    else                         → response
```

`hops` bounded by `settings.LLM_MAX_HOPS`. Each `result.run` increments `hop_count` by 1.

---

## 2. Stage 1 — Tool Router (`nodes/tool_router.py`, ~219 lines)

**Role:** Generic LLM planner. Proposes `plan[]`. Python validates + resolves + enforces policy. Zero hardcoded tool names.

### 2.1 Inputs / Outputs (AssistantState slice)

| Reads | Writes |
|---|---|
| `intent, classification, conversation_summary, context_refs, history_text, chain_hint, plan_steps, completed_step_ids, approved_step_ids, pending_approval, last_tool, step_outputs` | `selected_tool, tool_args, plan_steps (deferred+rest_batch), plan_batch, missing_tool, plan_active, pending_confirmation{idempotency_key}, pending_approval?, trace` |

### 2.2 Algorithm

```
1. CONTINUATION (no LLM call):
   if plan_steps non-empty:
     ready = ready_steps(pending, completed)   # deps ⊆ completed
     if none ready → _fail(deadlocked)
     else → _dispatch(ready)

2. NEW PLAN (one LLM call, tier=quality, max_tokens=1500):
   prompt = Intent + Classification[:1000] + Summary[:800] + Context[:1500]
          + Entities[:600] + Normalized date + Candidates[:1200]
          + Pending approval + History[-2000:] + Chain
   system = ROUTER_SYSTEM with __CATALOG__ replaced by live catalog
   parse: json.loads → else brace-extract {…} → else {}
   shape: {plan:[{id?,tool,args?,depends_on?}]}  OR legacy {tool,args} OR {unavailable, alternatives}

3. validate_plan(raw) → (steps, err)
   err → _fail(wanted, reason, alternatives)

4. Repeat guard:
   same single tool as last_tool AND no step_outputs → missing {reason: already called this turn}

5. Approval carry-over:
   planner re-emitted pending step with approved:true → _mark_approved(step_id)

6. ready = ready_steps(steps, completed); rest = others
   if none ready → _fail(deadlocked)

7. _dispatch(ready, rest, …)
```

### 2.3 `_dispatch` (the policy gate)

For each ready step in order:

```
1. tool in adapter.known_tools()? else _fail(no matching capability)
2. resolved, err = orch.resolve_args(tool, step.args, state, tx+norm)
   if ok: resolved, err = adapter.validate(tool, resolved)
   if err → _fail(wanted=tool, reason=err)
3. needs_approval(tool, resolved)?
   yes AND step not in approved_step_ids AND not step.approved:
     → pend = {tool, args, step_id, reason, remaining_plan}
     → step deferred (continues loop for other steps)
4. policy = policy_for(tool)
   parallel_safe=True  → batch.append(step)
   parallel_safe=False → exclusive: runs alone; other ready steps deferred; break
5. if pend and no batch → return pending_approval → response asks user
   if no batch → _fail(no executable step)
6. first = batch[0]; rest_batch = batch[1:]
   pending_confirmation = {tool, args, idempotency_key: uuid4().hex}
   trace += router:<tool>[+N]
```

`pending_confirmation.idempotency_key` is minted per dispatch and threaded through `result → adapter → registry → services` to make `create_appointment` safe to retry (same key → same row, never duplicate).

### 2.4 Failure shapes (`missing_tool`)

```json
{"wanted": "<tool|plan|unknown>", "reason": "<human sentence>", "alternatives": []}
```

Reasons seen in code: `no capable tool`, `planner reply was not valid JSON`, `no matching capability`, `plan deadlocked…`, `already called this turn`, `Missing required arguments: …`, `Patient identity missing…`.

---

## 3. Stage 2 — Orchestration (`orchestration.py`, ~770 lines)

**Role:** All generic helpers. No tool names. Everything driven by registry schemas/policies at runtime.

### 3.1 Catalog

```python
build_catalog() -> (tool_names, planner_text)
# planner_text example line:
# - check_availability: Real slots from scheduling engine (…) [required: doctor_id]
```

Built from `registry.tool_names() + registry.describe_catalog()`. Injected into `ROUTER_SYSTEM` (`__CATALOG__`) and `CLARIFY_SYSTEM` prompts.

### 3.2 `validate_plan(plan) -> (steps, error)`

| Check | Error |
|---|---|
| not a list | `plan must be a list of steps` |
| step not dict / missing `tool` | `each plan step must be an object` / `step is missing 'tool'` |
| unknown tool | `no matching capability` + `alternatives: sorted(known)[:5]` |
| duplicate `id` | `duplicate step id` |
| `args` not dict | `args for '<tool>' must be an object` |
| `depends_on` not list[str] | `depends_on for '<tool>' must be a list of step ids` |
| unknown dep / self-loop / cycle (DFS) | `unknown depends_on 'x'` / `step cannot depend on itself` / `circular depends_on in plan` |

Default id: `step_<i>`. Output step: `{id, tool, args, depends_on}`.

### 3.3 `ready_steps(plan, completed)` + `collect_candidates(state)`

- `ready_steps`: steps whose `depends_on ⊆ completed`. Drives the `router ⇄ result` loop without another LLM call.
- `collect_candidates`: scans last `AI_CANDIDATE_KEEP (12)` tool messages, harvests any `{ids:{doctor_id|hospital_id|appointment_id|id|…}, name, hospital_name}` from list payloads. Tool-agnostic — works for future tools. Bare `id` inside e.g. `doctors[]` aliased to `doctor_id`.

### 3.4 `resolve_args(tool, raw, state, entities) -> (args, error)`

Precedence (highest → lowest):

```
1. Explicit LLM args (including $prev.X / $step_<id>.X refs → _lookup_ref)
2. Transactional entities (AIContext.transactional + norm date) + aliases:
   date←date_iso, day_part←day_part|time_window, time_range, q←q|doctor_name|hospital_name|specialty
3. Hospital-scoped disambiguation via guards (DB):
   hospital_id ← resolve_hospital_id(hospital_name)
   doctor_id   ← resolve_doctor_id(doctor_name, hospital_id)   # "Dr. James Lee" @ CityCare vs Riverside
   returns 0 when unknown/ambiguous → falls through to asking, never guesses
4. History candidates (first match for hospital_id / doctor_id / *_id)
5. Runtime identity (NEVER spoofable):
   patient role → patient_id from JWT (DB lookup by user_id → email fallback)
   LLM-supplied patient_id IGNORED for patient role
   conversation_id injected when required
6. Verified slot outputs (_find_verified_slot): satisfies starts_at/ends_at/calendar_id
   from this turn's step_outputs or last AI_TOOL_MSG_KEEP(3) tool rows in DB
   honors time_range {start_hr,end_hr} else registry.pick_verified_slot
7. Type coercion (int_args) + required check from TOOL_SCHEMAS
   → missing → "Missing required arguments: …"
```

`_lookup_ref`: `$prev.field` resolves only when current `tool_result.ok` is not False (never reuse failed results). `$step_<id>.field` searches `step_outputs` by `step_id` then `tool`, then any output containing the field.

`_find_verified_slot`: pools `step_outputs[].data.slots[]` + DB tool rows → filter by `doctor_id` + `date_iso` prefix → honor `time_range` hour window → `reg.pick_verified_slot` (filter-only, never invents).

### 3.5 Policies

```python
policy_for(tool)  # registry.get_policy
needs_approval(tool, args) -> (bool, why)   # approval_required flag only, never LLM
timeout_for(tool) -> float                  # default 25s, find_next_available 30s
```

### 3.6 Proof / chain helpers

```python
has_actionable_data(data)  # any non-empty list value → follow-up may help
is_proven_result(tool, data):
  verified is True → True
  verified is False → False
  appointment_id + status ∈ {confirmed,rescheduled,cancelled,completed,no_show,approved,sent,assigned,resolved,active} → True
  id + status ∈ same set → True
  else False   # bare IDs / listings never count
```

### 3.7 Cards / UI (used by `response` node, not router — listed here because they live in orchestration)

- `build_card(tool, data)`: first list payload → paginate `AI_CARD_PAGE (10)` → `actions_for_item` per item → `Book <slot>` prefix for `starts_at` items.
- `actions_for_item(item, exclude_tool)`: which registered tools can consume this item's fields? `required ⊆ have` (with single `id`-alias), skip `APPOINTMENT_SCOPED_TOOLS` unless `appointment_id` present. Label from `registry.TOOL_ACTIONS` template.
- `build_ui_llm(tool, data, language, doctor_name)`: LLM designs card JSON (speed tier, 1200 tokens). Returns raw dict — caller must `validate_ui`.
- `validate_ui(ui, verified)`: drops any action whose `#digits` / bare 3+-digit / ISO date is not in verified output. Language-agnostic.
- `sanitize_card_item`: drops `*_id` except `appointment_id`/`id` + internal keys.
- `collect_known_values`: all numbers + ISO dates in verified output (reference set for validation).

---

## 4. Stage 3 — MCP Adapter (`mcp/adapter.py`, 88 lines)

**Role:** Schema validation + routing. Contracts live in registry. No per-tool tables.

```python
known_tools() -> reg.tool_names()
validate(name, args) -> (coerced, error):
  unknown tool        → "__UNSUPPORTED__ Unknown capability …"
  missing required    → "__MISSING__ Missing required arguments: …"
  int_args coercion   → "Argument X must be an integer."
  else                → (coerced, "")

call(db, name, args, *, user, conversation_id, idempotency_key, corr, tool_call_id, timeout_s) -> dict:
  1. validate() → error maps to {ok:False, code: missing|unsupported|invalid, latency_ms:0}
  2. timeout_s ??= orch.timeout_for(name)
  3. out = await mcp_client.invoke(db, name, coerced, …, timeout_s)
  4. out.tool_call_id ??= new_tool_call_id()
```

`REQUIRED_ARGS` / `INT_ARGS` are deprecated `_CompatMap` read-only views that rebuild from `registry.TOOL_SCHEMAS` on every access (kept for old callers/tests).

---

## 5. Stage 4 — MCP Registry (`mcp/registry.py`, ~593 lines)

**Role:** Single source of truth for contracts, policies, implementations, audit. AI calls these — never DB directly.

### 5.1 Capability table (31 tools)

| # | Tool | Description | Idempotent |
|---|---|---|---|
| 1 | `search_hospitals` | approved hospitals (q, city, min_rating, sort) | ✅ |
| 2 | `search_doctors` | active doctors globally (specialty, hospital, q, min_rating, sort) | ✅ |
| 3 | `get_doctor_details` | profile + review stats + next slots | ✅ |
| 4 | `get_hospital_details` | profile + doctor count + review stats | ✅ |
| 5 | `check_availability` | real slots from engine (doctor_id, date, days 1-14, day_part) | ✅ |
| 6 | `lookup_patient` | patient lookup by name (own record for patients) | ✅ |
| 7 | `get_appointment` | by id, ownership enforced | ✅ |
| 8 | `create_appointment` | book with slot validation | ✅ |
| 9 | `reschedule_appointment` | revalidation | ✅ |
| 10 | `cancel_appointment` | cancel (approval-gated) | ✅ |
| 11 | `get_questionnaire` | questionnaire + caller status | ✅ |
| 12 | `submit_questionnaire` | structured answers | ❌ |
| 13 | `send_notification` | queue notification | ❌ |
| 14 | `start_workflow` | trigger workflow event | ❌ |
| 15 | `get_context` | conversation slices | ✅ |
| 16 | `update_preferences` | caller prefs | ❌ |
| 17 | `transfer_to_human` | tracked care-team request (no live agent) | ❌ |
| 18 | `get_reviews` | approved reviews + avg | ✅ |
| 19 | `list_my_appointments` | own appointments (status, upcoming) | ✅ |
| 20 | `list_my_questionnaires` | pending/due + appointment links | ✅ |
| 21 | `get_notifications` | inbox (unread_only) | ✅ |
| 22 | `find_next_available` | earliest real slots across doctors (never invents) | ✅ |
| 23 | `get_hospital_info` | full profile: contact/services/hours/depts/doctors/ratings | ✅ |
| 24 | `list_specialties` | specialties (hospital_id opt) | ✅ |
| 25 | `list_departments` | departments (hospital_id req) | ✅ |
| 26 | `list_appointment_types` | visit types + duration/modes | ✅ |
| 27 | `get_appointment_details` | + status history + verification | ✅ |
| 28 | `submit_review` | rate completed visit (appointment_id, target_type, rating) | ❌ |
| 29 | `get_my_profile` | own profile | ✅ |
| 30 | `update_my_profile` | self-service edit (email locked) | ❌ |
| 31 | `list_questionnaires` | browse active (hospital_id opt) | ✅ |

### 5.2 `TOOL_SCHEMAS` (required + int coercion)

Only non-empty entries (empty = no required args):

```
check_availability:   req [doctor_id]                                    int [doctor_id]
get_appointment:      req [appointment_id]                               int [appointment_id]
create_appointment:   req [hospital_id, doctor_id, patient_id, starts_at, ends_at]  int [hospital_id, doctor_id, patient_id]
reschedule_appointment: req [appointment_id, new_starts_at, new_ends_at] int [appointment_id]
cancel_appointment:   req [appointment_id]                               int [appointment_id]
get_questionnaire:    req [questionnaire_id]                             int [questionnaire_id]
submit_questionnaire: req [response_id]                                   int [response_id]
start_workflow:       req [event]
get_context:          req [conversation_id]                              int [conversation_id]
list_my_questionnaires: req [patient_id]                                 int [patient_id]
find_next_available:  req []  int [hospital_id, days, limit]
get_hospital_info:    req [hospital_id]  int [hospital_id]
list_departments:     req [hospital_id]  int [hospital_id]
get_appointment_details: req [appointment_id] int [appointment_id]
submit_review:        req [appointment_id, target_type, rating]  int [appointment_id, rating]
+ search_doctors/get_doctor_details/get_hospital_details/get_reviews/list_specialties/
  list_appointment_types/list_questionnaires: int-only optional filters
```

### 5.3 `TOOL_POLICIES`

```
default:                idempotent=True  approval=False retryable=True  timeout=25 parallel_safe=True
create_appointment:     idempotent=True  approval=False retryable=False timeout=25 parallel_safe=False (exclusive)
reschedule_appointment: idempotent=True  approval=False retryable=False timeout=25 parallel_safe=False (exclusive)
cancel_appointment:     idempotent=True  approval=True  retryable=False timeout=25 parallel_safe=False (exclusive + human confirm)
submit_questionnaire / transfer_to_human / submit_review / update_my_profile:
                        idempotent=False approval=False retryable=False timeout=25 parallel_safe=False
find_next_available:    idempotent=True  approval=False retryable=True  timeout=30 parallel_safe=True
get_my_dashboard:       idempotent=True  approval=False retryable=True  timeout=25 parallel_safe=True
```

Why: booking mutations are `retryable=False` (never blindly retry a create — probe by idempotency key instead, §8). `cancel` requires explicit re-emit with `approved:true` (LangGraph `pending_approval` → `response` asks → router resumes).

### 5.4 `_IMPL` dispatch (thin delegates — no business logic in registry)

```python
_IMPL = {
  search_hospitals/get_doctor_details/… → discovery_svc.*,
  get_appointment/create/reschedule/cancel → appointments_svc.*,
  get_questionnaire/submit + lookup_patient → questionnaire_svc.*,
  update_preferences/list_my_questionnaires/get_notifications → profile_svc.*,
  send_notification → helpers.notify,  start_workflow → workflows.fire_event,
  transfer_to_human → helpers.ops (human.escalation row),
  get_reviews → reviews_svc.list_reviews,
  list_my_appointments → appointments_svc.list_mine,
  # generic (config-only, no per-tool body):
  find_next_available / get_hospital_info / list_specialties /
  list_departments / list_appointment_types / list_questionnaires /
  get_appointment_details / submit_review / get_my_profile /
  update_my_profile / get_my_dashboard → _make_generic(tool) closure
}
```

Adding a tool = append `CAPABILITIES` + `TOOL_SCHEMAS` (+ optional `TOOL_POLICIES` / `TOOL_ACTIONS` entry) + impl fn + `_IMPL` entry (or `_GENERIC_DEFS` row). Router / orchestration / result / response need zero changes.

### 5.5 `invoke(db, name, args, *, user, conversation_id, idempotency_key, corr)`

```
corr ??= uuid4().hex[:12]
fn = _IMPL[name] ?? audit(failed/unknown capability) + raise ValueError
try:    out = await fn(db, args, user, corr, idem, conversation_id)
        audit(success, input[:4000], output[:4000], latency)
        return {ok:True, capability:name, correlation_id:corr, data:out}
except PermissionError → audit(denied) + raise   # cross-tenant, ownership
except Exception e      → audit(failed, str(e)) + raise
```

`_audit` writes `CapabilityExecution{conversation_id, name, status, input_json, output_json, error, actor_user_id, idempotency_key, correlation_id, latency_ms}` (rollback-safe). This is the ops-visible trail joined with appointments/operations/verifications by `correlation_id` on admin dashboards.

Tenant/ownership: `_scope_check` (hospital_admin/doctor locked to own `hospital_id` → `PermissionError: Cross-tenant denied`), `own_appointment` (patient sees only own rows), `resolve_doctor_id`/`pick_verified_slot` shared via `services/guards.py`.

### 5.6 `TOOL_ACTIONS` + `APPOINTMENT_SCOPED_TOOLS`

- `TOOL_ACTIONS`: presentation-only `{label, text}` templates with `{name}/{where}/{ref}/{title}` placeholders (e.g. `cancel_appointment → Cancel / Cancel appointment #{ref}`). Used by card builder as inspiration; never runtime logic.
- `APPOINTMENT_SCOPED_TOOLS = {cancel, reschedule, get_appointment, get_appointment_details, submit_review}`: generic UI builder offers these only when the item actually carries `appointment_id` (prevents `Cancel appointment #<doctor_id>` bugs).

---

## 6. Transport — MCP Client (`mcp/client.py`, 40 lines)

```python
invoke(db, name, args, *, user, conversation_id, idempotency_key, corr, timeout_s=25):
  try:
    out = await asyncio.wait_for(reg.invoke(…), timeout=timeout_s)
    out.latency_ms = elapsed; return out
  except PermissionError e → {ok:False, code:denied,      error: str(e)[:500]}
  except TimeoutError      → {ok:False, code:pending,      error: "Capability timed out — nothing was confirmed."}
  except ValueError e      → {ok:False, code:invalid,      error: str(e)[:500]}
  except Exception e       → {ok:False, code:failed,       error: str(e)[:500]}
```

Timeout semantics: `pending` means **unknown outcome** — nothing confirmed. Response layer must never claim success; recovery path probes EHR by idempotency key (§8).

---

## 7. Stage 5 — Result (`nodes/tool_result.py`, 166 lines + `mcp/outcomes.py`, 91 lines)

**Role:** Generic executor + evaluator. Executes `selected_tool + plan_batch`, persists results, decides next hop. No tool names.

### 7.1 Execution

```
1. No selected_tool → {tool_result: {ok:False, code:skipped}, chain_hint:""}
2. Approval gate: pending_approval.tool == tool AND step not approved
   → {code: approval_pending, hop unchanged} → response asks user
3. Batch = [selected + idem_key] + plan_batch[] filtered by:
   parallel_safe must be True; approval-gated extras skipped unless approved
   (each extra gets fresh uuid4 idempotency key)
4. Execute: asyncio.gather when len>1 else serial (_execute_one → adapter.call)
   fail-closed: adapter exceptions propagate (AINotAvailable → 503)
5. Per item: AIMessage(conversation_id, role=tool, content=json(data)[:4000],
   tool_name, tool_call_id, latency_ms)
   ok → step_outputs.append({tool, data, step_id?}) (keep last AI_STEP_KEEP=4)
         completed_step_ids.add(step_id)
   commit (rollback + raise on error)
```

### 7.2 Outcome (`outcomes.derive_outcome(tool_result, data)`)

| Code / signal | Outcome | Meaning |
|---|---|---|
| `approval_pending` / `timeout` / `pending` / "timed out" | `pending` | unknown — probe, don't claim |
| `missing` / "missing required arguments" | `missing` | ask / re-plan |
| `unsupported` / `unknown` / "unknown capability" / "unavailable" | `unsupported` | redirect to alternatives |
| `ok=False` (other) | `failed` | error path |
| `ok=True` + partial signal (`False` flag, "pending/failed/partial" string, failed/errors>0) | `partial` | degraded |
| `ok=True` + `is_proven_result` (verified flag or id+success status) | `success` | proof — may chain / confirm |
| `ok=True` + verified/status/appointment keys but no proof | `unverified` | mutation without proof — don't confirm |
| `ok=True` + no data / no list content (reads) | `empty` | "no results" |
| `ok=True` + non-empty list | `success` | reads with rows |

`needs_human_followup(outcome)` = all except `success`.

### 7.3 Next-hop decision (`run` tail + `route_after_result`)

```
hops += 1; status = ok | code; trace += result:<tool>/<status>/<outcome>[xN]
remaining = plan_steps not in completed_ids
if remaining: plan_steps = remaining
if tool == last_tool → chain_hint="" (anti self-loop), return
if out.ok AND outcome==success AND hops<MAX AND no remaining AND has_actionable_data(data):
    chain_hint = "after <tool>: continue with next global step if needed"
    selected_tool = ""   # force re-plan, never re-execute same tool blindly
else: chain_hint = ""
```

Router precedence in `route_after_result`: stored multi-step remainder > heuristic `chain_hint` > `response`.

---

## 8. Worked example — "Book dentist tomorrow morning"

```
1. tool_router (pass 1): LLM plan [{search_doctors}, {check_availability depends_on}] → validate ok
   resolve search_doctors {specialty: dentist←tx} → adapter.validate ok → parallel_safe → batch
   pending_confirmation.idempotency_key = uuid4
2. result (hop 1): adapter.call → client.invoke(25s) → registry.invoke → discovery_svc.search_doctors
   audit CapabilityExecution(success) → AIMessage(role=tool, doctors:[…])
   outcome=success (non-empty list) + actionable → chain_hint → router
3. tool_router (pass 2, NO LLM): ready=[check_availability] (deps met)
   resolve doctor_id from candidates + hospital scope, date←date_iso
   → dispatch (exclusive? no — check_availability is parallel_safe)
4. result (hop 2): discovery_svc.check_availability → slots[] (engine-verified)
   outcome=success + actionable → chain_hint → router
5. tool_router (pass 3): LLM or ready-plan → create_appointment {hospital_id, doctor_id,
   patient_id(JWT), starts_at/ends_at from verified slot}
   parallel_safe=False → exclusive solo batch
6. result (hop 3): appointments_svc.create =
     idempotency check → guards (active doctor/hospital/calendar) → slot engine revalidate
     → insert pending → integration op started → Mock EHR create → verify read-back
     → matched → confirmed + history + questionnaire auto-assign + workflow fire
   outcome=success (verified True / appointment_id + confirmed) → response
7. response: build_ui_llm(slots/appointment) → validate_ui → main LLM reply grounded
   in verified payload only (booking_proven = is_proven_result AND outcome==success)
   → persist AIMessage(assistant) → memory gate
```

Cancel variant: `cancel_appointment` hits `needs_approval → pending_approval → response asks` → user confirms → router re-emits step with `approved:true` → `_mark_approved` → result executes.

---

## 9. Failure / recovery matrix (this chain's part)

| Situation | Where caught | Result code → outcome → next |
|---|---|---|
| No LLM keys / all providers down | any LLM call | `AINotAvailable` raised → API `503 ai_unavailable`, no fabrication |
| Planner reply not JSON | router | `missing{wanted:unknown, reason: planner reply was not valid JSON}` → response words it |
| Unknown tool in plan | `validate_plan` | `no matching capability` + 5 alternatives → response |
| Deadlock / cycle / repeat | router | `plan deadlocked…` / `circular depends_on` / `already called this turn` → response |
| Patient JWT has no patient row | `resolve_args` | `Patient identity missing — please log out and log in again` → deterministic reply, no LLM |
| Schema missing / bad int | adapter.validate | `missing` / `invalid` → response asks or re-plans |
| Cross-tenant / not owner | registry fn | `PermissionError` → client `denied` → `failed` → response + audit(denied) |
| Tool timeout (default 25s, find_next_available 30s) | client | `pending` / "timed out — nothing was confirmed" → response, never claim; booking recovery probes EHR by idempotency key → sync-without-duplicate or reconcile+escalate |
| EHR 409 conflict | appointments_svc | coded `SLOT_TAKEN` + 3 alternative slots → response offers one-tap rebook, zero stored rows for loser |
| Approval-gated (cancel) executed without approval | result | `approval_pending`, hop unchanged → response asks |
| Reply claims success but `tool_result.ok==False` | response post-guard + `assistant.run_turn` | `sanitize_reply` / safe fallback |

---

## 10. How to extend (add a 32nd tool)

1. `registry.CAPABILITIES.append({name, description, idempotent})`
2. `registry.TOOL_SCHEMAS[name] = {required:[…], int_args:[…]}`
3. Optional: `TOOL_POLICIES[name]`, `TOOL_ACTIONS[name]`
4. Write impl (prefer `services/<svc>.py` fn) + `_IMPL[name] = fn` (or `_GENERIC_DEFS[name]` row for standard `svc/fn` shape)
5. Done. Router prompt, validation, arg resolution, execution, batching, cards, outcomes, audit all pick it up with **zero changes** to `tool_router.py / orchestration.py / adapter.py / tool_result.py / response.py`.

---

## 11. File map (where to read next)

| Question | File |
|---|---|
| Plan prompt wording | `prompts/system.py: ROUTER_SYSTEM` |
| Planner + dispatch | `nodes/tool_router.py: run, _dispatch, _fail, route_after_router` |
| Catalog / validation / resolution / cards | `orchestration.py` |
| Schema gate | `mcp/adapter.py: validate, call` |
| Contracts / policies / impls / audit | `mcp/registry.py: CAPABILITIES, TOOL_SCHEMAS, TOOL_POLICIES, _IMPL, invoke, _audit` |
| Timeout normalization | `mcp/client.py: invoke` |
| Outcome taxonomy | `mcp/outcomes.py: derive_outcome` |
| Execution + loop decision | `nodes/tool_result.py: run, route_after_result` |
| Verified-slot / tenant guards | `services/guards.py: resolve_doctor_id, pick_verified_slot, scope_check, own_appointment` |
| Graph wiring | `graph/graph.py` |
| State fields | `state/state.py` (AssistantState: `selected_tool, tool_args, plan_steps, plan_batch, completed_step_ids, approved_step_ids, pending_approval, pending_confirmation, missing_tool, tool_result, tool_status, tool_outcome, step_outputs, hop_count, chain_hint, …`) |

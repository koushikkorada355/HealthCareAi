# Appointment Booking — How It Works (Detailed)

> Code: `backend/app/api/v1/appointments.py` → `backend/app/services/booking.py` + `services/appointments_svc.py` → `backend/app/scheduling/engine.py` → `services/helpers.py` + `services/workflows.py` + `services/questionnaire_svc.py`
> AI path: `ai_assistant/mcp/registry.py::_create_appointment` → `appointments_svc.create` → same `booking.book_appointment` (one implementation, two callers).
> No external EHR in this build — booking docstring is explicit: "scheduling validation -> confirm. No external integration." (`services/booking.py:1`).

---

## 0. TL;DR

```
Find doctor (approved hospital + active doctor)
  → Get real slots (scheduling engine only, never invented)
  → POST /appointments {hospital_id, doctor_id, patient_id, starts_at, ends_at, [calendar_id], idempotency_key}
  → validate input (400) → tenant/ownership (403)
  → book_appointment(): idempotency check → guards → validate_slot → insert pending
      → IntegrityError-safe commit → history → transition confirmed
      → audit + fire_event(appointment.booked) + 2 notifications + auto_assign questionnaire
  → return {appointment_id, status: confirmed, correlation_id, verified: true, notified, questionnaire}
```

Patient sees confirmation **only after** the row is durably `confirmed`. There is no "verify against external EHR" step in this codebase — `verified:true` in the response means "slot revalidated + row committed", and `GET /appointments/{id}` returns `"verifications":[]` (placeholder).

---

## 1. Entry points (3 ways to book, 1 implementation)

| Caller | Path | Notes |
|---|---|---|
| REST (UI / direct API) | `POST /api/v1/appointments` (`api/v1/appointments.py:19-39`) | `BookIn{hospital_id, doctor_id, patient_id, starts_at, ends_at, calendar_id?, appointment_type_id?, mode, reason, idempotency_key}` |
| MCP tool (AI agent) | `create_appointment` (`mcp/registry.py:64,437-439`) | Schema requires `hospital_id, doctor_id, patient_id, starts_at, ends_at`; delegates to `appointments_svc.create` → `booking.book_appointment`. `parallel_safe:False`, `retryable:False`, timeout 25s. |
| Service (internal) | `book_appointment(db, …)` (`services/booking.py:15`) | Async. All callers converge here. |

Read paths around booking: `GET /appointments`, `GET /appointments/{aid}`, `GET /availability?doctor_id&days_ahead`, MCP `check_availability` / `find_next_available` / `list_my_appointments` / `get_appointment_details`.

---

## 2. Prerequisites (booking refuses without these)

| Check | Where | Failure |
|---|---|---|
| Doctor exists and `status == active` | `booking.py:27-28` | `409 Doctor not bookable` |
| Hospital exists and `status == approved` | `booking.py:29-30` | `409 Hospital not approved for booking` |
| Active calendar (explicit `calendar_id` or first `is_active` calendar for doctor) | `booking.py:31-34` | `409 No active calendar` |
| Slot passes `validate_slot` (see §4) | `booking.py:35-43` | `409 SLOT_PAST…` / `409 SLOT_TAKEN…` / `409 Slot is not available…` |
| Patient owns the booking (`patient_id == JWT patient_id` for patient role) + hospital tenant scope | `appointments.py:23-25`, `appointments_svc.py:49-52` | `403 Cannot book for another patient` / `403 Cross-tenant denied` |
| Valid ISO-8601 datetimes, `ends > starts`, `ends > now` | `appointments.py:27-35`, `booking.py:19-23` | `400 starts_at/ends_at must be ISO-8601…`, `400 ends_at must be after starts_at`, `400 SLOT_PAST: Cannot book a slot in the past` |

Doctor lifecycle (`invited → active → inactive`) and hospital lifecycle (`draft → submitted → under_review → approved`) are enforced here, not just in admin UI.

---

## 3. Booking flow step-by-step (with file:line)

### 3.1 REST validation — `api/v1/appointments.py:19-39`

```
1. corr = new_corr()                       # 12-char correlation id for the whole trace
2. patient self-only check (403) + tenant_hospital_id (403)
3. parse starts_at/ends_at ISO (+Z handling) → 400 on malformed
4. ends <= starts → 400
5. ends <= now(utc) → 400 SLOT_PAST         # fail fast, before DB work
6. await book_appointment(..., actor_user_id=u.id, corr=corr)
7. ValueError → 409 (message preserved: SLOT_TAKEN, not bookable, etc.)
```

### 3.2 Core — `services/booking.py:15-74`

```
1. corr ??= get_corr(); idempotency_key ??= "book-"+uuid4
2. _ensure_dt both ends (naive → assume UTC); malformed → ValueError(→409)
3. ends <= starts → ValueError(→409)
4. IDEMPOTENCY: SELECT by idempotency_key → hit?
     YES → return {appointment_id, status, deduplicated:true, correlation_id}  # no second row
5. Load doctor → must be active; load hospital → must be approved
6. Resolve calendar_id (arg or first active calendar for doctor)
7. validate_slot(db, doctor_id, calendar_id, starts, ends):
     raises SLOT_PAST (past) or generic unavailable.
     On generic failure, re-query overlap in pending/confirmed/rescheduled;
     if overlap → rewrite as "SLOT_TAKEN: Slot just got booked…" (race message)
8. INSERT Appointment(status=pending, mode, reason[:2000], idempotency_key, corr, conversation_id?)
   commit; on IntegrityError (uq_doctor_slot race):
     rollback → confirm overlap exists → raise SLOT_TAKEN
9. INSERT AppointmentHistory("" → pending, actor=user:{id}, note=created, corr); commit
   failure → rollback + "Booking failed before confirmation; please retry"
10. transition(appt, confirmed, actor=system, note="slot validated", corr)
     → validates pending→confirmed legal → UPDATE + history row + commit
11. audit(appointment.confirmed, corr)
12. fire_event(appointment.booked, hospital_id, {appointment_id}, corr)   # workflows (§6)
13. notify patient (appointment_confirmation w/ "Your appointment with {doc} on {day} is confirmed.")
    + notify doctor (new_appointment), both in_app status=sent
14. auto_assign(appt) → QuestionnaireResponse(status=assigned); exception → questionnaire:"pending"
15. RETURN {appointment_id, status(=confirmed), correlation_id:corr, verified:true,
           notified:bool, questionnaire:"assigned"|"pending"}
```

`verified:true` = internal slot-revalidation + commit succeeded (not an external EHR read-back). Frontends/AI treat `status==confirmed` + `verified` as proof.

### 3.3 Sequence diagram

```mermaid
sequenceDiagram
  participant U as Patient/UI or AI tool
  participant API as POST /appointments
  participant B as book_appointment
  participant E as Scheduling engine
  participant DB as Postgres
  participant W as Workflows/Notify/Q

  U->>API: BookIn + idempotency_key
  API->>API: ISO/ordering/past checks (400)
  API->>B: hospital/doctor/patient/slot/calendar/…
  B->>DB: SELECT by idempotency_key
  alt duplicate key
    DB-->>B: existing row → return deduplicated
  else new
    B->>E: validate_slot(doctor, calendar, range)
    E-->>B: ok or SLOT_* error
    B->>DB: INSERT pending (+unique guard)
    DB-->>B: id (or IntegrityError → SLOT_TAKEN)
    B->>DB: history + transition → confirmed
    B->>W: audit + fire appointment.booked + 2 notifies + auto_assign
    W-->>B: done (partial ok)
    B-->>U: {appointment_id, confirmed, corr, verified:true}
  end
```

---

## 4. Slot truth — `scheduling/engine.py`

`GET /availability?doctor_id&days_ahead(1-30)&duration_minutes?` (`scheduling.py:13-23`) loops `compute_slots` day-by-day (cap 40, `source:scheduling_engine`).

`compute_slots(db, doctor_id, day, duration?, now?)` (`engine.py:39-78`):

- doctor must be `active`; ≥1 active calendar; else `[]`.
- per calendar per rule (or `working_hours` fallback `mon–sun` windows): slice `[start,end)` into `slot_minutes` chunks; keep chunk iff `slot_end > now` **and** `is_slot_free(...)`.
- returns `{starts_at, ends_at, calendar_id, doctor_id, hospital_id}[]`.

`is_slot_free(...)` (`engine.py:80-124`) — ALL must pass:

1. `ends > now` (past never bookable)
2. doctor `active`, calendar `is_active`
3. no `BlockedSlot` overlap on that calendar
4. no `Leave` overlap for that doctor
5. no overlapping `Appointment(status ∈ pending/confirmed/rescheduled)` for that doctor
6. inside working hours/rules window (`HH:MM` strict parse; malformed rule skipped, not 500; no constraint defined → allow if other checks pass)

`validate_slot(...)` (`engine.py:126-132`): `ends<=now → SLOT_PAST`; not free → `Slot is not available (blocked/leave/booked/hours/inactive)`; else `True`.

`POST /blocked-slots` additionally refuses creation overlapping a booked visit (`400 …reschedule or cancel it first`).

---

## 5. Concurrency + idempotency (no double bookings)

| Mechanism | Where | Behavior |
|---|---|---|
| `idempotency_key` unique column | `models/scheduling.py:66`, `booking.py:17,25-26` | Same key → same row returned with `deduplicated:true`; never a second row. AI router mints `uuid4().hex` per dispatch (`tool_router.py:174-176`). |
| `UniqueConstraint(doctor_id, starts_at)` | `models/scheduling.py:75` | Exact-start duplicates rejected at DB level → caught `IntegrityError` → `409 SLOT_TAKEN`. |
| Postgres overlap exclusion `excl_doctor_no_overlap` | `db/exclusion.py` (boot, `main.py:26-32`), skipped on SQLite | Overlapping ranges (10:00–10:30 vs 10:15–10:45) blocked at DB level where available. |
| Pre-commit overlap re-check | `booking.py:40-43,48-50` | Converts races into friendly `SLOT_TAKEN: Slot just got booked by someone else`. |
| `validate_slot` immediately before insert | `booking.py:35` | List-then-book races become clean 409s, not silent double books. |
| `retryable:False` on booking mutations | `mcp/registry.py:98-103` | AI layer never blindly retries a create. |

---

## 6. After booking — side effects (all in `booking.py:57-70`)

| # | Effect | Code | Notes |
|---|---|---|---|
| 1 | Status `pending → confirmed` + history | `helpers.transition` (`helpers.py:28-35`) | Illegal jump → `ValueError Illegal transition`. History row per transition. |
| 2 | Audit | `audit(appointment.confirmed, corr)` | Visible in `GET /audit`, `GET /activity`. |
| 3 | Workflows | `fire_event(appointment.booked, …)` (`workflows.py:20-57`) | Default catalog (seeded on hospital approval via `ensure_defaults`): `notify_patient + notify_doctor + assign_questionnaire`. Custom catalog limited to `notify_patient/notify_doctor/assign_questionnaire/escalate` (≤10 steps). Executions in `GET /workflow-executions`. Booking ignores `{matched,failed}` — contract preserved even if workflow fails. |
| 4 | Notifications | `notify(appointment_confirmation → patient, new_appointment → doctor)` | `status=sent`, `channel=in_app`. Inbox: `GET /notifications`. Null-safe (missing login link → skipped, `notified:false`). |
| 5 | Questionnaire | `auto_assign(appt)` (`questionnaire_svc.py:42-53`) | Picks doctor-specific questionnaire else first active hospital one; skips if none; dedupes existing response for same appointment. Exception → `questionnaire:"pending"` (partial success, booking still durable). |

Response additive keys (`notified`, `questionnaire`) report side-effect shortfalls instead of hiding them.

---

## 7. Reschedule / cancel / complete

| Op | Endpoint / service | Flow |
|---|---|---|
| Reschedule | `POST /appointments/{aid}/reschedule` (`appointments.py:75-98`) + `appointments_svc.reschedule` | Require `new_starts_at/new_ends_at` (400) → ownership+tenant (403) → `validate_slot(ignore self)` → move times → `transition(rescheduled)` → `fire_event(appointment.rescheduled)`. Past/conflict → 409. |
| Cancel | `POST /appointments/{aid}/cancel` (`appointments.py:100-114`) + `appointments_svc.cancel` | Ownership+tenant → `transition(cancelled)` → `fire_event(appointment.cancelled)`. AI path requires human approval first (`TOOL_POLICIES cancel approval_required:true` → `pending_approval` → user confirms → re-emit `approved:true`). |
| Complete / no-show | `POST /appointments/{aid}/complete {to: completed\|no_show}` (`appointments.py:119-134`) | Staff only (doctor/hospital_admin/platform_admin; doctor own visits). `transition` + audit. Patients 403. Terminal states. |

State machine (`engine.py:7-22`): `requested→pending/cancelled/failed`; `pending→confirmed/cancelled/failed`; `confirmed→rescheduled/cancelled/completed/no_show`; `rescheduled→confirmed/cancelled/completed`; `cancelled/completed/no_show/failed` terminal. `norm_status` lowercases + maps `no-show→no_show`. Same-machine `frm==to` is a no-op (returns row).

Reviews depend on it: `create_review` requires a `completed` visit, one review per appointment.

---

## 8. Request / response examples

Book:

```json
POST /api/v1/appointments
{"hospital_id":2,"doctor_id":5,"patient_id":9,
 "starts_at":"2026-11-20T09:00:00+00:00","ends_at":"2026-11-20T09:30:00+00:00",
 "mode":"in_person","reason":"shoulder pain","idempotency_key":"c4f…"}
→ 200 {"appointment_id":41,"status":"confirmed","correlation_id":"a1b2…",
       "verified":true,"notified":true,"questionnaire":"assigned"}
→ retry same key → 200 {"appointment_id":41,"status":"confirmed","deduplicated":true,…}
```

Failures:

```
400 SLOT_PAST: Cannot book a slot in the past      (ends <= now, REST pre-check)
400 starts_at/ends_at must be ISO-8601 datetimes
400 ends_at must be after starts_at
403 Cannot book for another patient / Cross-tenant denied / Only care staff…
404 (hospital/doctor/calendar/appointment row missing, via detail/reschedule paths)
409 Doctor not bookable / Hospital not approved… / No active calendar
409 SLOT_TAKEN: Slot just got booked by someone else (conflict detected)
409 Slot is not available (blocked/leave/booked/hours/inactive)
409 Illegal transition confirmed -> pending
```

Reschedule / cancel / complete:

```json
POST /appointments/41/reschedule {"new_starts_at":"…","new_ends_at":"…"} → {"id":41,"status":"rescheduled","starts_at":"…"}
POST /appointments/41/cancel {"reason":"running late"} → {"id":41,"status":"cancelled"}
POST /appointments/41/complete {"to":"completed"} → {"id":41,"status":"completed"}
```

---

## 9. Observability (trace one booking end-to-end)

- `correlation_id` minted per booking (`new_corr`) and stored on `Appointment`, every `AppointmentHistory` row, `AuditEvent`, `WorkflowExecution`, `OperationalEvent`, `CapabilityExecution` (AI path). Join on it in `GET /activity`, `GET /audit`, `GET /ops/events`, `GET /workflow-executions`.
- History: `GET /appointments/{id}` → `history[{from,to,actor,note,at}]` (e.g. `"→pending" (user:7, created)`, `pending→confirmed (system, slot validated)`).
- AI trace: `tool_router:… → result:create_appointment/ok/success` + `AIMessage(role=tool)` payload + `CapabilityExecution{success, input[:4000], output[:4000], latency_ms, idempotency_key, corr}`.
- `via_ai` / `conversation_id` on list/detail flag AI-created rows.

---

## 10. AI booking path (same core, planner wrapper)

```
classify(book_appointment) → safety allow → clarification (needs doctor-or-specialty + time?)
  → tool_router: plan [search_doctors → check_availability → create_appointment]
  → orchestration.resolve_args: $prev/$step refs → transactional entities → candidates
     → JWT patient_id (never LLM text) → verified slot (starts_at/ends_at from engine output)
  → adapter.validate (schema) → result.executor (exclusive solo batch, timeout 25s)
  → appointments_svc.create → booking.book_appointment (identical §3.2)
  → response: confirm only if is_proven_result (verified flag or appointment_id + success status)
```

Timeout → `code:pending "timed out — nothing was confirmed"` → response never claims success. Cancel goes through `pending_approval` first.

---

## 11. Files to read next

| Question | File |
|---|---|
| REST validation + status codes | `api/v1/appointments.py` |
| Booking core (the 15-step flow) | `services/booking.py:book_appointment` |
| Shared create/reschedule/cancel + ownership | `services/appointments_svc.py` |
| Slot truth + state machine | `scheduling/engine.py:compute_slots,is_slot_free,validate_slot,VALID_TRANSITIONS` |
| History/audit/notify/transition | `services/helpers.py` |
| Post-booking workflows | `services/workflows.py:ensure_defaults,fire_event` |
| Questionnaire auto-assign | `services/questionnaire_svc.py:auto_assign` |
| MCP contract/policy for booking | `ai_assistant/mcp/registry.py:TOOL_SCHEMAS,TOOL_POLICIES,_create_appointment` |
| Availability CRUD + slot compute endpoint | `api/v1/scheduling.py` |
| Models + constraints | `models/scheduling.py:Appointment,AppointmentHistory` |

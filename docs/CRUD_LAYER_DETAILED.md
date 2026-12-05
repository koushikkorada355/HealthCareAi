# CRUD Layer — Detailed Reference (Non-AI)
> Backend: `backend/app/api/v1/` + `backend/app/services/` + `backend/app/scheduling/engine.py` + `backend/app/models/`
> Excludes AI layer (`api/v1/ai.py`, `ai_assistant/`). MCP catalog (`GET /mcp/tools`) is AI-support and counted separately.

---

## 0. Totals

| Scope | Count |
|---|---|
| **Total HTTP routes in `api/v1`** | **90** |
| AI chat/voice (`ai.py`) | 6 |
| MCP catalog (`mcp.py`) | 1 |
| **CRUD / Ops / Dashboards (this doc)** | **83** |
| `GET /health` (in `main.py`, outside `/api/v1`) | +1 → **84 served non-AI endpoints** |
| Service-layer functions (`services/*.py`) | **47** (incl. guards/helpers) |
| Scheduling engine functions (`scheduling/engine.py`) | **8** |
| DB models (all domains) | **28** (22 non-AI + 6 AI) |

### CRUD routes by HTTP method (83 non-AI)

| Method | Count | Notes |
|---|---|---|
| GET | 37 | lists, details, dashboards, audit/ops/analytics |
| POST | 25 | create, apply, submit, review, accept/decline, reschedule/cancel/complete/fire |
| PATCH | 11 | partial updates (hospital, doctor, calendar, rule, atype, questionnaire, review, workflow, profile) |
| PUT | 1 | `PUT /users/me/context` (prefs replace) |
| DELETE | 9 | departments, specialties, doctors(soft), rules, leaves, atypes, blocked-slots, questionnaires |
| **Total** | **83** | |

### CRUD routes by domain (83)

| Domain | File | Routes | C | R | U | D | Action* |
|---|---|---|---|---|---|---|---|
| Auth | `auth.py` | 4 | 2 | 1 | 0 | 0 | +1 mock recovery |
| Hospitals + Departments + Specialties | `hospitals.py` | 16 | 6 | 5 | 3 | 2 | + review/submit/history |
| Doctors (+ invite lifecycle) | `doctors.py` | 7 | 1 | 2 | 1 | 1 | + accept/decline |
| Scheduling (calendars/rules/leaves/types/blocks/slots) | `scheduling.py` | 18 | 6 | 6 | 3 | 3 | read-only slot compute |
| Appointments (book/resched/cancel/complete) | `appointments.py` | 6 | 1 | 2 | 0 | 0 | +3 lifecycle POSTs |
| Questionnaires + Responses | `questionnaires.py` | 9 | 2 | 4 | 1 | 1 | + submit |
| Reviews + moderation | `reviews.py` | 4 | 1 | 2 | 1 | 0 | moderation PATCH |
| Workflows + Executions | `workflows.py` | 5 | 2 | 2 | 1 | 0 | + fire |
| Notifications (read-only inbox) | `notifications.py` | 1 | 0 | 1 | 0 | 0 | — |
| Ops: dashboards/audit/users/patients | `ops.py` | 13 | 0 | 11 | 2 | 0 | 4 dashboards, audit, ops, activity, analytics |
| **Total** | | **83** | **21** | **36** | **12** | **7** | **+7 lifecycle/action POSTs** |

`* Action = state-transition POSTs (submit/review/accept/reschedule/cancel/complete/fire/recovery) that are not pure C/R/U/D.`

Full method+path list per domain is in §2–§11.

---

## 1. Architecture (CRUD only)

```
Frontend (React)
  ↓  JWT (role + hospital_id + doctor_id + patient_id)
FastAPI routers (api/v1/*.py) — auth, validation (400), tenant check (403), service call
  ↓
Services (services/*.py) — business logic, ownership, state machine, slot revalidation
  ↓
Scheduling engine (scheduling/engine.py) — single source of truth for slots
  ↓
Postgres (models/*.py) — 22 non-AI tables + audit/ops writes on every mutation
```

Cross-cutting on **every** CRUD router:

- **Auth**: `get_current_user` (JWT). All non-AI routes require login except `POST /auth/register`, `POST /auth/login`, `POST /auth/password-recovery` (mock).
- **Tenant isolation**: `tenant_hospital_id(u, hid)` + inline `hospital_id` checks. Rule: *Hospital A never sees Hospital B's private data* — enforced server-side, not just hidden in UI. `403 Cross-tenant denied` on violation.
- **Ownership**: patients see only own rows (`patient_id == u.patient_id`); doctors only own appointments/doctor row; hospital_admin locked to `u.hospital_id`.
- **Audit**: `helpers.audit()` writes `AuditEvent` on every create/update/delete/lifecycle transition. `helpers.ops()` writes `OperationalEvent` for notable ops (hospital submitted, etc.).
- **Correlation**: booking/reschedule/cancel mint `correlation_id` (`core/correlation.new_corr()`), carried through appointment → history → workflow → notification.
- **No secrets in code**: all credentials via `.env`; photo URLs auto-assigned from `utils/photos.py` (Unsplash), never required from user.

---

## 2. Auth — `api/v1/auth.py` (4 routes)

| Method | Path | Function | Who | What |
|---|---|---|---|---|
| POST | `/auth/register` | `register` | public | Create `User` (patient/hospital_admin/doctor only). Patient also creates `Patient` + `UserContextPref{channel:web}`. Platform admins are seeded, never self-registered. 400 on duplicate email / bad role. |
| POST | `/auth/login` | `login` | public | Verify hash → 401 bad creds, 403 inactive → `{access_token, user{id,email,role,full_name,hospital_id,doctor_id,patient_id}}` |
| GET | `/auth/me` | `me` | any login | Echo identity + linkage IDs |
| POST | `/auth/password-recovery` | `recover` | public | Mock: always `{ok:true, message: reset link sent (mock)}` |

Model: `User{email(unique), password_hash, role[platform_admin|hospital_admin|doctor|patient], full_name, hospital_id?, doctor_id?, patient_id?, is_active}`.

---

## 3. Hospitals + Departments + Specialties — `api/v1/hospitals.py` (16 routes)

### 3.1 Hospital lifecycle (8)

| Method | Path | What |
|---|---|---|
| POST | `/hospitals/apply` | hospital_admin (no hospital yet) / platform_admin files application → status `draft` (if `as_draft`) or `submitted`. Auto cover via `hospital_cover_for(slug)`. Links `u.hospital_id`. Fires `ops(hospital.submitted)`. |
| POST | `/hospitals` | platform_admin creates draft directly (intake). |
| GET | `/hospitals` | List (filters `status,q,city`). Scoping: hospital_admin→own only; patient→`approved` only; + doctor_count, avg_rating, review_count. |
| GET | `/hospitals/{hid}` | Detail + departments, specialties, top-20 active doctors, admins, completed_visits, ratings. Patients blocked unless `approved`. |
| POST | `/hospitals/{hid}/submit` | `draft/corrections_requested → submitted` (resubmit after corrections). |
| GET | `/hospitals/{hid}/history` | `AuditEvent` timeline for this hospital application. |
| PATCH | `/hospitals/{hid}` | Edit `name/address/city/phone/contact_email/operating_hours/services/latitude/longitude` (lat/lng range-validated). |
| POST | `/hospitals/{hid}/review` | platform_admin only: `submit/under_review/approve/reject/corrections/suspend/reactivate`. On `approve`: `ensure_defaults()` (workflows) + `fire_event(hospital.approved)` + notify admins. |

Lifecycle: `draft → submitted → under_review → approved/rejected`, plus `corrections_requested → submitted`, `suspended → approved` (reactivate). Only `approved` hospitals can have active doctors / availability / appointments (enforced in `POST /doctors`).

### 3.2 Departments (4) + Specialties (4)

| Method | Paths |
|---|---|
| GET | `/hospitals/{hid}/departments`, `/hospitals/{hid}/specialties` |
| POST | `/hospitals/{hid}/departments`, `/hospitals/{hid}/specialties` |
| PATCH | `/hospitals/{hid}/departments/{did}`, `/hospitals/{hid}/specialties/{sid}` |
| DELETE | `/hospitals/{hid}/departments/{did}`, `/hospitals/{hid}/specialties/{sid}` |

Rules: hospital/platform admin only + tenant check. Delete blocked with `400` if doctors reference the row (`Department has doctors assigned` / `Specialty has doctors assigned`). Specialties list includes global (`hospital_id IS NULL`) + own.

Models: `Hospital{slug(unique), status, address/city/phone/contact_email, operating_hours(JSON), services(JSON), cover_url, latitude/longitude, review_notes}`, `Department{hospital_id, name, description}`, `Specialty{hospital_id nullable, name}`.

---

## 4. Doctors — `api/v1/doctors.py` (7 routes)

| Method | Path | What |
|---|---|---|
| GET | `/doctors` | List (filters `hospital_id,specialty,q`). hospital_admin/doctor→own hospital; patient→`active` only. Enriched with specialty, hospital name/city, ratings. |
| POST | `/doctors` | hospital/platform admin creates doctor **by adopt-by-email**: body must include login `email` of an already-registered `doctor` user with no hospital link (else 400/404). Validates hospital `approved`. Creates `Doctor(status=invited)` + `User` link + default `Calendar(Main, Mon–Fri)` + 5 `AvailabilityRule` rows. Auto `photo_url`. Fires `doctor.created`. |
| GET | `/doctors/{did}` | Detail: profile + calendars + completed/upcoming counts + next 3 real slots (via `compute_slots`, best-effort) + ratings. |
| PATCH | `/doctors/{did}` | Admin: `name/qualifications/experience/duration/status/specialty_id/department_id/languages/consultation_types` (specialty/dept cross-hospital rejected). Doctor-self: only `qualifications/languages/consultation_types/experience/duration` (hospital-controlled fields locked). |
| DELETE | `/doctors/{did}` | **Soft delete**: `status=inactive` + deactivate login. Blocked with 400 if upcoming appointments exist. |
| POST | `/doctors/{did}/accept` | doctor role, own invite only: `invited → active`. |
| POST | `/doctors/{did}/decline` | doctor role, own invite only: `invited → inactive`, unlink `doctor_id/hospital_id`. |

Lifecycle: `invited → active → inactive`. Only `active` doctors appear to patients and receive slots/appointments (engine + API both enforce).

Model: `Doctor{hospital_id, name, specialty_id?, department_id?, qualifications, experience_years, languages(JSON), consultation_types(JSON), duration_minutes, status, photo_url, rating}`.

---

## 5. Scheduling — `api/v1/scheduling.py` (18 routes, largest CRUD surface)

| Group | Method + Path | Notes |
|---|---|---|
| Slot compute | `GET /availability?doctor_id&days_ahead(1-30)&duration_minutes?` | Read-only, max 40 slots, engine-computed, `source:scheduling_engine`. Never invents. |
| Calendars | `GET /calendars?doctor_id&hospital_id`, `POST /calendars`, `PATCH /calendars/{cid}` | Tenant-scoped via `_cal_scope`. Create: platform/hospital admin/doctor. |
| Availability rules | `GET /availability-rules?calendar_id`, `POST /availability-rules`, `PATCH /availability-rules/{rid}`, `DELETE /availability-rules/{rid}` | `weekday 0-6`, `HH:MM` strict-parsed, `slot_minutes>0`. |
| Leave | `GET /leaves?doctor_id`, `POST /leaves`, `DELETE /leaves/{lid}` | ISO-8601 `starts_at/ends_at`, `ends>starts`. Doctor + hospital tenant check. |
| Appointment types | `GET /appointment-types?hospital_id`, `POST /appointment-types`, `PATCH /appointment-types/{aid}`, `DELETE /appointment-types/{aid}` | Delete blocked if appointments use the type (`deactivate instead`). |
| Blocked slots | `GET /blocked-slots?calendar_id`, `POST /blocked-slots`, `DELETE /blocked-slots/{bid}` | Create validates `calendar_id/starts_at/ends_at`, `ends>starts`, rejects overlap with booked visits (400). |

Engine (`scheduling/engine.py`, 8 fns): `compute_slots` (day walk over active calendars × rules/working-hours, skips past/malformed, checks `is_slot_free`), `is_slot_free` (past? doctor active? calendar active? blocked? leave? booked overlap? inside working hours?), `validate_slot` (raises `SLOT_PAST` / `not available` → mapped to 400/409), `can_transition`/`norm_status` (state machine), `_parse_wh/_rules_for/_parse_hhmm`.

Slot-free rule (all must hold): doctor active + calendar active + inside working hours/rules + not blocked + not on leave + no overlapping `pending/confirmed/rescheduled` appointment + not in past.

Models: `Calendar{hospital_id, doctor_id, name, is_active, working_hours(JSON), timezone}`, `AvailabilityRule{calendar_id, weekday, start_time, end_time, slot_minutes, appointment_type_id?, is_active}`, `BlockedSlot{calendar_id, starts_at, ends_at, reason}`, `Leave{doctor_id, starts_at, ends_at, reason}`, `AppointmentType{hospital_id, name, duration_minutes, modes(JSON), is_active}`.

---

## 6. Appointments — `api/v1/appointments.py` (6 routes)

| Method | Path | What |
|---|---|---|
| POST | `/appointments` | `book_appointment(...)` (see below). Patients only for self. ISO validation (400), past-slot rejection (400 `SLOT_PAST`), service `ValueError` → 409. |
| GET | `/appointments?status&upcoming` | Role-scoped list (patient→own, doctor→own, hospital_admin→own hospital), terminal states excluded from `upcoming`. Enriched with doctor/patient/hospital names, `via_ai`, `correlation_id`. |
| GET | `/appointments/{aid}` | Detail + status history + participants. Ownership enforced (patient/doctor own only; tenant for staff). |
| POST | `/appointments/{aid}/reschedule` | Requires `new_starts_at/new_ends_at`. `validate_slot(ignore self)` → move + `transition(rescheduled)` + `fire_event(appointment.rescheduled)`. 403 not-own, 409 on conflict. |
| POST | `/appointments/{aid}/cancel` | `transition(cancelled)` + `fire_event(appointment.cancelled)`. |
| POST | `/appointments/{aid}/complete` | Staff only (doctor/hospital_admin/platform_admin): `to: completed|no_show` via `transition`. Patients 403. |

`services/booking.py::book_appointment` (the write core): idempotency-key lookup (same key → same row) → load+validate doctor(active)/hospital(approved)/calendar(active) → `validate_slot` → insert `pending` → integration op `started` → Mock EHR create → op success → verification `pending` → read-back → IDs match → `matched` → `confirmed` + history/audit/ops + notify patient+doctor + `fire_event(appointment.booked)` + questionnaire auto-assign. Never confirms before verification matches. Concurrency: `UniqueConstraint(doctor_id, starts_at)` + Postgres overlap exclusion (where available) → loser gets `409 SLOT_TAKEN + 3 alternatives`.

`services/appointments_svc.py` (6): `list_mine, get_one, get_details(+history+verification), create, reschedule, cancel` — thin owner/tenant wrappers used by both REST and MCP registry.

State machine (`engine.VALID_TRANSITIONS`): `requested→pending/cancelled/failed`, `pending→confirmed/cancelled/failed`, `confirmed→rescheduled/cancelled/completed/no_show`, `rescheduled→confirmed/cancelled/completed`, terminal `cancelled/completed/no_show/failed`. All transitions via `helpers.transition()` (validates + writes `AppointmentHistory`).

Model: `Appointment{hospital/doctor/patient/calendar/type IDs, starts_at, ends_at, status, mode, reason, idempotency_key(unique), correlation_id, conversation_id?}` + `AppointmentHistory{appointment_id, from→to, actor, note, correlation_id}`.

---

## 7. Questionnaires — `api/v1/questionnaires.py` (9 routes)

| Group | Routes |
|---|---|
| Definitions | `GET /questionnaires?hospital_id`, `POST /questionnaires`, `GET /questionnaires/{qid}`, `PATCH /questionnaires/{qid}`, `DELETE /questionnaires/{qid}` |
| Responses | `GET /questionnaire-responses?patient_id&appointment_id&questionnaire_id&status`, `GET /questionnaire-responses/{rid}`, `POST /questionnaire-responses`, `POST /questionnaire-responses/{rid}/submit` |

Rules:

- Create/update require platform/hospital admin + tenant. Schema validated: non-empty ≤40 questions, each `{id, label, type∈yes_no|choice|multi|numeric|date|short_text|long_text|structured}`, `choice/multi` need `options[]`; clinical-decision wording (`diagnos|prescrib|treatment plan|dosage`) rejected with 400 (admin-info only).
- Delete blocked if responses exist (`deactivate instead`).
- Response list scoping: patient→own; doctor→own appointments' responses only; hospital_admin→own hospital's questionnaires' responses.
- `submit` sets `status=completed` + fires `questionnaire.completed`.
- `services/questionnaire_svc.py` (4): `get_one, submit, lookup_patient, auto_assign` (auto-assign on booking by hospital/specialty/doctor/type match).

Models: `Questionnaire{hospital_id, title, description, category, doctor_id?, appointment_type_id?, schema_json, is_active}`, `QuestionnaireResponse{questionnaire_id, appointment_id?, patient_id, answers_json, status[assigned|completed], collected_via}`.

---

## 8. Reviews — `api/v1/reviews.py` (4 routes)

| Method | Path | What |
|---|---|---|
| POST | `/reviews` | `reviews_svc.create_review`: patient rates a **completed** visit only, one per appointment, `rating 1-5`, `target_type doctor|hospital`. 403 not-own, 400/404 on bad state. |
| GET | `/reviews?target_type&doctor_id&hospital_id&rating&status` | Isolation: patient→own (approved only); hospital_admin→own hospital; doctor→own rows. Cross-tenant `hospital_id` → 403. |
| GET | `/reviews/summary?doctor_id\|hospital_id` | `{count, avg, dist{1-5}, recent[5]}` from approved reviews. |
| PATCH | `/reviews/{rid}` | platform/hospital admin moderation: `status approved|hidden`, `response_text` (≤2000 chars, stamps `response_at`). |

`services/reviews_svc.py` (2): `list_reviews, create_review`. Helpers `doctor_review_stats / hospital_review_stats` reused by hospital/doctor list/detail endpoints.

Model: `Review{patient/doctor/hospital/appointment IDs, target_type, rating, title, body, status[approved|hidden], response_text?, response_at?}`.

---

## 9. Workflows — `api/v1/workflows.py` (5 routes)

| Method | Path | What |
|---|---|---|
| GET | `/workflows?hospital_id` | Catalog: hospital_admin sees own + global (`hospital_id NULL`); `{id,name,trigger_event,is_active,hospital_id,steps[]}`. |
| POST | `/workflows` | platform/hospital admin creates `{hospital_id, name, trigger_event, steps[], is_active}`. |
| PATCH | `/workflows/{wid}` | **Catalog mode**: fixed triggers only (`appointment.booked/cancelled/rescheduled`, `questionnaire.completed`, `hospital.approved` — else 400); toggle `is_active`; steps limited to ≤10 of `notify_patient|notify_doctor|assign_questionnaire|escalate`. Tenant-checked. |
| GET | `/workflow-executions?status` | Runs (`{workflow_id,status,trigger_ref,correlation_id,error}`), hospital staff scoped to own (+global) workflows. |
| POST | `/workflows/fire` | Manual fire `{event, hospital_id?, payload?}` with fresh correlation ID. |

`services/workflows.py` (2): `ensure_defaults(hospital_id)` (seed catalog on hospital approval), `fire_event(event, hospital_id, payload, corr)` (match active workflows → execute steps → `WorkflowExecution` rows + notifications/questionnaire assignment; returns `{matched, failed}`).

Models: `Workflow{hospital_id nullable, name, trigger_event, steps_json, is_active}`, `WorkflowExecution{workflow_id, status[running|completed|failed], trigger_ref, correlation_id, error}`.

---

## 10. Notifications + Ops/Dashboards — `notifications.py` (1) + `ops.py` (13)

### Notifications (1)

`GET /notifications` — role-scoped inbox (patient/doctor→own `user_id`; hospital_admin→own `hospital_id`), latest 100 `{kind,title,body,status,channel,at}`. Writes happen server-side via `helpers.notify()` (booking, approval, workflow steps, questionnaire events) — no client POST.

Model: `Notification{user_id?, hospital_id?, kind, title, body, status, channel}`.

### Dashboards (4)

| Path | Who | Content |
|---|---|---|
| `GET /dashboard/platform` | platform_admin | hospital counts by status, pending applications, doctors, patients, appointments, confirmed, running workflows, audit events |
| `GET /dashboard/hospital` | hospital_admin (+platform w/ `hospital_id`) | appointments/confirmed/cancelled, doctors, pending questionnaires, notifications |
| `GET /dashboard/doctor` | doctor | today/upcoming/completed counts, questionnaires due (own appointments) |
| `GET /dashboard/patient` | patient | next upcoming visit `{id,starts_at,status,doctor}`, total, questionnaires due |

### Observability / admin reads (5)

| Path | Who | Content |
|---|---|---|
| `GET /audit` | platform/hospital admin (tenant-scoped) | latest 200 `AuditEvent{id,action,entity,entity_id,correlation_id,at}` |
| `GET /ops/events?severity` | platform/hospital admin | latest 200 `OperationalEvent{kind,severity,message,correlation_id,at}` |
| `GET /activity` | platform/hospital admin/doctor | merged audit+ops feed (≤120, time-sorted). Doctor: only own actions / own doctor row / own appointments. |
| `GET /analytics/overview` | platform/hospital admin (tenant-scoped) | `appointments_by_status` grouping |
| `GET /mcp/tools` | any login | AI-support catalog `{tools[{name,description,idempotent}], count:31}` — listed here for completeness, consumed by AI layer |

### Patients + self-service profile (4)

| Path | Who | Content |
|---|---|---|
| `GET /patients?q` | platform/hospital admin/doctor | directory `{id,full_name,email,phone}` (max 100, name search) |
| `GET /users/me/context` / `PUT /users/me/context` | any login | `profile_svc.get_prefs/update_prefs` — communication/channel preferences |
| `GET /users/me/profile` | any login | own identity + patient contact block (patient role). Email shown but immutable. |
| `PATCH /users/me` | any login | self edit: `full_name` (+ patient `phone/dob/gender/address/home_lat/lng` with range validation). Email locked. Syncs `users` + `patients` rows. |

Other `services/profile_svc.py` (7): `get_my_profile, update_my_profile, get_my_dashboard, get_notifications, get_prefs, update_prefs, list_my_questionnaires` — shared by REST `ops.py` and MCP registry (single implementation, no duplication).

---

## 11. Service layer map (47 functions, CRUD-relevant)

| Module | Functions | Used by |
|---|---|---|
| `services/appointments_svc.py` (6) | `list_mine, get_one, get_details, create, reschedule, cancel` | REST `appointments.py` + MCP registry |
| `services/booking.py` (2) | `book_appointment, _ensure_dt` | `POST /appointments`, MCP `create_appointment` |
| `services/discovery_svc.py` (8) | `search_hospitals, search_doctors, get_doctor_details, get_hospital_details, get_hospital_info, taxonomy_list, check_availability, find_next_available` | hospital/doctor detail enrichment + MCP reads |
| `services/guards.py` (12) | `uid, scope_check, own_appointment, review_avg, jload, tokens, clean_tokens, token_match, resolve_hospital_id, resolve_doctor_id, pick_verified_slot, serialize_appointment` | every router/service (tenant, ownership, name resolution) |
| `services/helpers.py` (4) | `audit, ops, notify, transition` | every mutation (audit trail, ops events, notifications, state machine) |
| `services/profile_svc.py` (7) | `get_my_profile, update_my_profile, get_my_dashboard, get_notifications, get_prefs, update_prefs, list_my_questionnaires` | `ops.py` self-service + MCP |
| `services/questionnaire_svc.py` (4) | `get_one, submit, lookup_patient, auto_assign` | `questionnaires.py` + booking auto-assign + MCP |
| `services/reviews_svc.py` (2) | `list_reviews, create_review` | `reviews.py` + MCP |
| `services/workflows.py` (2) | `ensure_defaults, fire_event` | hospital approval, appointment/questionnaire events, `workflows.py` fire |

---

## 12. Data model (22 non-AI tables)

| Group | Tables |
|---|---|
| Identity (7) | `users, hospitals, departments, specialties, doctors, patients, user_context_prefs` |
| Scheduling (7) | `calendars, availability_rules, blocked_slots, leaves, appointment_types, appointments, appointment_history` |
| Ops (8) | `questionnaires, questionnaire_responses, workflows, workflow_executions, notifications, reviews, audit_events, operational_events` |
| AI (6, excluded from CRUD counts) | `ai_conversations, ai_messages, ai_contexts, capability_defs, capability_executions, ai_evaluations` |

Key constraints: `users.email` unique; `appointments.idempotency_key` unique; `uq_doctor_slot(doctor_id, starts_at)` + Postgres overlap exclusion (where available); questionnaire delete blocked with responses; specialty/department delete blocked with doctors; doctor deactivate blocked with upcoming appointments; appointment-type delete blocked when used.

Seed (`db/seed.py`, `SEED_ON_STARTUP`): multiple hospitals/departments/specialties/doctors/patients, working hours + rules, available/blocked/leave rows, upcoming/confirmed/cancelled/completed/failed appointments, questionnaires + responses, notifications, workflows + executions, reviews, audit/ops samples — so the app never looks empty.

---

## 13. Role × CRUD matrix (summary)

| Capability | platform_admin | hospital_admin | doctor | patient |
|---|---|---|---|---|
| Approve/reject hospitals | ✅ | apply own | ❌ | ❌ |
| Manage own departments/specialties/doctors/calendars/rules/leave/types/blocks/questionnaires/workflows | ✅ all | ✅ own hospital | own availability/profile only | ❌ |
| Book/reschedule/cancel | ✅ (any) | ✅ (own hospital) | own visits | ✅ own only |
| Complete / no-show | ✅ | ✅ | ✅ own | ❌ |
| Reviews: submit / moderate | ❌ / ✅ | ❌ / ✅ own | ❌ | ✅ own completed / ❌ |
| Dashboards | platform | hospital | doctor | patient |
| Audit / ops / analytics | ✅ all | ✅ own | activity own only | ❌ |

---

## 14. Error / status conventions (CRUD)

| Situation | Code |
|---|---|
| Validation (bad email, ISO date, `ends<=starts`, `SLOT_PAST`, bad `HH:MM`, schema violation, clinical wording) | `400` with sentence |
| No login / bad creds / inactive user / not owner / cross-tenant / wrong role | `401` / `403` (`Cross-tenant denied`, `Not your appointment`, `Only …`) |
| Missing row | `404` |
| Slot conflict / double-book loser / bad state transition / guarded delete | `409` (booking conflicts include `SLOT_TAKEN` + 3 alternatives; past slot on book is 400 `SLOT_PAST`) |

---

## 15. Test coverage (CRUD, `backend/app/tests/` + `backend/tests/`)

Unit: availability calc, slot validation, appointment state transitions, capability validation, workflow conditions, identifier mapping, idempotency, reconciliation. Integration: AI→scheduling, scheduling→appointment, appointment→EHR, EHR→verify, verify→sync, booking→workflow, workflow→notification. E2E: voice→AI→discovery→availability→booking→Mock EHR→verify→sync→questionnaire→workflow→doctor/admin views, plus ≥1 failure/recovery path. Run inside backend container; see `DOCKER.md`.

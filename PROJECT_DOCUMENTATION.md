# MediConnect — Complete Project Documentation
### Autonomous Multi-Hospital Patient Intake, Scheduling & Pre-Visit Voice Agent

> **Single source of truth for documentation + Major Project Review PPT.**
> Covers current implementation exactly as built in this repo — backend, frontend, AI, voice, Docker, testing, demo, security, limitations.
>
> | Item | Detail |
> |---|---|
> | Project name | MediConnect — AI-Native Multi-Hospital Scheduling Platform |
> | Tagline | Patient request → AI understanding → real availability → authorized action → verification → sync → questionnaire → workflow → doctor/admin visibility |
> | Repo root | `/home/koushik_korada/Desktop/healthcare` |
> | Primary docs | `README.md`, `healthcare_platform_requirements.md`, `Project2.pdf`, `docs/` (11 md + 10 diagrams + PDF) |
> | Existing PPT | `Major_Project_Review_Healthcare.pptx` (16 slides — this file is its content source) |
> | Last updated | 2026-11-23 — reflects code as it exists today |

---

## Table of Contents

1. [Executive Summary](#1-executive-summary)
2. [Problem Statement, Objectives, Scope](#2-problem-statement-objectives-scope)
3. [Users & Roles](#3-users--roles)
4. [System Architecture](#4-system-architecture)
5. [Technology Stack](#5-technology-stack)
6. [Repository Structure](#6-repository-structure)
7. [Backend — Complete Reference](#7-backend--complete-reference)
8. [Scheduling Engine & Appointment State Machine](#8-scheduling-engine--appointment-state-machine)
9. [AI Layer — LangGraph + LangChain + MCP + Voice](#9-ai-layer--langgraph--langchain--mcp--voice)
10. [EHR / External Integration — Current Status (Important)](#10-ehr--external-integration--current-status-important)
11. [Workflows, Questionnaires, Notifications, Reviews](#11-workflows-questionnaires-notifications-reviews)
12. [Frontend — Complete Reference](#12-frontend--complete-reference)
13. [Docker, Deployment & Environments](#13-docker-deployment--environments)
14. [Configuration (.env) Reference](#14-configuration-env-reference)
15. [Seed / Demo Data](#15-seed--demo-data)
16. [Testing](#16-testing)
17. [Demo Journey (5-Minute Script + Failure Demo)](#17-demo-journey-5-minute-script--failure-demo)
18. [Security, Tenant Isolation, AI Safety](#18-security-tenant-isolation-ai-safety)
19. [Observability & Audit](#19-observability--audit)
20. [Known Limitations & Future Work](#20-known-limitations--future-work)
21. [PPT Outline — Slide-by-Slide (for Review)](#21-ppt-outline--slide-by-slide-for-review)
22. [Document Map](#22-document-map)

---

## 1. Executive Summary

MediConnect is a **multi-tenant, AI-native healthcare access and operations platform**. Multiple hospitals configure services, departments, doctors, calendars, availability, questionnaires, and workflows. Patients interact **conversationally** (chat + web voice) instead of navigating departments and booking systems.

Example input:

> "I need to see a doctor for my shoulder pain sometime this week."

The AI (administrative assistant — **never diagnoses**) performs:

1. Understands administrative intent + retrieves context
2. Asks for missing info (clarification over guessing)
3. Discovers hospitals/doctors
4. Checks **real availability** from the scheduling engine (never invents slots)
5. Patient picks a slot → authorized booking capability
6. Local verification + state sync → patient confirmation
7. Auto-assigns questionnaire, fires reminder/notification workflows
8. Doctor and admins get full visibility (appointments, AI activity, workflows, audit, analytics)

**Central principle (evaluator checklist):** the AI must safely coordinate *real* actions, verify outcomes, recover from failures, and leave the platform in a correct, observable state. Depth of one reliable workflow > breadth of disconnected features.

**Current build status:** full chain works end-to-end locally via `docker compose up --build`. Voice is browser orb + Groq Whisper STT + browser TTS. External Mock-EHR connector has been **removed** in the current code — verification is local (slot revalidation + DB commit); see §10 for exact details and stale-doc warnings.

---

## 2. Problem Statement, Objectives, Scope

### 2.1 Problem
- Patients struggle to find the right hospital/doctor/slot across hospitals; phone queues and guesswork.
- Hospital operations (onboarding, calendars, blocked time, leave, questionnaires, integrations) are fragmented.
- Naive chatbots hallucinate slots and "confirm" without any external verification.
- Operations are blind: no trace from conversation → capability → scheduling → verification → sync → workflow.

### 2.2 Objectives (from PRD + Definition of Done)
1. **Multi-tenant access** — hospital onboarding lifecycle `Draft → Submitted → Under Review → Approved/Rejected` (+ corrections/suspend/reactivate); only approved hospitals publish availability.
2. **Real scheduling core** — working hours, blocks, leave, conflict locks; no double booking; revalidate immediately before booking.
3. **AI-native intake** — LangGraph orchestration + MCP capability gates; clarification over guessing.
4. **Verified booking** — idempotent booking, verify-then-confirm, unknown-outcome probing (currently local; EHR removed — §10).
5. **Voice + follow-up** — Groq Whisper STT + browser TTS orb; pre-visit questionnaires, reminders, notifications, role dashboards.

### 2.3 Scope — Existing/naive vs Proposed
| Naive approach ✕ | MediConnect ✓ |
|---|---|
| Manual phone booking, department confusion | Conversational intake + clarification + context memory |
| CRUD slot lists, no verification | Scheduling engine is single source of truth |
| Bot confirms without read-back | Capability-gated audited actions; verify → sync → confirm |
| No isolation/audit, blind retries → duplicates | Tenant isolation, idempotency keys, correlation IDs, no blind retries |
| KPI-card dashboards | Role-specific operational dashboards + AI/integration/workflow visibility |

---

## 3. Users & Roles

| Role | Login / home | Responsibilities |
|---|---|---|
| **Platform Admin** | `admin@gmail.com` / `/admin` | Approve/reject hospitals, global config, monitor platform/AI/workflows, analytics, AI eval, ops health, audit |
| **Hospital Admin** | `admin@citycare-general.org` / `/hospital` | Hospital profile, departments, specialties, doctors, calendars, availability, blocked slots, appointment types, questionnaires + builder, integrations page, workflows, notifications, reviews, analytics, activity, audit |
| **Doctor** | `doc0@example.org` / `/doctor` | Today's/upcoming/all appointments, calendar, availability + blocked time, appointment detail with pre-visit answers, activity |
| **Patient** | `aarav@example.org` / `/app` | Register/login, AI chat + voice, hospital/doctor discovery, real slot picker, book/reschedule/cancel, upcoming + history, questionnaires, preferences, profile, reviews |

Passwords: System Admin `12345`; all other demo accounts `password123`.

**Lifecycles enforced in code:**
- Hospital: `draft → submitted → under_review → approved/rejected` (+ `corrections_requested`, `suspended` → reactivate). Only `approved` can create active doctors / publish availability.
- Doctor: `invited → active → inactive/suspended`. Only `active` doctors with active calendars are bookable (seed auto-creates Calendar + rules on doctor creation).
- Appointment: `requested → pending → confirmed → rescheduled/cancelled/completed/no_show`, plus `failed`, sync-pending / reconciliation-required concepts in docs. Terminal: `cancelled/completed/no_show`. See §8 for transition table.

Tenant rule: **Hospital A can never access Hospital B's private data** — enforced server-side per query (see §18).

---

## 4. System Architecture

### 4.1 Logical layers
```
Interfaces (React SPA, voice orb, REST)
  ↓
Application / AI (FastAPI + LangGraph + MCP registry)
  ↓
Context + Capabilities (typed tools, validation, auth, audit)
  ↓
Core Services (scheduling, appointments, discovery, questionnaires, workflows)
  ↓
Scheduling (slot engine — single source of truth)
  ↓
Integration / Connectors (REMOVED in current build — local verify; interface kept swappable)
  ↓
Verification / Synchronization (local revalidate + commit; verifications: [] placeholder)
  ↓
Events / Workflows (sync execution + notifications + questionnaires)
  ↓
Data / Analytics / Observability (PostgreSQL + audit + operational events + correlation IDs)
```

### 4.2 Request path (simplified)
```
Patient browser → React (nginx :8080)
  → Backend FastAPI (:8000, exposed as :8002)
  → LangGraph 11-node graph + MCP capabilities (31 tools)
  → Scheduling / Appointment service
  → (formerly Mock-EHR — now local commit + verify)
  → Verify → Sync → Workflow → Notify
  → PostgreSQL (:5432, exposed as :5434)
```

### 4.3 Key architectural rules (enforced)
- AI never touches Postgres/EHR directly — only via typed MCP capabilities (`backend/app/ai_assistant/mcp/registry.py`).
- Slots only come from `backend/app/scheduling/engine.py` (`compute_slots` / `is_slot_free` / `validate_slot`).
- No `confirmed` without verification step (currently local `verified: True` after revalidation — §10).
- Tenant isolation per role on every query (`core/deps.py: tenant_hospital_id` + `services/guards.py`).
- Every important action audited with `correlation_id` (conversation → capability → scheduling → workflow → notification traceable).
- Long-running workflow design is documented as async; current execution is **synchronous inline** (limitation).

Diagrams: `docs/arch-diagrams/01–10.png` + `docs/ARCHITECTURE.pdf` (layers, request, booking, recovery, AI, scheduling, states, observability, voice, docker).

---

## 5. Technology Stack

| Layer | Choice (exact versions where pinned) |
|---|---|
| Frontend | React 18.3.1, Vite 6.0.3, Tailwind 3.4.17, react-router-dom 6.28.0, recharts 2.15.0, react-markdown 9.0.1 + remark-gfm 4.0.0. No axios/redux — native `fetch` wrapper. Fonts: Plus Jakarta Sans + Fraunces; brand `#1E6FF5` |
| Backend | FastAPI 0.115.6, uvicorn 0.34.0, SQLAlchemy 2.0.36, psycopg2-binary 2.9.10 + psycopg[binary] 3.2.3, Alembic 1.14.0 (installed, unused — DDL via `Base.metadata.create_all` + `IF NOT EXISTS` alters), pydantic 2.10.4, python-jose 3.3.0, passlib + bcrypt 4.0.1, httpx 0.28.1, APScheduler 3.10.4 (declared, unused), email-validator |
| AI | langchain-core 0.3.33, langchain-openai 0.2.14, langgraph 0.2.76, openai 1.66.3, langgraph-checkpoint-postgres 2.0.11. LLM tiers: **Muse Spark 1.3 primary → Mercury 2.5 → GPT-OSS-120b fallback** (all OpenAI-compatible). Fail-closed `503 ai_unavailable` if brains down |
| Voice v1 | Groq `whisper-large-v3-turbo` STT via `POST /api/v1/ai/stt`; browser `speechSynthesis` TTS; push-to-talk orb, barge-in, 2s silence auto-stop, 60s max. No telephone/streaming/server-TTS |
| Data | PostgreSQL 16-alpine, `pgdata` persistent volume |
| Infra | Docker 24+ + Compose v2, nginx proxy (AI timeout 125s), healthchecks, prod overlay. Images: `postgres:16-alpine`, `python:3.12-slim`, `node:20-alpine` (build), `nginx:alpine` (runtime) |
| Tests | pytest 8.3.4 + pytest-asyncio 0.25.0 (auto mode) + respx 0.22.0; run **inside container**: `docker compose run --rm backend pytest -q` |

Legacy/declared-but-unused keys exist in `.env.example` for Grok/XAI + OpenAI — the runtime chain is Muse Spark → Inception Mercury → Groq GPT-OSS (see §14).

---

## 6. Repository Structure

```
healthcare/
  backend/
    Dockerfile, pytest.ini, requirements.txt, start_combined.sh
    app/
      main.py                      # lifespan (migrate+seed), routers, /health
      core/  config.py, security.py (JWT/bcrypt), deps.py (auth/RBAC/tenant), correlation.py
      db/    base.py, session.py, seed.py (314 lines), exclusion.py, ehr_removal_migration.py
      models/ identity.py, scheduling.py, ops.py, ai.py   # 28 models total
      scheduling/ engine.py        # compute_slots, is_slot_free, validate_slot, VALID_TRANSITIONS
      services/ booking.py, appointments_svc.py, discovery_svc.py, reviews_svc.py,
                profile_svc.py, questionnaire_svc.py, workflows.py, helpers.py, guards.py
      api/v1/ auth.py, hospitals.py, doctors.py, scheduling.py, appointments.py,
              questionnaires.py, reviews.py, ops.py, workflows.py, notifications.py,
              ai.py, mcp.py        # ~90 routes total (83 CRUD + 6 AI + 1 MCP)
      ai_assistant/
        state/state.py             # AssistantState TypedDict (37 fields)
        graph/graph.py             # 11-node LangGraph
        nodes/ conversation, context, classification, safety, scope,
               clarification, tool_router, tool_result, human_transfer, response, memory
        mcp/ registry.py (31 tools, 593 lines), adapter.py, client.py, outcomes.py
        services/ assistant.py (run_turn), llm.py (tiered failover, 352 lines)
        orchestration.py (770 lines: catalog/plan/resolve/cards — tool-agnostic)
        prompts/system.py (ADMIN/SAFETY/ROUTER/RESPONSE/UI/CLARIFY)
        utils/dates.py, checkpointer.py (PostgresSaver → MemorySaver fallback)
      tests/ 14 test files (see §16)
      utils/photos.py
      analytics/, audit/, notifications/, workflows/, integrations/, schemas/  # empty placeholders
  frontend/
    Dockerfile, nginx.conf, vite.config.js, tailwind.config.js, vercel.json
    src/
      main.jsx, App.jsx (all routes), index.css
      api/client.js                # fetch wrapper, 20s timeout (120s for AI chat)
      context/AuthContext.jsx      # token, DEMOS[4], role-home map
      routes/guards.jsx            # Require({roles})
      layouts/Shell.jsx            # role sidebar (doctor NAV falls back to [])
      components/ui.jsx, VoiceOrb.jsx (146 lines)
      utils/speech.js (TTS), markdown.js, photos.js (Unsplash)
      pages/public/ Landing.jsx, Auth.jsx (Login/Register/Forgot/HospitalApply)
      pages/patient/ Home, Assistant (315 lines), Discovery, HospitalDetail,
                       Book, BookConfirm, Appts, SlotPicker
      pages/doctor/ Doctor.jsx (169 lines, 8 views)
      pages/hospital/ Hospital.jsx (294 lines, 13 views)
      pages/admin/ Admin.jsx (86 lines, 8 views)
  docs/
    ARCHITECTURE.md, AI_LAYER_EXPLAINED.md, APPOINTMENT_BOOKING_DETAILED.md,
    CRUD_LAYER_DETAILED.md, MCP_TOOLCHAIN_DETAILED.md, DEMO.md, VOICE.md,
    AI_USAGE.md, DOCKER.md, PROMPTS.md (200 build prompts), ARCHITECTURE.pdf,
    arch-diagrams/01–10.png
  docker-compose.yml (postgres+backend+frontend), docker-compose.prod.yml
  .env, .env.example
  README.md (219 lines), healthcare_platform_requirements.md,
  Project2.pdf, RESUME.md, Major_Project_Review_Healthcare.pptx
```

> Note: there is **no `mock-ehr/` directory and no `mock-ehr` compose service** in the current build. References to `:8001` in README/DOCKER/ARCH docs are stale — see §10.

---

## 7. Backend — Complete Reference

### 7.1 Entry point
- `app/main.py` (63 lines): lifespan runs column-ensure + `ensure_ehr_removed` + seed (`SEED_ON_STARTUP`), mounts all routers under `/api/v1`, exposes `GET /health`.
- `start_combined.sh`: `uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}` (single server).

### 7.2 Config / auth / deps
- `core/config.py: Settings` — all env keys (see §14 table).
- `core/security.py` — bcrypt hash, jose JWT HS256, `create_token(sub, role, hospital_id)`, expiry 1440 min.
- `core/deps.py` — `get_current_user` (Bearer → DB user, `is_active` check), `require_roles(*roles)`, `tenant_hospital_id(user, claimed)`: platform_admin passthrough; hospital_admin/doctor locked to own `hospital_id` else `403 Cross-tenant denied`.
- `services/guards.py` — shared REST+MCP scoping: `scope_check / own_appointment / resolve_* / serialize_appointment`.

### 7.3 Database models (28 tables)
**Identity (`models/identity.py`):**
- `User(id, email unique, password_hash, role[platform_admin|hospital_admin|doctor|patient], full_name, hospital_id→hospitals, doctor_id→doctors, patient_id→patients, is_active)`
- `Hospital(id, name, slug unique, status[draft|submitted|under_review|approved|rejected|suspended|corrections_requested], address, city, latitude/longitude Float, phone, contact_email, operating_hours JSON-str, services JSON-str, cover_url, review_notes)`
- `Department(id, hospital_id, name, description)`
- `Specialty(id, hospital_id nullable→global, name, description)`
- `Doctor(id, hospital_id, department_id, specialty_id, name, photo_url, qualifications, experience_years, languages JSON, consultation_types JSON, duration_minutes, status[invited|active|inactive|suspended], rating)`
- `Patient(id, user_id, full_name, email, phone, dob, gender, address, home_lat/lng, home_hospital_id)`
- `UserContextPref(id, user_id unique, prefs JSON, clinical_notes)`

**Scheduling (`models/scheduling.py`):**
- `Calendar(id, hospital_id, doctor_id, name, is_active, working_hours JSON mon–sun, timezone)`
- `AvailabilityRule(id, calendar_id, weekday 0=Mon, start_time HH:MM, end_time, slot_minutes, appointment_type_id, is_active)`
- `BlockedSlot(id, calendar_id, starts_at, ends_at, reason)`
- `Leave(id, doctor_id, starts_at, ends_at, reason)`
- `AppointmentType(id, hospital_id, name, duration_minutes, modes JSON, is_active)`
- `Appointment(id, hospital_id, doctor_id, patient_id, calendar_id, appointment_type_id, starts_at, ends_at, status, mode, reason, idempotency_key unique, correlation_id, conversation_id)` + `UniqueConstraint(doctor_id, starts_at)` + Postgres exclusion `excl_doctor_no_overlap` (gist tstzrange, only pending/confirmed/rescheduled)
- `AppointmentHistory(id, appointment_id, from_status, to_status, actor, note, correlation_id)`

**Ops (`models/ops.py`):** `Questionnaire`, `QuestionnaireResponse(status assigned|in_progress|completed)`, `Workflow`, `WorkflowExecution(status running|completed|failed|scheduled|retried)`, `Notification(channel in_app, status queued|sent|failed)`, `AuditEvent`, `OperationalEvent(severity info|warn|error|critical)`, `Review(target doctor|hospital, rating 1–5, status approved|hidden)` + `UniqueConstraint(appointment_id, target_type)`.

**AI (`models/ai.py`):** `AIConversation`, `AIMessage(role, content, tool_name, tool_call_id, data_json card payload, latency_ms)`, `AIContext(conversational, transactional, user_ctx, workflow_state — no integration_state)`, `CapabilityDef`, `CapabilityExecution(status, input/output_json, idempotency_key, correlation_id)`, `AIEvaluation`.

### 7.4 API reference (≈90 routes, prefix `/api/v1`)
| File | Endpoints |
|---|---|
| `auth.py` | `POST /auth/register` (patient/hospital_admin/doctor; patient auto-creates Patient+UserContextPref), `POST /auth/login`, `GET /auth/me`, `POST /auth/password-recovery` (mock) |
| `hospitals.py` | `POST /hospitals/apply`, `POST /hospitals` (platform draft), `GET /hospitals(?status,q,city)`, `GET /hospitals/{hid}`, `GET /hospitals/{hid}/history`, `POST /hospitals/{hid}/submit`, `PATCH /hospitals/{hid}`, `POST /hospitals/{hid}/review` (submit/under_review/approve/reject/corrections/suspend/reactivate), dept/specialty CRUD |
| `doctors.py` | `GET /doctors(?hospital_id,specialty,q)`, `POST /doctors` (adopt-by-email; auto photo + Calendar + 5 rules), `GET/PATCH/DELETE /doctors/{did}` (soft-delete; blocked if upcoming), `POST /doctors/{did}/accept\|decline` |
| `scheduling.py` | `GET /availability?doctor_id&days_ahead&duration_minutes` (cap 30d/40 slots), calendars CRUD, availability-rules CRUD, leaves CRUD, appointment-types CRUD, blocked-slots CRUD (refuses overlap with active booking) |
| `appointments.py` | `POST /appointments` (past→400, conflict→409), `GET /appointments(?status,upcoming)`, `GET /appointments/{aid}` (+history; `verifications: []`), `POST /appointments/{aid}/reschedule`, `/cancel`, `/complete{to:completed/no_show}` (staff only) |
| `questionnaires.py` | `GET/POST /questionnaires`, `GET/PATCH/DELETE /questionnaires/{qid}` (≤40 Qs, clinical-word ban), `GET/POST /questionnaire-responses`, `GET /questionnaire-responses/{rid}`, `POST .../{rid}/submit` |
| `reviews.py` | `POST /reviews`, `GET /reviews`, `GET /reviews/summary(?doctor_id\|hospital_id)`, `PATCH /reviews/{rid}` (moderate) |
| `ops.py` | `GET /dashboard/platform\|hospital\|doctor\|patient`, `GET /audit`, `GET /ops/events`, `GET /activity`, `GET /analytics/overview`, `GET /patients`, `GET/PUT /users/me/context`, `GET /users/me/profile`, `PATCH /users/me` |
| `workflows.py` | `GET/POST /workflows`, `PATCH /workflows/{wid}` (catalog mode: 5 triggers, steps notify_patient/notify_doctor/assign_questionnaire/escalate, max 10), `GET /workflow-executions`, `POST /workflows/fire` |
| `notifications.py` | `GET /notifications` (role-scoped) |
| `ai.py` | `POST /ai/chat{conversation_id,message,channel}` (fail-closed 503), `GET /ai/conversations`, `GET /ai/conversations/{cid}/messages(?limit,before_id)`, `DELETE ...` (close), `POST /ai/stt` (Groq Whisper proxy, 10MB cap), `GET /ai/voice-config` |
| `mcp.py` | `GET /mcp/tools` (live registry) |

Full per-domain method tables: `docs/CRUD_LAYER_DETAILED.md`. Booking internals: `docs/APPOINTMENT_BOOKING_DETAILED.md`.

---

## 8. Scheduling Engine & Appointment State Machine

File: `backend/app/scheduling/engine.py` (132 lines).

- `compute_slots(db, doctor_id, day, duration, now)`: inactive doctor/calendar → `[]`; iterate active calendars; `_rules_for(calendar, weekday)` else `working_hours` JSON fallback; skip malformed `HH:MM`; slice by `slot_minutes`; drop `ends_at <= now`; keep only `is_slot_free`.
- `is_slot_free`: rejects past; requires active doctor + calendar; no overlapping `BlockedSlot` / `Leave` / active `Appointment(pending|confirmed|rescheduled)`; working-hours containment (rules win, else hours JSON, else allow).
- `validate_slot`: raises `SLOT_PAST` or `Slot is not available (blocked/leave/booked/hours/inactive)`.
- **Slot truth table:** active doctor + active calendar + within hours + not blocked + not on leave + not booked + type-compatible.
- **Concurrency:** `uq_doctor_slot(doctor_id, starts_at)` unique + Postgres `EXCLUDE USING gist` (`exclusion.py`, btree_gist, only active statuses, idempotent, SQLite-skipped) + pre-insert overlap check; `IntegrityError` → `SLOT_TAKEN`. `book_appointment` double-checks `validate_slot` then inserts as `pending → confirmed` via `transition` (history row + commit).
- **State machine `VALID_TRANSITIONS`:**
```
requested   → pending, cancelled, failed
pending     → confirmed, cancelled, failed
confirmed   → rescheduled, cancelled, completed, no_show
rescheduled → confirmed, cancelled, completed
failed      → requested
terminal    → cancelled, completed, no_show
```
`no-show` alias normalized to `no_show`. Every transition writes `AppointmentHistory`.

---

## 9. AI Layer — LangGraph + LangChain + MCP + Voice

### 9.1 LLM tiers (`ai_assistant/services/llm.py`, 352 lines)
- `generate(messages, system, max_tokens, tier)`; `tier=quality`: **Muse Spark 1.3 → Mercury 2.5 → GPT-OSS-120b**; `tier=speed` (memory/UI/audit chores): Mercury → GPT-OSS.
- Cached OpenAI-compatible clients; `AINotAvailable` fail-closed → API `503 ai_unavailable` (never fabricates). Helpers: `classify`, `classify_with_safety` (intent+safety in 1 call), `importance_gate`, `rewrite_summary`, `extract_entities`.

### 9.2 LangGraph (11 nodes, `ai_assistant/graph/graph.py`)
```
conversation → context → classify → safety_check → {scope | response | human_transfer}
  → scope → {clarification | response}
  → clarification → {tool_router | response}
  → tool_router → {result | response}
  → result → {tool_router | response}
  → human_transfer → response → memory → END
```
- `run_turn` binds Postgres checkpointer by `thread_id=conv-{id}` (`checkpointer.py`: PostgresSaver, fallback MemorySaver).
- Nodes: conversation (persist turn, hydrate `AI_SHORT_WINDOW` msgs), context (AIContext slices + prefs), classification (merged safety), safety (LLM verdict allow/deny/escalate, no regex), scope, clarification (LLM missing-fields + doctor-name enrichment), tool_router (LLM planner → orchestration validate → approval gate → parallel-safe batch), tool_result (parallel exec, hop cap `LLM_MAX_HOPS=5`), human_transfer, response (LLM reply + LLM UI cards → validate, fallback builder, sanitize, audit), memory (importance-gated summary+entities).

### 9.3 MCP toolchain (`ai_assistant/mcp/` + `orchestration.py` 770 lines)
Chain: `Router → Orchestration → Adapter → Registry → Client → Result` (see `docs/MCP_TOOLCHAIN_DETAILED.md`).

**31 capabilities** (`registry.py: CAPABILITIES`):
```
search_hospitals, search_doctors, get_doctor_details, get_hospital_details,
check_availability, lookup_patient, get_appointment, create_appointment,
reschedule_appointment, cancel_appointment, get_questionnaire, submit_questionnaire,
send_notification, start_workflow, get_context, update_preferences, transfer_to_human,
get_reviews, list_my_appointments, list_my_questionnaires, get_notifications,
find_next_available, get_hospital_info, list_specialties, list_departments,
list_appointment_types, get_appointment_details, submit_review, get_my_profile,
update_my_profile, get_my_dashboard, list_questionnaires
```
- Each: `TOOL_SCHEMAS` (required/int args), `TOOL_POLICIES` (only `cancel_appointment` needs approval; retryable/timeout/parallel_safe flags), `TOOL_ACTIONS` UI templates. `APPOINTMENT_SCOPED_TOOLS` guard.
- `invoke()` audits every call to `CapabilityExecution`. `adapter.py` validates (missing/unsupported/invalid), `client.py` applies 25s timeout → `pending`, `outcomes.py: derive_outcome` yields 8 outcomes (success/failed/partial/empty/missing/unsupported/pending/unverified).
- `orchestration.py` is fully generic (no hardcoded tool names): catalog → `validate_plan/ready_steps` → `resolve_args` (LLM args > `$prev/$step` refs > transactional entities > history candidates > JWT patient_id > verified slots; same-name doctors disambiguated by hospital) → `needs_approval/timeout_for` → `is_proven_result` (verified or id+success) → cards/actions.

### 9.4 Prompts & dates
- `prompts/system.py`: ADMIN / SAFETY / ROUTER (`__CATALOG__` placeholder, direct/compose/unavailable, `$refs`, spelling repair, verified slots) / RESPONSE (outcome-gated claims, SLOT_TAKEN/PAST handling) / UI_SCHEMA / CLARIFY.
- `utils/dates.py: normalize_global` — LLM `date_iso/days/time_window` → router args, ISO-only fallback.

### 9.5 Voice v1
- `POST /ai/stt` proxies Groq `whisper-large-v3-turbo` (10MB cap, 429/401 passthrough, never logs audio); `GET /ai/voice-config` exposes availability.
- Frontend: `VoiceOrb.jsx` (MediaRecorder webm/opus → POST STT → transcript; 60s max, 2s silence auto-stop via Analyser, 800-byte guard, barge-in cancels TTS) + `utils/speech.js` (browser `speechSynthesis` only, voice pick, 190-char chunking, mute persisted) + `Assistant.jsx` (chat UI, `expectVoiceReply` → speaks only voice-initiated turns).
- Targets sub-2s normal turns; 120s fetch timeout + 125s nginx proxy for long AI turns. No telephone/streaming/server-TTS (documented v2: `POST /ai/tts`).
- Full voice spec: `docs/VOICE.md`.

---

## 10. EHR / External Integration — Current Status (Important)

> **The external Mock-EHR connector has been DELETED in the current implementation.** Design docs still describe it — read this section carefully before the review so you state the truth.

| Claim | Reality today |
|---|---|
| Separate Mock-EHR service on `:8001` | **Does not exist.** No `mock-ehr/` dir, no compose service, backend starts API only. `README`/`DOCKER`/`ARCHITECTURE` references to `:8001` / `MOCK_EHR_URL` are **stale** |
| `app/integrations/` connector | **Empty directory** (placeholder) |
| `verified: true` on booking | Means **local verification**: slot revalidated + row committed + history written. NOT an external read-back |
| `GET /appointments/{id}` → `verifications` | Returns `"verifications": []` stub (`appointments.py`, `appointments_svc.py`) |
| Failure injection `?fail=timeout` / `simulate=timeout_after_create` | Described in old `DEMO.md`; **no such code path** today. `FAILURE_INJECTION_RATE` env is dead |
| Recovery demo | Local equivalents exist (idempotent replay, `SLOT_TAKEN`, overlap rejection — see tests); old "Probe EHR + sync" button flow is stale |
| Reconciliation records / `healthcare_connections` tables | **Dropped** by migration |

**Removal migration** (`app/db/ehr_removal_migration.py: ensure_ehr_removed`, called in `main.py` lifespan + `seed.py`): drops columns `hospitals.{ehr_vendor,ehr_config,external_facility_id}`, `doctors.external_provider_id`, `patients.external_patient_id`, `appointments.{external_appointment_id,integration_status}`, `ai_contexts.integration_state`; drops tables `integration_verifications, reconciliation_records, integration_operations, external_id_maps, healthcare_connections`. Existence-checked, idempotent, never raises. Tested by `test_ehr_removal_migration.py`.

**What to say in review (honest):** "Verification in this build is local and synchronous — revalidate slot, commit with idempotency + exclusion constraints, write history/audit, then confirm. The connector interface is kept swappable so a real/Mock EHR can be reintroduced behind the same capability boundary without touching AI logic." Future work: reintroduce connector + read-back verify + probe-by-idempotency + reconciliation dashboard.

---

## 11. Workflows, Questionnaires, Notifications, Reviews

- **Workflows** (`services/workflows.py` + `api/v1/workflows.py`): `ensure_defaults(hospital_id)` seeds 5 triggers (`appointment.booked/cancelled/rescheduled`, `questionnaire.completed`, `hospital.approved`); `fire_event(event, hospital_id, payload, corr)` matches hospital-or-global active flows and executes steps **synchronously** (`notify_patient/notify_doctor/assign_questionnaire/escalate/notify_hospital`), recording `WorkflowExecution(running→completed|failed)`. Fired from booking, reschedule/cancel/complete, doctor creation, hospital approval, questionnaire completion. Builder is catalog-mode (fixed triggers, max 10 steps).
- **Questionnaires:** admin CRUD with strict validation (non-empty, ≤40 Qs, `id+label` required, types `yes_no/choice/multi/numeric/date/short_text/long_text/structured`, choice/multi need options, clinical-word ban on diagnos/prescrib/treatment-plan/dosage). `questionnaire_svc.auto_assign` (doctor-specific → first active; dedupe by questionnaire+appointment; booking reports `assigned|pending` partial-success). Responses `assigned → completed` via `POST /questionnaire-responses[/{rid}/submit]`.
- **Notifications** (`services/helpers.py: notify`): `Notification(user_id, hospital_id, channel=in_app, kind, title, body, status=sent|queued|failed, ref)` — immediate `sent` (no queue worker). Booking fires patient `appointment_confirmation` + doctor `new_appointment` + workflow notifies; hospital approval notifies admins. `GET /notifications` role-scoped. AI `send_notification` wraps same helper.
- **Reviews** (`services/reviews_svc.py` + `api/v1/reviews.py`): `POST /reviews{appointment_id,target_type,rating,title,body}`, `GET /reviews`, `GET /reviews/summary(?doctor_id|hospital_id)` (count/avg/dist/recent), `PATCH /reviews/{rid}` (moderate approved/hidden + response).

---

## 12. Frontend — Complete Reference

### 12.1 Stack & infra
- `package.json`: react 18.3.1, react-router-dom 6.28.0, recharts 2.15.0, react-markdown 9.0.1 + remark-gfm, vite 6.0.3, tailwind 3.4.17. No axios/redux.
- `vite.config.js`: dev `0.0.0.0:5173`, proxy `/api → http://backend:8000`. `nginx.conf`: SPA fallback + `/api/ → backend:8000` (125s timeouts for AI), `/health`, `/openapi.json`, `/docs`. `vercel.json`: SPA rewrite.

### 12.2 Data & auth
- `api/client.js` (21 lines): `BASE = VITE_API_URL || ''`, `api(path, {method, body, timeout=20000})` with Bearer `ca_token`, AbortController, throws `Error(detail||code)`.
- `context/AuthContext.jsx`: `{user, loading, login, register, logout, home}`, `DEMOS[4]`, `localStorage ca_token`, boots via `GET /auth/me`; role-home map.
- `routes/guards.jsx: Require({roles})` → spinner → `/login` → role-home → `<Shell>`. Else local `useState/useEffect` + `URLSearchParams`.
- UI kit `components/ui.jsx`: Pill, Card, PageHead, Stat, Empty, Skeleton, SideLink, Avatar, Cover, Trace, STATUS_COLORS. Photos: Unsplash-only helpers.

### 12.3 Routes (55 rows)
| Path | Role | View |
|---|---|---|
| `/`, `/login`, `/register`, `/forgot-password`, `/hospitals/apply` | public | Landing, Login, Register, Forgot, HospitalApply |
| `/app` | patient | Home (+DoctorSpotlight) |
| `/app/assistant` | patient | Assistant (chat + VoiceOrb + cards) |
| `/app/hospitals`, `/app/hospitals/:id` | patient | Hospitals, HospitalDetail |
| `/app/doctors`, `/app/doctors/:id/slots` | patient | Doctors, Slots (+SlotPicker) |
| `/app/book`, `/app/book/:id`, `/app/book/:id/confirm` | patient | BookFind, BookSlots, BookConfirm |
| `/app/upcoming`, `/app/history`, `/app/appointments/:id` | patient | Upcoming, History, Detail |
| `/app/questionnaires`, `/app/questionnaires/:id` | patient | Questionnaires, QFill |
| `/app/preferences`, `/app/profile` | patient | Prefs, Profile |
| `/doctor`, `/doctor/today`, `/doctor/upcoming`, `/doctor/appointments`, `/doctor/appointments/:id`, `/doctor/calendar`, `/doctor/availability`, `/doctor/questionnaires`, `/doctor/activity`, `/doctor/profile` | doctor | Dash, ApptList×3, ApptDetail, Calendar, Availability, DocQ, DocAct, DocProfile |
| `/hospital`, `/hospital/profile`, `/hospital/doctors`, `/hospital/doctors/:id`, `/hospital/schedules`, `/hospital/appointments`, `/hospital/questionnaires`, `/hospital/workflows`, `/hospital/notifications`, `/hospital/reviews`, `/hospital/activity`, `/hospital/analytics`, `/hospital/audit` | hospital_admin | HDash + 12 views |
| `/admin`, `/admin/applications`, `/admin/applications/:id`, `/admin/hospitals`, `/admin/doctors`, `/admin/patients`, `/admin/appointments`, `/admin/analytics`, `/admin/audit`, `/admin/ops` | platform_admin | ADash, Applications, ApplicationDetail, TablePage×5, Analytics, OpsHealth |

> Known UI gap: `Shell.jsx NAV` has no doctor links (falls back to header-only) — mention as minor polish item if asked.

### 12.4 Assistant page (demo-critical)
`pages/patient/Assistant.jsx` (315 lines): threads (`GET /ai/conversations`), messages (`GET .../messages?limit=100`, filters `role!=tool`), send (`POST /ai/chat`, 120s timeout), `expectVoiceReply` → `speakReply` only for voice turns if unmuted, mute toggle, `Bubble/TypingBubble/Actions/Options/DynamicCard/Cards` (doctors/hospitals/slots/appointment(s)/reviews/questionnaires), markdown rendering.

---

## 13. Docker, Deployment & Environments

`docker-compose.yml` (`name: careaccess`, network `care-net: bridge`):

| Service | Image | Host:Container | Healthcheck | Depends |
|---|---|---|---|---|
| `postgres` | `postgres:16-alpine` | `${POSTGRES_PORT:-5434}:5432` | `pg_isready` 10s×10 | — |
| `backend` | `careaccess-backend:local` (from `./backend/Dockerfile`: `python:3.12-slim`, `/srv`, `EXPOSE 8000`) | `${BACKEND_PORT:-8002}:8000` | `urllib /health` 20s×5 | postgres healthy; `DATABASE_URL` overridden to `postgres:5432` |
| `frontend` | `careaccess-frontend:local` (`node:20-alpine` build → `nginx:alpine` runtime) | `${FRONTEND_PORT:-8080}:80` | Dockerfile `wget 127.0.0.1 grep MediConnect` | backend |

- `restart: unless-stopped` (postgres/backend). `pgdata` volume (`careaccess-pgdata`).
- `docker-compose.prod.yml` overlay: `SEED_ON_STARTUP=false`, `ENVIRONMENT=production`, postgres ports closed (internal only).

**Commands:**
```bash
cp .env.example .env        # add MUSE_SPARK_API_KEY + INCEPTION_API_KEY + GROQ_API_KEY
docker compose up --build
docker compose up --build -d && docker compose ps && docker compose logs -f backend
docker compose down        # keep data
docker compose down -v     # fresh seed next boot
docker compose run --rm backend pytest -q
docker compose -f docker-compose.yml -f docker-compose.prod.yml up --build -d
```
- URLs: Frontend `http://localhost:8080` • Backend docs `http://localhost:8002/docs` • (stale) Mock-EHR `http://localhost:8001/health` — no such service today.
- Host needs only Docker 24+ / Compose v2, 4GB RAM, ~3GB disk, free ports 8080/8002/5434. No host Python/Node/Postgres.

---

## 14. Configuration (.env) Reference

| Key | Purpose | Default |
|---|---|---|
| `DATABASE_URL`, `POSTGRES_USER/PASSWORD/DB` | Postgres connection | `care/carepass/careplatform` |
| `JWT_SECRET`, `JWT_ALGORITHM`, `JWT_EXPIRE_MINUTES` | Auth tokens | change-me / HS256 / 1440 |
| `BACKEND_CORS_ORIGINS` | Allowed frontends | localhost ports |
| `ENVIRONMENT`, `SEED_ON_STARTUP` | Env + boot seed | dev / `true` |
| `FAILURE_INJECTION_RATE` | Dead (EHR removed) | `0.0` |
| `MUSE_SPARK_API_KEY/BASE_URL/MODEL/ENABLED` | Primary brain | `muse-spark-1.3-contributor`, `https://api.meta.ai/v1`, true |
| `INCEPTION_API_KEY/BASE_URL/MODEL` | Fallback 1 (Mercury) | `mercury-2.5`, `https://api.inceptionlabs.ai/v1` |
| `GROQ_API_KEY/BASE_URL/MODEL` | Fallback 2 + STT key | `openai/gpt-oss-120b`, `https://api.groq.com/openai/v1` |
| `GROK_API_KEY/BASE_URL/MODEL`, `XAI_API_KEY`, `OPENAI_API_KEY/MODEL` | Legacy/declared-unused | `grok-3-mini`, `gpt-4o-mini` |
| `LLM_TIMEOUT_S`, `LLM_MAX_HOPS`, `AI_SHORT_WINDOW` | AI limits | 25, 5, 5 |
| `AI_MAX_DAYS/AI_CANDIDATE_KEEP/AI_TOOL_MSG_KEEP/AI_SLOT_SCAN/AI_STEP_KEEP/AI_CARD_PAGE/AI_DAY_*` | Router tuning | 14/12/3/200/4/10/morning 5–12, afternoon 12–17, evening 17–22 |
| `STT_PROVIDER/STT_MODEL/STT_LANGUAGE` | Voice hearing | groq-whisper / whisper-large-v3-turbo / en |
| `TTS_PROVIDER` | Voice speaking | browser |
| `POSTGRES_PORT/BACKEND_PORT/FRONTEND_PORT` | Compose ports | 5434/8002/8080 |
| `USE_POSTGRES_CHECKPOINTER` | Graph memory (read via os.getenv, not Settings) | true |

Never commit `.env`. Without LLM keys, chat returns safe `503 ai_unavailable` and STT is disabled.

---

## 15. Seed / Demo Data

`app/db/seed.py: run/topup/_full_seed` — idempotent; runs on boot if `SEED_ON_STARTUP=true`; full seed if `<3 hospitals or <6 doctors`, else topup. Also ensures lat/lng columns, review uniqueness, and `ensure_ehr_removed`.

- **Taxonomy:** 8 global specialties; 3 hospitals (CityCare General ✅, Riverside Specialty ✅, Northgate Community ⏳ under_review) with hours/services/covers/coords; per approved hospital: departments (Orthopedics/Cardiology/General), hospital specialties, `hospital_admin` users, 3 appointment types, 5 default workflows, 2 questionnaires (general + ortho).
- **Doctors (7):** Maya Rao (Ortho), James Lee (Cardio), Sara Khan (Derm), Tom Becker (GenMed) + 3 Riverside; `doc{i}@example.org` logins; Mon–Fri 09–17 (Fri–15) calendars + 30-min rules; lunch block day+2 12:00; one 2-day leave; Unsplash photos.
- **Patients:** Aarav, Emily, John, Priya + logins + prefs.
- **Appointments:** 6 base (`seed-{i}`: confirmed×3, completed, cancelled, rescheduled) + history; 4 future `seed-future-{i}` confirmed (skip lunch); 1 completed questionnaire response; 6 notifications; 8 operational + audit seeds; idempotency keys prevent dupes.
- **Pipeline demo apps (5):** greenvalley/lakeside/sunrise/metro/harborview covering submitted/corrections/draft/rejected/suspended + admin users + audit trail.
- **System admin:** `admin@gmail.com / 12345` (deactivates legacy `admin@platform.org`).

---

## 16. Testing

Run: `docker compose run --rm backend pytest -q` (`pytest.ini`: `testpaths=app/tests`, `asyncio_mode=auto`, SQLite in-memory; top-level `backend/tests/` is vestigial).

| File | What it proves |
|---|---|
| `test_scheduling.py` | 6 slots 09–12, blocks respected, past never listed/bookable, leave+booking conflict, state machine, inactive doctor → empty |
| `test_ehr_recovery.py` | Local booking: confirm+verified, idempotent replay, exact double → `SLOT_TAKEN`, 15-min overlap rejected with no phantom row |
| `test_ehr_removal_migration.py` | Legacy EHR leftovers dropped idempotently; inserts work post-migration; strict NOT NULL repro of old `/ai/chat` 500 |
| `test_reliability_outcomes.py` (15 tests) | `derive_outcome` matrix, partial (questionnaire down), empty/invalid/missing, sequential wiring, concurrent same-slot single row, timeout→pending, same-key dedup, no stale `$prev`, upcoming excludes cancelled, stale args rejected, cross-patient isolation |
| `test_data_consistency.py` | DB-as-truth CRUD, failure accuracy, AI proof gate, cross-patient isolation |
| `test_appointments_upcoming.py` | Upcoming excludes terminal future visits; AI-cancel disappears |
| `test_patient_caps.py` | Generic patient executors, catalog args, stored-plan consumption, `$prev` wiring, chaining, card actions, scoped-button guard |
| `test_generic_orchestration.py` | Dummy-tool proof (zero shared-code changes); same-name-doctor hospital disambiguation |
| `test_ai_phase8.py` | Fail-closed no-keys, adapter validation, router lists all tools, 11-node graph shape, DB roundtrip |
| `test_ai_quality.py` | Date normalization, availability/history resolution, reply violation detectors, new-tool registration, LLM tiers |
| `test_llm_chain.py` | Muse→Mercury→GPT-OSS failover, all-down `AINotAvailable`, keyless tier skip |
| `test_typo_prompt.py` | Prompt-based typo tolerance (`repaired_specialty/repaired_query`), no regex tables |
| `test_user_friendly_response.py` | No tool/JSON/ID leaks in reply+cards, multi-tool sanitize, natural missing-info asks |
| `test_voice_v1.py` | Voice config defaults, STT route, missing-key 503, empty-audio 400, forbidden role, mocked success |

---

## 17. Demo Journey (5-Minute Script + Failure Demo)

**Accounts:** `admin@gmail.com / 12345` • `admin@citycare-general.org` • `doc0@example.org` • `aarav@example.org` (all `password123` except admin).

1. **Patient chat** — login as patient → AI Assistant → send *"I need to see a doctor for my shoulder pain sometime this week."* → intent trace + real doctor/slot cards → **Book** → verified confirmation with correlation ID.
2. **Voice** — same page → tap orb → speak → spoken verified reply (mute toggle; barge-in by new tap/send).
3. **Appointment** — Upcoming → details → verification badge + history timeline → questionnaire → fill conversationally.
4. **Doctor** — login `doc0` → dashboard → today → open visit → pre-visit answers.
5. **Hospital admin** — overview → schedules → AI activity → questionnaires → integrations page.
6. **Platform admin** — Applications → approve `northgate-community` → ops wall (AI/integration/workflow), audit, analytics.
7. **Failure demo (current, local):** book the same slot twice (or via two parallel calls) → second gets `SLOT_TAKEN 409`, no duplicate row; replay same `idempotency_key` → `{deduplicated: true}`. Full click path: `docs/DEMO.md`. (Old EHR timeout-probe demo in `DEMO.md`/PPT is stale — do not promise it live; describe as future work per §10.)

---

## 18. Security, Tenant Isolation, AI Safety

- **Auth:** bcrypt + JWT HS256, `is_active` check, email immutable login key.
- **RBAC:** `require_roles(*roles)` on every router; patients scoped to own `patient_id`, doctors to own `doctor_id`, hospital_admin to own `hospital_id`, platform_admin global.
- **Tenant isolation:** `tenant_hospital_id()` — hospital_admin/doctor locked to own hospital (`403 Cross-tenant denied`); all list/detail queries filter by hospital; cross-patient reads rejected (tested).
- **Secure design:** input validation everywhere (slot/hospital/questionnaire schema/clinical-word ban), no hardcoded secrets (`.env` only), audit logging, privacy-aware logging (no PHI in logs/AI context; STT never logs audio).
- **AI safety (administrative-only):** may find hospitals/doctors/appointments, book/reschedule/cancel, ask approved pre-visit questions, record responses, trigger workflows, escalate. Must NOT diagnose/prescribe/change medication/recommend treatment/assess/invent clinical info. Allowed: *"You reported chest discomfort."* Forbidden: *"You have a heart condition."* Safety is an LLM node (allow/deny/escalate) + safe refusal + `transfer_to_human`.

---

## 19. Observability & Audit

- **Correlation IDs** on conversations, capabilities, appointments, workflows, notifications, audit/operational events — one booking traceable: conversation → AI decision → capability → scheduling → verification → sync → workflow → notification.
- **AI metrics:** conversations, latency (`AIMessage.latency_ms`, `CapabilityExecution.latency_ms`), capability success/failure, escalation, usage, `AIEvaluation` table.
- **Scheduling metrics:** booking success, availability, cancellations, rescheduling, utilization (via `analytics/overview` + appointment states).
- **Workflow metrics:** running/completed/failed/retried/duration via `WorkflowExecution`.
- **Audit:** `AuditEvent` (login/access, appointment ops, patient-data access, AI actions, capability executions, config/admin actions) + `OperationalEvent(kind, severity, message, meta)` + `AppointmentHistory` + `GET /audit`, `/ops/events`, `/activity`, per-hospital history.

---

## 20. Known Limitations & Future Work

| v1 Limitation (state openly) | Future |
|---|---|
| Voice: browser orb + Groq STT + browser TTS only; no telephone/SIP, streaming, server TTS | Hosted server TTS (`POST /ai/tts`) + telephone channel reusing same graph |
| No external EHR (removed); `verified` = local; `verifications: []`; no facility/calendar sync; no reconciliation dashboard | Reintroduce swappable connector + read-back verify + probe-by-idempotency + reconciliation records |
| Notifications are DB rows only (no SMS/email/push) | SMS/email/push delivery + reminders scheduler |
| Workflows execute inline/synchronously, no delays/schedules | Async runner with delays, retries, schedules |
| Seed uses Unsplash photos + fixed demo accounts | Real media + provisioned demo tenants |
| No public deploy, TLS, backups, monitoring beyond healthchecks | Secrets manager, TLS, backups, metrics dashboards |
| Minor UI gap: doctor sidebar NAV empty | Add doctor links to `Shell.jsx NAV` |
| Stale references (`:8001`, `MOCK_EHR_*`, EHR timeout demo) in README/DOCKER/ARCHITECTURE/DEMO | Doc cleanup pass + re-add EHR demo when connector returns |

---

## 21. PPT Outline — Slide-by-Slide (for Review)

Use `Major_Project_Review_Healthcare.pptx` (16 slides); this section is the speaker-note source.

1. **Title** — MediConnect; team/roll nos, guide, college; stack line; right card shows live demo flow; open with `docker compose up --build`.
2. **Abstract** — one coherent platform not a chatbot; patient speaks → AI coordinates → real slots → verified booking → follow-up → visibility.
3. **Problem** — patient + hospital + hallucination + blind-ops pains; central principle quote.
4. **Objectives** — 5 objectives + demo success criteria box.
5. **Scope** — existing ✕ vs proposed ✓ table.
6. **Architecture** — 5 layers + request-path diagram; stress "AI only via MCP".
7. **Tech stack** — 6 cards (frontend/backend/AI+voice/EHR-status/infra/docs+tests); Docker-first message.
8. **Modules & roles** — 4 role cards + lifecycles + appointment states.
9. **AI core** — 11-node graph + 31 tools + safety example.
10. **Booking flow** — 6 steps (understand→discover→availability→book→verify/sync→follow-up) + truth table + concurrency + state machine.
11. **Voice** — pipeline, UX (barge-in/silence/mute), failure handling, honest v1 scope note; live line to say in demo.
12. **Reliability** — idempotency + exclusion + `SLOT_TAKEN` demo (current); frame old EHR-probe as roadmap (§10).
13. **Security** — access control + privacy + AI guardrails cards.
14. **Testing & status** — 4 test groups + 5-minute demo script box.
15. **Results** — seed summary + credentials + entry URLs + 3 screenshot boxes to paste.
16. **Conclusion & roadmap** — what works, honest limits, next steps, Thank You + reviewer checklist + repo/video contents.

**Reviewer checklist to invite:** real slots? verified confirm? failure with no duplicate? tenant isolation? traceable booking?

---

## 22. Document Map

| Document | What it holds |
|---|---|
| `README.md` | Overview, quickstart, env, AI/voice setup, demo accounts + script, rules, limitations, future |
| `healthcare_platform_requirements.md` | Full PRD (40 sections, development phases, submission requirements) |
| `Project2.pdf` | Concise PRD v2.0 candidate edition |
| `docs/ARCHITECTURE.md` | System bible + simple mermaid flows |
| `docs/AI_LAYER_EXPLAINED.md` | Deep AI reference (state, nodes, tools, runner, example) |
| `docs/APPOINTMENT_BOOKING_DETAILED.md` | Booking truth (no-EHR build, 3 entry paths, guards, idempotency) |
| `docs/CRUD_LAYER_DETAILED.md` | 90 routes + 47 services + role matrix + error codes |
| `docs/MCP_TOOLCHAIN_DETAILED.md` | Router→Orchestration→Adapter→Registry→Client→Result + extend guide |
| `docs/DEMO.md` | 5-min script + failure demo (⚠️ EHR parts stale) |
| `docs/VOICE.md` | Voice flow, config, Groq limits, prod fixes, v2 plan |
| `docs/AI_USAGE.md` | Plain-language AI-build story |
| `docs/DOCKER.md` | Host reqs, images, services/ports, commands (⚠️ `:8001` stale) |
| `docs/PROMPTS.md` | 200 phase-wise build prompts (dev log, not runtime) |
| `docs/ARCHITECTURE.pdf` + `arch-diagrams/` | Rendered diagrams |
| `RESUME.md` | Resume-format summary |
| This file | Complete current-state documentation + PPT source |

> **Before review:** fill Slide 1 (names/guide/college), paste 3 screenshots on Slide 15, and rehearse the honest EHR answer in §10.

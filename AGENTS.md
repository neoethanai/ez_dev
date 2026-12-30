# AGENTS.md — EzziBook Venue Booking Backend

## Stack & Tooling
- Python 3.12+, FastAPI, SQLAlchemy 2.0, PostgreSQL, Pydantic v2, Pytest.
- venv: use `.\.venv\Scripts\python.exe` for every command.
- Load all config from `.env` via `pydantic-settings`; never hardcode secrets.
- Do not install unapproved packages without asking first. Strict type hints on all functions.

## Architecture (strict 3-layer)
- `app/routers`  — HTTP/webhooks ONLY (no DB queries, no business logic).
- `app/services` — all business logic.
- `app/models`   — DB tables; `app/schemas` — Pydantic validation; `app/core` — config/security/DB.

## Token-Saving Tool Rules
1. Read target files ONCE; apply all edits in parallel via native `Edit` calls.
   Never write temporary `_fix_*.py` scripts to modify HTML/JS/CSS.
2. Never scan the whole repo; read only files explicitly mentioned or directly imported.
3. Ultra-brief responses: output only modified file names + test results (no code explanations).
4. Read `docs/DOMAIN_SPECS.md` ONLY for WhatsApp, Billing/GST, Refunds, or Admin tasks.

## Core Invariants
- Branding: `EzziBook` / `ENTRY PASS` only (never `Metro`/`METRO PASS`).
- Currency: integer paise in DB & API; Rupees `₹` in UI (`*100` submit, `/100` render).
- Timezone: `Asia/Kolkata` (IST) for `today` and passed-slot filtering.
- Schema: `ensure_schema()` is non-destructive (`ADD COLUMN IF NOT EXISTS`; never drop).
- Cache: bump `app.js?v=N` in every HTML page on shared JS changes (currently `v=46`).
- Booking UI: Playo-style category-first `/book/{slug}` (details in `docs/DOMAIN_SPECS.md`).

## Tiered Testing
- After any edit: `.\.venv\Scripts\python.exe -m pytest -q tests/test_route_smoke.py`.
- `tests/test_browser_e2e.py` runs ONLY when explicitly requested at milestone completion.
- Full suite: `.\.venv\Scripts\python.exe -m pytest -q`.

## Design Language (Playo-style, customer + staff)
- Mobile-first, crisp white cards, bordered inputs; desktop follows the same design in two columns.
- Primary actions and selected states: emerald (`emerald-600`); brand logo stays indigo.
- Selected slot tiles and court rows: solid emerald with white text and ✓; unselected: white with slate border.
- Bottom bar: cart count + "Total Cost ₹X" + round emerald → button; always visible on `< lg`.
- Owner/staff screens: check-in by booking code, today/upcoming list, quick block/unblock. Keep the same tokens.
- Redesign rule: restyle only; do not change DOM IDs, data-attributes, event handlers or API calls.

## Repo & Deployment Architecture
- **Local dev:** Windows checkout `dev_eb`, run with `.\.venv\Scripts\python.exe`, `.env`-driven (`pydantic-settings`), SQLite/Postgres-safe, `APP_ENV=dev` (all gateway/WhatsApp side effects are DRY-RUN logs).
- **Production:** DigitalOcean droplet `139.59.86.164`, repo path `/opt/ezzibook`, checkout `ezzibook_prod`, systemd unit `ezzibook.service`, HTTPS via Caddy at `https://ezzibook.in` (also `PUBLIC_BASE_URL`).
- Never reuse local paths or credentials in prod; never expose secrets from `.env` or `/admin` APIs (payment secrets are masked as `********`).

## Database Migration Rule
- Every schema change (new column/table/index) MUST be idempotent and non-destructive inside `app/core/database.py` → `ensure_schema()`, using `ADD COLUMN IF NOT EXISTS` / `CREATE ... IF NOT EXISTS`.
- NEVER drop, rename or truncate columns/tables in `ensure_schema()`; production may restart at any time and must never break or lose live data.
- New code must remain safe on rows created before the column existed (nullable columns, Python-side defaults).

## Strict Safety Invariants
1. **Never bypass `Venue.is_verified` checks.** Public booking paths (`hold_cart_slots`, `create_cart_booking`, `public_payment_options`, `switch_to_pay_at_venue`, `create_booking`) and venue listing/gates must keep honouring `is_verified`; unverified venues are frozen from public bookings (online, manual UPI, Pay at Venue) and show "Verification Pending / Bookings Opening Soon".
2. **Never remove dry-run guards.** Keep `APP_ENV` / `gateway_env` / `WHATSAPP_ACCESS_TOKEN` checks in local/sandbox/test mode so no live Cashfree AutoPay debit, outbound WhatsApp send, or production alert is triggered outside `prod`/`production` (e.g. `_renewal_offline()`, `_notify_sa_subscription_payment`, `_send_autopay_failed_notice`, `send_whatsapp_*`).
3. **Always audit Super Admin mutations.** Any new SA write endpoint must capture `before_state` and `after_state` JSON snapshots in `AdminAuditLog` (via `_record_admin_action`), and register revert support/handling when reversible.
4. Admin endpoints must call `_require_admin`; owner endpoints must enforce ownership/role; routers stay thin (no DB queries/business logic).

## Verification Command (Required before every push)
```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_route_smoke.py tests/test_gst_invoices.py tests/test_whatsapp_and_reminders.py
```
- Full suite before milestones: `.\.venv\Scripts\python.exe -m pytest -q`.
- `tests/test_browser_e2e.py` runs ONLY when explicitly requested at milestone completion.

## Feature Specs
Detailed lifecycle, business rules, SA control plane, pricing, WhatsApp, Billing/GST, Refunds and Admin specs live in `docs/DOMAIN_SPECS.md`.

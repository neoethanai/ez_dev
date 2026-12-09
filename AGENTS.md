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

## Feature Specs
Detailed rules live in `docs/DOMAIN_SPECS.md` (WhatsApp, Billing/GST, Refunds, Admin, etc.).

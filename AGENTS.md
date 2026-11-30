# Project Rules: Venue Booking Backend
- Stack: Python 3.12+, FastAPI, SQLAlchemy 2.0, PostgreSQL, Pydantic v2, Pytest.
- Architecture: 3-layer separation (`app/routers` for HTTP/webhooks, `app/services` for business logic, `app/models` for DB tables, `app/schemas` for Pydantic validation, `app/core` for config/security/DB).
- Scale & Data Rules:
  1. Separate `Venue` (owner, venue_code, lat/lng) from `Facility` (pricing, paid/free flag, category).
  2. Category-based facility quota: `Venue.max_facilities` counts distinct active `Facility.category` values (blank category counts each unit); default 3, unlock +1 for ₹500, at most 8 active units per category.
  3. Prevent double-bookings using DB unique constraints `(facility_id, slot_date, start_time)` and row-level locking.
- Coding Guardrails:
  1. Strict Python type hints on all functions.
  2. Never put DB queries or business logic inside `app/routers/`.
  3. Never hardcode secrets; load all config from `.env` via `pydantic-settings`.
  4. Do not install unapproved packages without asking first.
- Workflow: Build strictly one milestone at a time. Keep responses brief. After writing code, list exact commands to test it.

## Project conventions
- Branding: use `EzziBook` and `ENTRY PASS` only; never `Metro` or `METRO PASS`.
- Currency: store integer paise in DB and API payloads.
- Currency UI: all frontend inputs/displays in Rupees (`₹`); convert `* 100` on submit and `/ 100` on render.
- WhatsApp QR standees: strictly `https://wa.me/<91-digits>?text=Hi%20<VenueName>%20(<VenueCode>)`; no web URL fallbacks.
- Timezone: use `Asia/Kolkata` (IST) for `today` and passed-slot filtering.
- Dates: enforce `end_date >= start_date` in both UI and schemas.
- Roles: preserve `owner` role when added as `venue_staff`; scope staff to Tab 1 & Tab 2 for assigned venues only.
- Route audit: changes touching `app/static/` or `app/routers/` must pass `tests/test_route_smoke.py` (100% frontend URL + HTTP method match vs FastAPI `app.routes`).
- Solo Plan Guardrail: Block switching an owner to `SOLO` (₹699) if they have `> 1` active venue or `> 1` active facility (extra facilities must be disabled first).
- Open Games Rules: Block host self-join (by `user_id` or `phone`), and notify/sync `JOINED` participants whenever the host cancels or reschedules.
- Onboarding data: `Venue.venue_type`, `Venue.photos_json`, `Venue.house_rules` and `Facility.category` are added non-destructively with `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`; never drop columns in `ensure_schema()`.
- Guided setup: `/api/v1/venues/presets` is public; bulk unit creation is owner-only, clamps `count` to `1..8`, and takes integer paise. Owner UI shows a typo-proof category `<select>` (existing/preset/`Custom Category...`) then numbered units; Quick Bulk Add Units sorts venue-type-matched preset categories first and preselects the first match when the venue changes; `/book/{slug}` accepts `?facility_id=` and `?category=` preselection.
- Venue photos: accept JPEG/PNG/WebP up to 5 MB, max 5 per venue, resize to 1280px WebP (~quality 80, ~120KB); store only `/uploads/venues/...` URLs in PostgreSQL. `/uploads` must stay a persistent Docker volume.
- WhatsApp category step: only when a venue has at least 2 distinct non-empty active `Facility.category` values, send `SELECT_CATEGORY`; a number/name reply sends `{PUBLIC_BASE_URL}/book/{slug}?category=...` with date → time → multi-slot cart instructions. With 0 or 1 category keep the one-step booking link.
- Schedule visibility: `FacilityScheduleLog` (`facility_schedule_logs`) records bulk schedule changes; owner endpoints are `GET /api/v1/venues/{venue_id}/facilities/{facility_id}/schedule-overview`, `GET /api/v1/venues/{venue_id}/schedule-alerts`, and `POST /api/v1/venues/{venue_id}/facilities/{facility_id}/unblock-range`. Slot generate/bulk-price/block-range accept `apply_to_category` to update every active unit in the same category and append an audit entry.
- Booking cart: time-first grid (`/availability-grid`), atomic multi-slot reservation via `POST /api/v1/public/bookings/cart`, one payment, and `Booking.cart_group_code` holding the shared `BK...` code. Ticket lookup by group code renders one Combined ENTRY PASS listing every unit/date/slot and the total paid.
- Frontend cache busting: bump the `app.js?v=N` query in every HTML page whenever shared JS changes (currently `app.js?v=30`).
- Direct-to-venue payments: each `Venue` stores its own Razorpay key id/secret, UPI VPA/payee name and `payment_mode`; GET responses expose `has_razorpay_secret` and never the secret. Owner card supports one-click assisted setup via the public pricing WhatsApp number and `apply_to_all_venues`; hide a category's Bulk Edit bar when it has zero active units.
- Customer checkout: public venue/booking/cart payloads may expose only `has_razorpay`, `razorpay_key_id`, `upi_id`, `upi_payee_name` and `allow_pay_at_venue`. Razorpay orders/verification use that venue's keys and HMAC-SHA256 over `order_id|payment_id`; direct-UPI claims set `PAYMENT_CLAIMED` with a 30-minute hold and owner approve/reject via `/api/v1/venues/{venue_id}/bookings/{code}/verify-payment`. Customer UI renders a UPI QR (never a clickable `upi://pay` anchor), Copy UPI ID, `Ref: EZB-<code>`, optional 12-character UTR, and "I Have Paid" CTA; Save QR is shown only at ₹2000 or below.
- Category-level facility management: `PATCH /api/v1/venues/{venue_id}/categories/bulk-update` is owner-only; it matches active units in a category case-insensitively, takes integer paise, maps `booking_mode` ONLINE/WALK_IN/BOTH to `payment_mode`, and can pin the new price onto future `AVAILABLE` slots. Unit deletion hard-deletes only when a unit has zero real bookings; any booking history archives it and upcoming confirmed/pending bookings block removal.
- Archived units (`is_active === false`) show a prominent `btn-reactivate-facility` Reactivate button instead of Delete; it PATCHes `{ "is_active": true }`, toasts "Unit reactivated.", and refreshes venues/alerts. The inline unit Edit panel also has an Active checkbox (`is_active !== false` by default) included in its PATCH payload. `PATCH /api/v1/venues/{venue_id}/facilities/{facility_id}` is a thin alias of the owner facility-update endpoint.
- Public pages: `/terms` carries owner merchant and customer cancellation terms; owner sign-up in the shared auth modal must check those terms. `/login` is the standalone sign-in page.
- GST invoices: all Rule 46 supplier identity, state code, SAC, rate, inclusive flag, prefix and assisted-setup fee live in `PlatformPricingPlan`, edited only in `/admin`; never hardcode supplier strings or tax values in invoice rendering or tax maths. `PlatformInvoice` numbers are consecutive per Indian FY (`<PREFIX>/26-27/0001`, <= 16 chars, IST) with an atomic sequence row; intra-state splits CGST+SGST, inter-state uses IGST from live supplier vs recipient state codes, and disabled GST issues a Bill of Supply. Category quota unlock verification auto-issues one invoice; admin endpoints `GET /api/v1/admin/invoices`, `POST /api/v1/admin/invoices/manual`, `GET /api/v1/admin/invoices/export-csv` and `GET /api/v1/admin/invoices/{id}/print` are Super Admin only. Print shows Trade Name only when distinct from Legal Name; owner UI shows the live GST breakdown and assisted-setup fee.

## Mandatory Browser & Lifecycle QA Rule
- Every UI change must be verified in a **real headless Chromium browser** at both **Desktop (`1280x800`)** and **Mobile (`375x812`)** viewports, and must pass `tests/test_browser_e2e.py` before the work is considered complete.
- Setup (one-time): `.\.venv\Scripts\python.exe -m pip install playwright` and `.\.venv\Scripts\python.exe -m playwright install chromium`.
- Required checks on both `/owner` and `/book/{slug}`: zero uncaught `pageerror` events, zero `console.error` events, and (on Mobile) zero horizontal overflow (`document.documentElement.scrollWidth <= window.innerWidth`).
- Required **bidirectional lifecycle** verification for every UI change (not just the happy path):
  - `archive <-> reactivate`: a booked unit archives on Delete and the Reactivate button restores it to active.
  - `hide <-> show`: hidden/archived units disappear from public booking and reappear after reactivation.
  - `free <-> paid`: category bulk pricing converts Free (₹0) to ₹300 and back, with integer paise in DB/API and ₹ display in the UI.
- Owner and customer flows must be driven end-to-end through the actual DOM (bulk add units, bulk-edit pricing, Delete/Reactivate, slot generation, 30-day schedule strip and history; customer category -> date -> time slot -> sticky cart -> cart total), not by API seeding alone.
- Re-run `.\.venv\Scripts\python.exe -m pytest -q tests/test_browser_e2e.py` and `.\.venv\Scripts\python.exe -m pytest -q` after any change touching `app/static/` or `app/routers/`.

# EzziBook — Domain Specifications

Full feature-level rules, moved verbatim out of `AGENTS.md` to keep the system-prompt footprint small. Read this file ONLY when the task touches WhatsApp, Billing/GST, Refunds, or Admin features (see `AGENTS.md`).

## Scale & Data Rules
1. Separate `Venue` (owner, venue_code, lat/lng) from `Facility` (pricing, paid/free flag, category).
2. Category-based facility quota: `Venue.max_facilities` counts distinct active `Facility.category` values (blank category counts each unit); default 3, unlock +1 at the live platform price, at most 8 active units per category.
3. Prevent double-bookings using DB unique constraints `(facility_id, slot_date, start_time)` and row-level locking.

## Coding Guardrails
1. Strict Python type hints on all functions.
2. Never put DB queries or business logic inside `app/routers/`.
3. Never hardcode secrets; load all config from `.env` via `pydantic-settings`.
4. Do not install unapproved packages without asking first.

## Workflow
Build strictly one milestone at a time. Keep responses brief. After writing code, list exact commands to test it.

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
- WhatsApp category step: only when a venue has at least 2 distinct non-empty active `Facility.category` values, send `SELECT_CATEGORY`; a number/name reply sends `{PUBLIC_BASE_URL}/book/{slug}?category=...` with date → time → multi-slot cart instructions. With 0 or 1 category keep the one-step booking link. Booking replies use one native CTA URL button (`display_text: "Click Here"`) whose body is at most two crisp lines (`Please click the link below to book your slot at <Venue Name> 👇` + `Pick a date → time → units, pay once for your cart.`) with the Venue Code and starting price in the small footer and no raw URL in the body; a text fallback carries the URL only if the interactive send fails. The signed booking `wa_token` is single-use once a booking completes (nonce recorded in `whatsapp_link_uses`). Entry Pass messages use a separate **reusable read-only pass token** (`purpose=wa_pass_view`, 30-day expiry, never burned) scoped to the customer's phone plus the booking/cart group, so the same `?source=whatsapp&wa_token=...` link reopens `/ticket/{code}` with zero OTP until it expires. All ticket and pass links must resolve from `PUBLIC_BASE_URL` (falling back to `FRONTEND_BASE_URL`), never a hardcoded `http://localhost:8000`.
- WhatsApp navigation: a valid `<VENUE_CODE>` (e.g. `SHAKTI01`, `VN1234`) strictly scopes `last_venue_id` to that venue and exposes only its categories plus `My Passes & Refunds`; no-code returning users get 3 reply buttons (`MENU_PASSES`, `BOOK_PAST_VENUES`, `NEW_VENUE_CODE`) with refund/cancel/ticket keywords opening passes silently; brand-new users get a QR-standee/Venue Code prompt + `Need Help`; invalid codes get the exact "We couldn't find that Venue Code…" reply and history buttons when available. Never list unvisited venues; passes are capped at 10 most recent (two 5-row sections) and past venues at 5 most recent. `My Passes & Refunds` keeps raw URLs out of the body, lists up to 10 passes with venue, date, time and booking code, and follows every list with a `My Bookings` CTA URL carrying a phone-scoped pass token. Meta limits: max 3 reply buttons at <= 20 chars each, max 5 list rows per section and 10 rows total at <= 24 chars each, one CTA URL button per pass. Webhook accepts `button_reply`/`list_reply` callback IDs; `/ticket/<code>` and `/my-bookings` links use `PUBLIC_BASE_URL` (falls back to `FRONTEND_BASE_URL`).
- Schedule visibility: `FacilityScheduleLog` (`facility_schedule_logs`) records bulk schedule changes; owner endpoints are `GET /api/v1/venues/{venue_id}/facilities/{facility_id}/schedule-overview`, `GET /api/v1/venues/{venue_id}/schedule-alerts`, and `POST /api/v1/venues/{venue_id}/facilities/{facility_id}/unblock-range`. Slot generate/bulk-price/block-range accept `apply_to_category` to update every active unit in the same category and append an audit entry. Category-wide writes lock every target unit in ascending id order and slot inserts use `ON CONFLICT DO NOTHING`, so regeneration is idempotent and never 500s on duplicate slots; generation returns `created`, `skipped`, `deleted_count` plus legacy `created_count`. The owner Tab 2 `Facility` selector is the only scope control (`All <Category> (N units)` vs one unit); bulk actions have no duplicate "Apply to all units" checkboxes.
- Booking cart: time-first grid (`/availability-grid`), atomic multi-slot reservation via `POST /api/v1/public/bookings/cart`, one payment, and `Booking.cart_group_code` holding the shared `BK...` code. Ticket lookup by group code renders one Combined ENTRY PASS listing every unit/date/slot and the total paid.
- Category-first booking flow: `/book/{slug}` requires a category choice; with multiple categories show category pills first. `?category=` preselects and locks the category (other tabs hidden, `"Locked to <Category>"`). Step 2 always shows a `Selected: Thu, 3 Dec 2026` badge beside `STEP 2 · DATE`; the 6-day quick-pill strip re-bases on calendar-picked dates with the chosen pill highlighted. Carts never mix categories: switching prompts `"Clear your <Category> cart to switch to <Other>?"`. There is no facility dropdown: tapping an available time opens a Playo-style unit modal (mobile bottom sheet) showing Category · Date · Time Slot with multi-select units (`Pool Table 1 • ₹300`, lone unit auto-checked), a live total, and `Add to Cart` / `Cancel / Close` inside the sheet. Slot cards read `"1 available"` / `"N available"`. Every add shows a green toast (`"Added <unit> (<time>) to cart"`, `+N more`) with `View Cart ->`, and a persistent `🛒 Cart • <N> • ₹<Total>` badge.
- Player joins: `Facility.allow_player_joins` defaults `true` for sports (`TURF`, `POOL`, `BADMINTON`, `TENNIS`, `CRICKET`, `SPORTS`) and `false` for private categories (`CLINIC`, `DENTAL`, `MEDICAL`, `SALON`, `SPA`, `CONSULTATION`); owner-editable per unit and via category bulk update. Publish/join/leave Open Games is blocked for private units. Tickets expose `allow_player_joins` plus a names-only `participants` roster; joinable passes render `ENTRY PASS`, `Share Entry Pass on WhatsApp`, Invite/Join roster and `Join Game`/`Leave Game`, while private passes render `APPOINTMENT ENTRY PASS`, `Share Appointment Pass on WhatsApp`, and hide all join controls.
- Manual category-quota unlock: when platform Razorpay keys are absent, pay the **EzziBook Platform UPI** (`PLATFORM_UPI_ID`, never an owner UPI) via the in-app Quota Unlock Modal — no `window.confirm()`. The modal shows the live amount, offers `Copy UPI ID`, falls back to WhatsApp support when the VPA is unset, and requires a 12-35 character UTR (`^[A-Za-z0-9]{12,35}$`); `/quota-unlock/verify` rejects blank/invalid UTRs (400/422), persists it on `PaymentTransaction.manual_utr`, and increments `max_facilities` exactly once. `/api/v1/public/pricing` and `/quota-unlock/order` expose `platform_upi_id` + `support_whatsapp` for this fallback.
- Frontend cache busting: bump the `app.js?v=N` query in every HTML page whenever shared JS changes (currently `app.js?v=46`).
- Live-slot visibility gate: `app/services/availability_service.py` defines "open" as a future IST slot that is `available` (or an expired payment hold), and public surfaces only expose units with at least one open slot. `list_public_venues`, `get_public_venue_by_code`, `get_availability_grid` and the WhatsApp `active_categories`/`active_facilities_for_category` helpers all filter through it, so empty categories, dead tabs and venues with zero open slots never appear on Web or WhatsApp. `/api/v1/public/venues/{venue_slug}/next-available?category=&facility_id=` returns the earliest bookable IST date and `/book/{slug}` auto-selects it when a category or unit loads; a venue with zero upcoming slots renders one `All slots are currently booked` notice linking to `/`, while WhatsApp replies `No slots are currently open at <Venue>. Reply Hi to check other venues.` instead of a `Click Here` CTA.
- Clean header & role routing: `/` uses one 56px single-row bar (three desktop-only links; role-aware `Sign In` / `Dashboard →` / `Admin →` / `My Bookings` + `Logout`), never an `Edit Name` action in the public header (it lives inside `My Bookings`); `/owner` uses one 56px bar with brand + masked phone pill, compact `Sound` toggle and a `•••` menu (`Edit Name`, `Refresh`, `Logout`). `/auth/me` decides the post-OTP target (`ADMIN` → `/admin`, `OWNER`/`STAFF` → `/owner`, `CUSTOMER` → `/` or `/owner` for Partner Login intent), and `EZB.api()` clears stale auth and replaces to `/login?next=<path>` on an authenticated 401.
- Calm front page & reception cockpit: the hero is a light surface with one unified `venue-search` bar that live-filters venues and jumps to `/book/{code}` for a valid code, while a name/locality submit smooth-scrolls to `#explore-venues`. Public search is typo-tolerant (`difflib.SequenceMatcher` ratio >= 0.72 per query token across venue name, city, address and active categories, e.g. `sanjeevni` → `Sanjeevani`), so `list_public_venues` scores candidates in Python instead of a SQL `ILIKE`; the front page repeats the same token match client-side for instant filtering. Venue cards always read `• Live Slots` (never `✓ Verified`) and the trust card reads `Real-Time Slot Sync — Live calendars across Web & WhatsApp prevent double bookings.` The header shows exactly one role-appropriate action pair and never `Sign In` while a session token exists (`OWNER`/`STAFF` → `Dashboard →` + `Logout`, `ADMIN` → `Admin →` + `Logout`, `CUSTOMER` → `My Bookings` + `Logout`). Owner `Bookings & Payments` starts with a pinned code check-in + `+ Walk-In / Block Slot` sheet, four filter pills with `More Filters ▾`, and Today grouped as `Happening Now / Next 2 Hours`, `Later Today`, and collapsed `Completed / Past`.
- Owner mobile cockpit (<768px): hide the `Owner / Staff Portal` hero block and the horizontal KPI strip entirely, leaving one compact `Today: ₹... · N bookings` summary line (fed by `OwnerBookingsResponse.today_total_paise` / `today_count`, always today's non-cancelled rows regardless of the active ledger filter) plus a single-row scrollable tab strip, so Today's bookings sit above the fold. `+ Walk-In / Block Slot` opens a 2-step sheet: step 1 picks `Venue / Category / Unit` (grouped `<optgroup>`) + Date + available time pill(s), step 2 offers `Block Slot (Offline / Maintenance)` (no phone required, optional reason) or `Walk-In Guest` (name required, phone optional, paid-at-venue toggle).
- Logout / back-button (`bfcache`) proofing: `/owner`, `/admin`, `/login` and `/ticket/{code}` HTML responses send `Cache-Control: no-store, no-cache, must-revalidate, max-age=0` + `Pragma: no-cache`. Protected portals run an inline head guard plus `EZB`'s shared `pageshow` guard (fires on normal loads and `event.persisted` restores): without a token valid for that portal's role, hide `document.documentElement` and `location.replace('/login?next=<path>')`. Logout uses `EZB.logout()` — clear token/role/phone/name from localStorage and sessionStorage, then `location.replace('/login')` so no dashboard entry remains in history. `/login?next=` only accepts same-origin paths beginning with a single `/`.
- Bulk Edit Pricing & Rules: Paid/Free is an explicit `Keep current` / `Paid` / `Free` select (default `Keep current`); never auto-flip paid status from a price edit, and only send `is_paid_booking` when explicitly chosen.
- Booking modal: while the Playo unit-picker modal is open, hide the sidebar `Add to Cart` button; the modal's `Add to Cart` is the only add trigger.
- Refunds/disputes: `Booking` tracks `customer_refund_upi`, `refund_reference`, `refunded_at`, `refund_escalated_at`, `refund_escalation_note` (idempotent `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`). Claim UPI and customer cancel accept optional `customer_refund_upi`. Owner mark-refunded requires `refund_reference` (12-char UTR or `rfnd_...`); Razorpay-paid refunds may use `auto_razorpay_refund` via venue Razorpay credentials. Customer refund disputes are allowed for `REFUND_DUE`/`REFUNDED`/`REFUND_DISPUTED` via `POST /api/v1/public/bookings/{code}/raise-refund-dispute`; Super Admin mediates privately via `GET/POST /api/v1/admin/refund-disputes...`. Public ticket/contact privacy: expose `venue_support_phone`/WhatsApp follow-up only when refund status is `REFUND_DUE` or `REFUND_DISPUTED`; omit for normal/confirmed/closed refunded. No public refund warnings on `/book/{slug}`.
- Direct-to-venue payments: each `Venue` stores its own Razorpay key id/secret, UPI VPA/payee name and `payment_mode`; GET responses expose `has_razorpay_secret` and never the secret. Owner card supports one-click assisted setup via the public pricing WhatsApp number and `apply_to_all_venues`; hide a category's Bulk Edit bar when it has zero active units.
- Customer checkout: public venue/booking/cart payloads may expose only `has_razorpay`, `razorpay_key_id`, `upi_id`, `upi_payee_name` and `allow_pay_at_venue`. Razorpay orders/verification use that venue's keys and HMAC-SHA256 over `order_id|payment_id`; direct-UPI claims set `PAYMENT_CLAIMED` with a 30-minute hold and owner approve/reject via `/api/v1/venues/{venue_id}/bookings/{code}/verify-payment`. Customer UI renders a UPI QR (never a clickable `upi://pay` anchor), Copy UPI ID, `Ref: EZB-<code>`, optional 12-character UTR, and "I Have Paid" CTA; Save QR is shown only at ₹2000 or below.
- Category-level facility management: `PATCH /api/v1/venues/{venue_id}/categories/bulk-update` is owner-only; it matches active units in a category case-insensitively, takes integer paise, maps `booking_mode` ONLINE/WALK_IN/BOTH to `payment_mode`, and can pin the new price onto future `AVAILABLE` slots. Unit deletion hard-deletes only when a unit has zero real bookings; any booking history archives it and upcoming confirmed/pending bookings block removal.
- Archived units (`is_active === false`) show a prominent `btn-reactivate-facility` Reactivate button instead of Delete; it PATCHes `{ "is_active": true }`, toasts "Unit reactivated.", and refreshes venues/alerts. The inline unit Edit panel also has an Active checkbox (`is_active !== false` by default) included in its PATCH payload. `PATCH /api/v1/venues/{venue_id}/facilities/{facility_id}` is a thin alias of the owner facility-update endpoint.
- Public pages: `/terms` carries owner merchant and customer cancellation terms; owner sign-up in the shared auth modal must check those terms. `/login` is the standalone sign-in page. `/my-bookings` is a real GET route (never 404): a valid `?source=whatsapp&wa_token=...` lists every upcoming and past pass for that phone with 1-tap `/ticket/{code}` links, while a logged-in customer sees the same list from `/bookings/me`.
- GST invoices: all Rule 46 supplier identity, state code, SAC, rate, inclusive flag, prefix and assisted-setup fee live in `PlatformPricingPlan`, edited only in `/admin`; never hardcode supplier strings or tax values in invoice rendering or tax maths. `PlatformInvoice` numbers are consecutive per Indian FY (`<PREFIX>/26-27/0001`, <= 16 chars, IST) with an atomic sequence row; intra-state splits CGST+SGST, inter-state uses IGST from live supplier vs recipient state codes, and disabled GST issues a Bill of Supply. Category quota unlock verification auto-issues one invoice; admin endpoints `GET /api/v1/admin/invoices`, `POST /api/v1/admin/invoices/manual`, `GET /api/v1/admin/invoices/export-csv` and `GET /api/v1/admin/invoices/{id}/print` are Super Admin only. Print shows Trade Name only when distinct from Legal Name; owner UI shows the live GST breakdown and assisted-setup fee.
- Venue verification: `Venue.about_text`, `Venue.google_maps_url` and `Venue.gstin` are nullable, added non-destructively via `ALTER TABLE venues ADD COLUMN IF NOT EXISTS`, editable in owner create/edit, and shown in expanded `/admin` venue rows with `Open Google Maps ↗`, GSTIN, About and `Payout: UPI/Razorpay Ready` (computed from venue UPI/Razorpay keys, never secrets).
- Owner support inbox: `SupportTicket` (`support_tickets`) is portal-only; owners `GET/POST /api/v1/owner/support-tickets`, Super Admin `GET /api/v1/admin/support-tickets` and `PATCH /api/v1/admin/support-tickets/{id}` for private reply/reopen/resolve. No public webhook or customer exposure.
- Platform UPI: `PlatformPricingPlan.platform_upi_id` overrides `PLATFORM_UPI_ID` only when non-empty; `/api/v1/public/pricing` and quota order expose the effective VPA. `/admin` renders an editable VPA plus live QR preview, and the owner quota modal shows the same QR with `Copy UPI ID` — never an owner UPI for platform fees.
- Admin layout: use collapsible `<details>` sections with live counts — `Owners & Venues` (open), `Platform Pricing & EzziBook UPI QR`, `Owner Support Issues` (open-count badge), `GST Invoices & GSTR-1 Export`, `Venue Refund Disputes (Oversight)`.

## End-to-End Lifecycle & Product Flows

### Lifecycle Overview
```
Owner signup + create venue (is_verified=False, frozen from public bookings)
  -> accept pricing (autopay_enabled=True by default)
  -> pay upfront via Cashfree ON_DEMAND subscription (UPI AutoPay / Card e-Mandate / eNACH)
  -> PaymentTransaction status=paid_pending_qc + GST invoice issued
     (subscription_ends_at stays NULL during 24-48h QC window; SA gets dev-guarded WhatsApp alert)
  -> SA clicks Verify / Unlock in /admin (POST /admin/venues/{venue_id}/verify)
  -> Venue.is_verified=True + owner.subscription_ends_at = now + subscription_period_days
  -> Public bookings open on /book/{code} (Web + WhatsApp)

Renewal cycle:
  T-7d / T-24h AutoPay pre-debit notice (subscription_autopay_predebit_notice, exact ₹ amount)
  -> at expiry: process_subscription_autopay_renewals debits active mandates
  -> success: extend period + GST invoice + clear reminder/grace fields
  -> failure: retry every autopay_retry_interval_hours during autopay_grace_days,
     manual Pay Now fallback + WhatsApp failure notice
  -> grace lapses: venues auto-frozen (is_paid_active=False), mandate cancelled
```

### 1. Owner Onboarding & Deferred Subscription Start
- Owner signs up, creates a venue (`is_verified=False`, frozen from public bookings), and accepts the live plan price via `POST /api/v1/owner/subscription/consent` (records `accepted_pricing_plan_id`; `autopay_enabled` defaults to `True`).
- Owner pays upfront through Cashfree `ON_DEMAND` subscription (UPI AutoPay, Card e-Mandate or eNACH). Verification is `POST /api/v1/owner/subscription/verify`.
- If the owner has **no verified venue yet**, payment is saved as `paid_pending_qc` and `owner.subscription_ends_at` stays `NULL` during the 24–48 hr QC window (the ₹ amount is `owner_monthly_amount_paise`; a GST invoice is issued immediately).
- A dev-guarded WhatsApp alert is sent to SA (`ADMIN_PHONE`/`WHATSAPP_BUSINESS_NUMBER`) in prod only; local/sandbox logs `DRY-RUN SA alert`.
- SA reviews in `/admin` and clicks **Verify / Unlock** → `POST /admin/venues/{venue_id}/verify`: `Venue.is_verified=True`, all `paid_pending_qc` payments for that owner become `paid`, `subscription_ends_at = now + subscription_period_days`, reminder fields reset, `autopay_enabled=True`.
- If the owner already has a verified venue, renewal verification marks the payment `paid` and extends `subscription_ends_at` immediately (base = max(now, current end)).
- Unverify/freeze: `POST /admin/venues/{venue_id}/unverify` sets `is_verified=False` (online payments blocked; audit-logged).

### 2. Automated AutoPay Renewals, Pre-Debit Alerts & Grace Window
- AutoPay is **default-ON**; owners can opt out anytime via the toggle in `owner.html` (`POST /api/v1/owner/subscription/consent` with `autopay_enabled=false` sets `autopay_enabled=False` and marks `cashfree_mandate_status="cancelled"`). `initiate_subscription_payment` re-enables AutoPay.
- Pre-debit / renewal reminders are driven by SA settings: AutoPay owners get a heads-up at T-7d and pre-debit notice at T-24h using WhatsApp utility template `subscription_autopay_predebit_notice` (`autopay_reminder_days` default `7,1`) with the exact ₹ amount; manual-pay owners use `subscription_renewal_reminder` (`manual_reminder_days` default `10,3,1`) with Pay Now link. Each stage fires at most once per billing cycle.
- Background sweep `process_subscription_autopay_renewals` charges active Cashfree mandates (`cashfree_mandate_status="ACTIVE"` + `cashfree_subscription_id`) at `subscription_ends_at` expiry, skipping `Dev/Test`/pytest or `gateway_env != "prod"` (DRY-RUN log).
- On low-balance/mandate failure: opens `autopay_grace_ends_at = expiry + autopay_grace_days`, retries every `autopay_retry_interval_hours` (max one attempt per interval), sends WhatsApp failure notice with manual Pay Now link (`/owner?tab=billing&pay=1`).
- Manual fallback: `POST /api/v1/owner/subscription/pay` (allowed only inside `early_renewal_window_days` or when expired/pending) + `/verify`; failures persisted with reason and shown in `/api/v1/owner/invoices`.
- After grace expires unpaid: all owner venues set `is_paid_active=False` and mandate marked `cancelled` (auto-freeze).

### 3. Public Customer Booking & Unverified Venue Gate
- Unverified venues (`is_verified=False`) show `Verification Pending` + `"Bookings Opening Soon"` banner on `/book/{code}` and block **all** public bookings: online checkout, manual UPI and `Pay at Venue`. `public_payment_options` returns no Razorpay/UPI keys and `allow_pay_at_venue=False`; cart holds/booking creation/switch-to-pay-at-venue must reject unverified venues (`Venue is pending verification`).
- Verified venues (`is_verified=True`, `is_paid_active=True`) support:
  - Multi-court cart holds (`POST /api/v1/public/bookings/cart`) held for `cart_hold_minutes` (venue override `override_cart_hold_minutes` wins).
  - Online checkout with hold `checkout_hold_minutes` (venue override `override_checkout_hold_minutes`), Razorpay per-venue keys or admin-enabled manual UPI (`allow_manual_upi`).
  - `Pay at Venue` (subject to `pay_at_venue_no_show_limit`; venue override `override_no_show_limit`; customer above limit must prepay online).
  - Free-booking anti-hoarding limits (`max_free_bookings_per_day`, one active free booking per phone/unit/date).
  - WhatsApp bot deep links (`/book/{slug}?category=...&wa_token=...`) and single-use booking tokens / reusable 30-day pass tokens.
- Expired holds are released by `release_expired_reservations` using SA `cart_hold_minutes` / `checkout_hold_minutes` defaults.
- `Pay at Venue` availability is also reflected per venue/facility payment mode (`ONLINE_ONLY` / `PAY_AT_VENUE` / `BOTH`); an unverified venue can never accept a booking.

### 4. Super Admin (SA) Control Plane & Governance (`/admin`)
Only users with `role="admin"` (seeded from `ADMIN_PHONE` via `seed_admin_user`) can access SA APIs; all others get 403.

**Owners & Venues**
- KPI strip from `GET /admin/overview`: total venues, today's bookings (IST), open refund disputes, monthly SaaS MRR (paise) (`monthly_saas_mrr_paise`).
- Zero-horizontal-scroll table grouped by owner with venues, status badges, venue details (About, Google Maps, GSTIN, payout readiness).
- Actions: SA verify (`POST /admin/venues/{venue_id}/verify`) / unverify (`POST /admin/venues/{venue_id}/unverify`), owner/venue/facility suspend/restore (`PATCH /admin/owners/{id}/status`, `/admin/venues/{id}/status`, `/admin/facilities/{id}/status`), toggle manual UPI (`POST /admin/venues/{id}/manual-upi`), set owner venue cap (`PATCH /api/v1/admin/owners/{id}/max-venues`, never below current venue count).
- `Verify / Unlock` confirms identity and activates deferred subscription; `Charge Usage (AutoPay)` triggers manual/on-demand charge handling for verified AutoPay owners.
- Per-venue `Venue Rules` overrides (`GET/PATCH /api/v1/admin/venues/{venue_id}/policy-overrides`) use nullable `override_*` columns (`override_cart_hold_minutes`, `override_checkout_hold_minutes`, `override_no_show_limit`, `override_auto_unverify_threshold`, `override_auto_unverify_window_days`); `null` resets to global platform default; response returns resolved effective values.

**Platform Rules & Thresholds** (`GET/PATCH /api/v1/admin/policy-settings`, stored in `platform_settings` key-value table, clamped on read & write):

| Setting key | Default | Bounds | Plain-English meaning |
|---|---|---|---|
| `subscription_period_days` | 30 | 7–90 | Days added to owner's paid cycle on each successful payment/unlock. |
| `early_renewal_window_days` | 10 | 1–28 | How many days before expiry manual "Pay Now" reopens. |
| `autopay_grace_days` | 3 | 0–14 | Days after expiry before an unpaid AutoPay failure auto-freezes venues. |
| `autopay_retry_interval_hours` | 24 | 1–72 | Minimum hours between AutoPay debit retries during grace. |
| `autopay_reminder_days` | `7,1` | CSV ints 0–30 | Days-before-expiry pre-debit reminder milestones for AutoPay owners (T-7d, T-24h). |
| `manual_reminder_days` | `10,3,1` | CSV ints 0–30 | Days-before-expiry reminder milestones for manual-pay owners. |
| `cart_hold_minutes` | 5 | 1–60 | Minutes multi-court cart holds reserve slots before auto-release. |
| `checkout_hold_minutes` | 10 | 1–60 | Minutes an online checkout payment hold reserves slots. |
| `pay_at_venue_no_show_limit` | 2 | 1–20 | No-show count at/above which a customer must prepay online. |
| `owner_auto_unverify_threshold` | 2 | 1–20 | Owner no-show events within the window before auto-unverify action. |
| `owner_auto_unverify_window_days` | 7 | 1–90 | Rolling window (days) for owner auto-unverify threshold. |
| `default_owner_max_venues` | 3 | 1–100 | Default venue cap for owners without an explicit `max_venues`. |

**Platform Payment Gateway** (`GET/PATCH /api/v1/admin/payment-settings`)
- Fields: `cashfree_app_id`, `cashfree_secret_key`, `razorpay_platform_key_id`, `razorpay_platform_key_secret`, `gateway_env` (`sandbox` | `prod`), `platform_autopay_enabled`.
- Secrets are returned masked (`********`); submitting blank or masked values keeps stored secrets unchanged.
- `Sandbox`/`Prod` environment switch (`gateway_env`) gates live Cashfree API calls; `platform_autopay_enabled=false` pauses the AutoPay renewal sweep. `autopay_grace_days` is edited under Platform Rules.
- Other related settings: `reminder_lead_minutes` (default 180) / `reminder_template_name` (`booking_reminder_3h`) via `GET/PATCH /api/v1/admin/settings`; pricing plans via `GET/POST /admin/pricing` (aliases `/api/v1/admin/pricing`); GST/pricing plan fields (supplier identity, SAC, rates, prefix, `platform_upi_id`) only via `/admin` pricing.

**Audit Logs & 1-Click Rollback**
- Every SA mutation records `AdminAuditLog` with `admin_id`, `target_type`, `target_id`, `action`, `reason`, `before_state` JSON, `after_state` JSON.
- `/admin` shows recent actions with a `Before -> After` JSON diff viewer and revert button.
- `POST /api/v1/admin/audit-logs/{log_id}/revert` re-applies `before_state` and writes a new `revert` audit entry. Revertible pairs: `(platform, policy_settings)`, `(venue, policy_overrides)`, `(venue, verify|unverify)`, `(owner, suspend|restore)`, `(venue, suspend|restore)`, `(facility, suspend|restore)`. Non-revertible or missing snapshots return 400.

**Compliance Footer**
- Public site footer discloses sole proprietorship: `Parag Manubhai Khatri`, operating as `EzziBook`.
- `index.html` includes a `Refund & Cancellation` modal linked from the footer; `/terms` carries owner merchant and customer cancellation terms.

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

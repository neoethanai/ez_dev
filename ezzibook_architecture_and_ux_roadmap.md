markdown
# EzziBook — Production Architecture, UX/UI Review & Execution Roadmap

> **EzziBook Motto & North Star:**  
> Deliver a **safe, delightful, and trusted** booking experience for **both customers and venue partners** across **Web and WhatsApp**—with an **energetic yet calm** design, zero unnecessary redirects, and **zero middleman intervention** between customers and venues.

---

## 1. Executive Summary (Overall Maturity Rating: 7.4 / 10)

* **Backend Domain Engine (`8.5 / 10`):** Multi-industry category quotas (`max_facilities`), 8-unit safety caps, atomic multi-slot cart checkout (`cart_group_code`), CGST Rule-46 invoicing + GSTR-1 exports, WhatsApp two-step category handoff, `bfcache` logout guards, and **190 passing tests** are solid and production-grade.
* **Presentation & UX Layer (`6.2 / 10`):** Individual pages (`index.html`, `login.html`, `owner.html`, `admin.html`, `book.html`, `ticket.html`) evolved across incremental sessions with inline `<style>` blocks, sports-biased front-page copy (`"Your game, one tap away"`, `"EzziBook — Book sports venues..."`), and occasional raw browser popups.
* **Target Production Bar (`9.5 / 10`):** Unifying visual tokens (`energetic yet calm` palette), making `/` a welcoming multi-industry customer-first booking storefront + partner onboarding hub, streamlining daily owner/staff check-ins with fewer redirects, and modularizing static JS/CSS will elevate EzziBook to match Playo, District, BookMyShow, and Urban Company.

---

## 2. Core Brand Philosophy & "Energetic Yet Calm" Design System (Priority: High)

### Current Issues
* Each of the 6 HTML pages duplicates inline `<style>` blocks with slight drift in border radii (`8px` vs `12px` vs `16px`), shadows, button heights, and muted text contrast.
* Front page (`/`) uses dark sports-centric messaging (`"Your game, one tap away"`) that alienates dental clinics, salons, studios, and co-working spaces.
* Native browser `confirm()` / `alert()` popups still appear in a few secondary flows alongside custom modals and toasts.

### Unified Design Tokens (`app/static/css/tokens.css` & `app/static/css/components.css`)
* **Color Palette ("Energetic Yet Calm"):**
  * `--brand-primary`: `#4f46e5` (Energetic Indigo — primary booking & action CTAs)
  * `--brand-primary-hover`: `#4338ca`
  * `--brand-calm-teal`: `#0d9488` (Calm Trust Teal — verified badges, live slot availability, check-in confirmed)
  * `--brand-navy`: `#0f172a` (Grounded Slate/Navy — crisp headings & top app bar)
  * `--surface-canvas`: `#f8fafc` (Calm Warm Off-White page background)
  * `--surface-card`: `#ffffff` with `1px solid #e2e8f0` subtle border and `0 4px 16px rgba(15, 23, 42, 0.04)` soft elevation
  * `--text-primary`: `#0f172a` | `--text-secondary`: `#475569` (WCAG AA `>= 4.5:1` contrast)
  * `--status-success`: `#059669` | `--status-warning`: `#d97706` | `--status-danger`: `#dc2626`
* **Typography & Touch Ergonomics:**
  * Font stack: `'Plus Jakarta Sans', 'Inter', system-ui, -apple-system, sans-serif`
  * Type scale: `12px` uppercase section eyebrow, `14px` body & form inputs, `18px` card headings, `26px–36px` hero titles
  * Minimum **`44px` height** on all interactive buttons, date pills, and form inputs for effortless mobile thumb taps (`360px+`)
* **3 Standardized UI Primitives (`app/static/js/core.js`):**
  * `EZB.modal()` — responsive bottom sheet on `< 640px` mobile, centered dialog on desktop, `Esc`-closable with focus trap
  * `EZB.confirm()` — styled confirmation dialog replacing all native `window.confirm()` popups
  * `EZB.toast()` — non-blocking top-center (mobile) / bottom-right (desktop) status feedback

---

## 3. Role-by-Role User Flow & Navigation Redesign (Priority: High)

### A. Customer Flow — Seamless Discovery -> Booking -> Self-Serve Pass (Top Priority)
1. **Entry (`/` or WhatsApp QR Standee):**
   * Customer lands on `/` (or opens `{PUBLIC_BASE_URL}/book/{slug}?category=...` directly from WhatsApp).
   * Can **search by venue name, locality/city (e.g., Kharadi, Wagholi, Pune), or 6-character venue code (`VN...`)**, or click directly on **Live Verified Venues** cards.
2. **Venue Storefront & Booking (`/book/{slug}`):**
   * **Rich Venue Header:** Verified badge, photo gallery carousel + full-screen lightbox, `About Venue`, `House Rules`, clickable `Open Google Maps ↗`, and venue contact info.
   * **3-Step Frictionless Picker:** Category pills -> 14-day horizontal Date Strip -> Time Grid -> Playo-style Unit Picker Bottom Sheet -> Sticky Cart Drawer (multi-slot / multi-unit).
   * **1-Tap Payment:** Single Razorpay checkout or Direct Venue UPI QR/ID with instant confirmation.
3. **Digital Entry Pass & Self-Serve Control (`/ticket/{code}`):**
   * Scannable QR Entry Pass (`BK...` / Combined Cart Pass) with unit details, date/time, and Google Maps link.
   * **Direct Self-Serve Reschedule & Refund:** Customer can reschedule or cancel per the venue's transparent cancellation policy directly on `/ticket/{code}`—with refund status/UTR tracked transparently between customer and venue (zero EzziBook middleman intervention).

### B. Venue Owner & Counter Staff Flow — Calm, Low-Redirect Daily Cockpit
1. **Role-Aware Login (`/login` -> `/owner`):**
   * Post-OTP login inspects `/auth/me` role and routes automatically (`OWNER` / `STAFF` -> `/owner`; `ADMIN` -> `/admin` with an `Owner Dashboard` switch) — eliminating dead-end `403` screens.
   * Global `401` interceptor in `EZB.api()` redirects expired sessions cleanly to `/login?next=...`.
2. **Guided 3-Step First-Time Onboarding (For New Owners):**
   * When an owner has `0` venues or `0` slots generated, display a calm, collapsible **Quick-Start Checklist** at the top of `/owner`:
     1. *Create Your Venue Profile (Name, City, UPI/Razorpay, Photos & Maps Link)*
     2. *Add Units & Categories (1–8 units per category)*
     3. *Generate Your First 30 Days of Slots*
3. **Zero-Redirect Daily Check-In & Walk-In Workspace:**
   * Counter `STAFF` open directly on **`Bookings & Payments` -> `Today's Schedule & QR Check-In`** with a **1-tap QR Scanner / Quick Booking Code (`BK...`) Check-In bar** pinned at the top so reception staff can check in arriving guests in 2 seconds without jumping across tabs.
   * Keep category-level bulk actions (`All <Category> (<N> units)` in `Slot Calendar & Walk-ins` and `Bulk Edit Pricing & Rules` in `Venues & Facilities`) plus 1-click **`Reactivate`** on archived (`Inactive`) units.

### C. Super-Admin (`SA`) Flow — Hands-Off Platform Governance (`/admin`)
* **Zero Manual Verification Bottleneck:** Replace mandatory manual `Verify` clicks with an **Automatic 3-Condition Trust Rule** (`is_verified = True` automatically once Phone OTP is verified + Payout UPI/Razorpay is configured + About/Maps & >= 1 active unit with future slots exist). Keep manual `Verify / Unverify / Suspend` purely as an administrative override.
* **Portal-Only Support & Clean Accordions:** Collapsible `<details>` sections (*Owners & Venues*, *Platform Pricing & EzziBook UPI QR*, *Owner Support Tickets*, *GST Invoices & GSTR-1*, *Venue Dispute Oversight*).

---

## 4. Front Page (`/`) Redesign Blueprint (`app/static/index.html`) — Priority: High

1. **Fix Brand Title & Multi-Industry Identity:**
   * Update `<title>` from `"EzziBook — Book sports venues..."` to:  
     **`EzziBook — Instant Web & WhatsApp Booking for Sports, Clinics, Salons & Studios`**
   * Update hero headline from `"Your game, one tap away."` to an energetic, inclusive headline:  
     **`"Book your favorite spot in seconds — or run your venue on autopilot."`**
2. **Sticky Navigation Bar:**
   * `EB EzziBook` logo | `Explore Venues` | `How It Works` | `For Venues` | `Pricing` | **`Partner Login`** + **`List Your Venue Free`**
3. **Dual-Action Above-the-Fold Hero:**
   * **Customer Quick-Book Card:** Search by **Venue Name / Locality** OR paste a **6-character Venue Code (`VN...`)** to jump straight into live slot booking.
   * **Live Verified Venues Grid (`GET /api/v1/public/venues`):** Displays active Pune venues (photo thumbnail, category tags, Verified badge, starting price `₹...`, and **`Book Now ->`** button) so visitors can book immediately.
4. **4-Industry Showcase Tabs (Calm Interactive Switcher):**
   * Tabs for **Sports & Turfs**, **Clinics & Doctors**, **Salons & Wellness**, and **Studios & Co-Working**—showing how WhatsApp QR standees + Web Cart + QR Check-In work for each.
5. **Trust & Transparency Strip + Live Pricing Cards:**
   * Highlights: *Instant QR Entry Pass*, *Easy Self-Serve Reschedule & Refunds*, *Verified Venue Profiles & Photos*, *0% Booking Commission for Partners* (prices loaded live from `GET /api/v1/public/pricing`).

---

## 5. Production-Grade Gaps & Security Checklist

| Area | Current State | Production Requirement | Priority |
| :--- | :--- | :--- | :--- |
| **Role Routing & Session Expiry** | Manual navigation between `/login`, `/owner`, `/admin`; raw `401` errors on expired JWTs. | Auto-route by role on login; global `401` interceptor in `EZB.api()` redirecting to `/login?next=...`. | **High** |
| **Archived Unit Lifecycle** | Soft-archived units (`is_active=false`) show `Inactive` without a `Reactivate` button. | Add 1-click `Reactivate` button + `Active` checkbox in inline unit edit (`owner.html`). | **High** |
| **Public Venue Discovery API** | `/book/{slug}` requires knowing the exact slug or `VN` code. | Add lightweight `GET /api/v1/public/venues?q=...` returning active verified venues for `/` discovery. | **High** |
| **Loading, Empty & Error States** | Plain `"Loading..."` text and occasional raw error strings. | Shimmer skeleton cards for grids/tables + friendly empty states with clear action CTAs. | **Medium** |
| **Accessibility (WCAG 2.1 AA)** | Color-only pills on 30-day strip; light grey helper text. | Pair color with text/icon labels (`Open`, `Peak`, `Off`), enforce `>= 4.5:1` contrast, modal `Esc` + focus trap. | **Medium** |
Use code with caution.
| Production Security & Rate Limits | Dev OTP 000000 active when DEBUG=true. | Ensure DEBUG=false in production .env, rate-limit /auth/request-otp & /bookings/cart, enforce HTTPS + HSTS in Caddy. | High |
| Automated Browser QA | 190 HTTP/Playwright tests exist; expand Playwright coverage to /, role redirects, and archive <-> reactivate. | Enforce tests/test_browser_e2e.py (Desktop 1280x800 + Mobile 375x812) on every UI change in AGENTS.md. | High |

6. Modular Frontend Structure (Incremental Refactor)

text app/static/ ├── css/ │   ├── tokens.css        # Energetic-yet-calm colors, typography, spacing, radii │   └── components.css    # Unified navbar, cards, badges, modals, bottom sheets, skeletons ├── js/ │   ├── core.js           # EZB.api (with 401 redirect), auth/bfcache guard, EZB.modal, EZB.confirm, EZB.toast, ₹/IST formatters │   ├── owner.js          # Extracted from owner.html inline <script> │   ├── admin.js          # Extracted from admin.html inline <script> │   └── book.js           # Extracted from book.html inline <script> └── *.html                # index.html, book.html, ticket.html, owner.html, admin.html, login.html, terms.html 

7. Prioritized 5-Day Execution Roadmap

• Day 1 (Quick Wins — Brand & Front Page Overhaul):
	• Create css/tokens.css & css/components.css; fix <title> and hero copy on / (index.html) to multi-industry energetic-calm branding; add GET /api/v1/public/venues live venue discovery cards + venue code search; add 1-click Reactivate button on archived units in owner.html.
• Day 2 (Seamless Customer & Owner Flows):
	• Add role-aware post-login redirect + global 401 handler in app.js/login.html; add 3-step onboarding checklist for new owners and 1-tap QR/Code Check-In bar at the top of Bookings & Payments for reception staff; enable automatic 3-condition is_verified promotion.
• Day 3 (Modularize Frontend & Complete Playwright E2E Suite):
	• Extract inline JS from owner.html, admin.html, and book.html into js/owner.js, js/admin.js, and js/book.js; expand tests/test_browser_e2e.py to cover /, role routing, archive <-> reactivate, and mobile 375x812 layout checks.
• Day 4 (Live Webhook & Payment Sandbox Verification):
	• Connect Cloudflare Tunnel / staging HTTPS URL to Meta WhatsApp Manager + Razorpay Test Mode; run a real end-to-end WhatsApp -> /book/{slug} -> Razorpay/UPI -> /ticket/{code} -> reschedule/refund smoke test on mobile.
• Day 5 (24/7 Mumbai VPS Production Launch):
	• Deploy Docker + Caddy HTTPS stack (DEBUG=false, automated PostgreSQL backups, ./uploads persistence) and onboard first Pune partner venues.

<FollowUp>
Once you save `ezzibook_architecture_and_ux_roadmap.md` into your `dev_eb` folder, would you like the **Day-1 OpenCode `/new` prompt** to implement:
* **Unified Design Tokens + Multi-Industry Front Page (`/`) + Live Venue Discovery**
* **1-Click `Reactivate` Button for Archived Units + Role-Aware Post-Login Routing**
</FollowUp>
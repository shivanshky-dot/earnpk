# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

- **Primary end users [inferred from codebase and domain context]:** Mobile-first web users in India (`+91` numbers, INR `₹`, UPI & Bank IFSC details) completing multi-step earning tasks, claiming daily passive rewards, inviting friends via `EPK-*` referral codes, depositing via UPI QR/UTR, and playing Win Go Color Game or Live Cricket markets on smartphones.
- **Secondary users (Operators):** Platform administrators managing users, task records, withdrawal approvals, deposit UTR approvals, locked/blocked bank cards, Win Go settlement & stats, Cricket markets/bets, and global system toggles (`/admin` routes) from desktop or mobile browsers.

## Product Purpose

EarnPK Pro (`earnpk.in`) combines an INR task-earning and daily passive-income wallet with referral tiers, manual UPI deposits, bank withdrawals, Win Go color-prediction rounds (`30s` fast, `1m` standard, `3m` 3min modes), and live cricket betting under a single synchronized balance ledger. Success means users can move frictionlessly between wallet management, earning flows, and fast-paced games with crisp live state clarity, while admins can inspect telemetry and act quickly without UI lag or layout breakage.

## Positioning

Unlike standalone task walls or single-game betting pages, EarnPK Pro compounds completed task numbers into recurring daily passive claims (`tasks_completed × daily_reward_rate`) alongside live game markets backed by atomic balance checks in one unified account.

## Operating Context

- Flask server-rendered Jinja templates + JSON `fetch()` APIs hosted serverless on Vercel (`earnpk-azure.vercel.app` / `earnpk.in`) with MongoDB Atlas persistence (and local SQLite fallback).
- End-user workflows happen predominantly in mobile portrait browsers with frequent quick balance checks, countdown timers (OTP, daily claim, 30s Win Go rounds), copy/share referral actions, and tabular data on admin consoles.

## Capabilities and Constraints

- **Preserved backend & business contracts (strict user requirement):** All Flask routes, API payloads, database queries, payouts, odds, game rules, validation checks, DOM hook IDs/handlers used by JS fetches, and environment configurations must continue working identically without internal logic changes.
- **Missing asset discovered in live logs:** `/static/logo.png` is referenced across templates and currently returns `404`; a crisp brand mark PNG is needed at `static/logo.png`.
- **No invented claims:** Only surface live settings, rewards, rules, and statistics computed by the existing backend (`settings`, `user`, `/dashboard_data`, `/api/*`).
- **UI overhaul scope [inferred full-product scope from user request for a massive UI & smooth animations upgrade across the old interface]:** Auth (`/login`, `/register_user`), User Dashboard (`/`), Deposit (`/deposit`), Win Go (`/color-game`), Live Cricket (`/cricket/*`), Error pages (`/403`, `/404`, `/500`, `/banned`), and Admin console (`/admin/login`, `/admin`, `/admin/bets`, `/admin/cricket*`).

## Brand Commitments

- Brand name: **EarnPK Pro** (`earnpk.in`).
- Preserves core semantic product colors where functional meaning demands them (e.g., Red / Green / Violet in Win Go; Live / Settled / Approved / Pending / Rejected indicators) while replacing the legacy dated styling with a cohesive, ultra-smooth, modern visual system and purposeful motion.

## Evidence on Hand

- Route inventory & server logic: `app.py`, `database.py`, `mongo_adapter.py`, `cricket/*.py`.
- Live templates & styling: `templates/*.html`, `templates/admin/*.html`, `templates/cricket/*.html`, `templates/errors/*.html`, `static/style.css`.
- Known missing static asset: `static/logo.png` (observed returning 404 in Vercel runtime logs).
- Custom domain `earnpk.in` attached to Vercel project `earnpk` (`verified: true`); public DNS currently managed via Cloudflare (`marty.ns.cloudflare.com`, `tessa.ns.cloudflare.com`) pointing to legacy IP `216.24.57.1`.

## Product Principles

1. **Preserve every working mechanic:** Visual transformation elevates clarity, smoothness, and delight without altering a single payout, API payload, or form flow.
2. **State legibility under speed:** Countdown timers, live odds, wallet balances, OTP step locks, and settlement states stay unmistakably readable during fast interactions.
3. **Mobile-first fluidity, desktop precision:** Touch ergonomics and lightweight hardware-accelerated motion for mobile earners; structured scanability for admin tables.
4. **Honest hierarchy:** Only display real settings, balances, and backend telemetry—never fabricated testimonials, fake metrics, or broken placeholders.

## Accessibility & Inclusion

- High contrast on dark/tinted surfaces (WCAG AA readability for balances, countdowns, labels, and tabular figures).
- Full `prefers-reduced-motion` support so smooth animations step down gracefully without losing state visibility.
- Keyboard-accessible focus states and minimum 44px touch targets on primary interactive actions.

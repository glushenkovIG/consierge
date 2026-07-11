# Hermes Buildathon submission notes

## Live surfaces

- Product: https://www.undistracted.one/consierge/
- Verifiable funnel proof: https://www.undistracted.one/consierge/api/proof
- Track: Revenue

## Eligibility evidence

- Hermes Agent v0.18.2 is the production reasoning harness.
- The Consierge API calls Hermes' loopback OpenAI-compatible endpoint for every
  briefing and live phone turn.
- A successful first-use response records `hermes_used=true`; aggregate proof
  exposes the count as `hermes_briefings`.
- Hermes runs as the unprivileged `consierge` service user. Its public API
  toolsets are empty, so untrusted prompts cannot access the VPS terminal,
  files, browser, or scheduler.

## Four-minute demo

1. **Context (20 sec):** “Consierge is the one trusted phone call for people
   whose lives do not fit into apps. It replaces the manual work of assembling
   calendar, live conditions, and remembered priorities before a decision.”
2. **Live product:** create a fresh account, connect Google Calendar, request a
   Paris/Geneva briefing, then use **Call me**. Show the live weather source,
   connected calendar source, Hermes response, and one clear next action.
3. **Edge case:** disconnect or skip a provider and show that Consierge states
   the missing context instead of inventing access.
4. **Proof:** open `/api/proof`, the per-user activity trail, Composio connected
   accounts, AgentPhone signed webhook, and the live payment dashboard.
5. **Likely question:** “Why will an UHNWI trust this?” Answer with read-only
   defaults, explicit approval, source visibility, tenant-derived identity,
   signed webhooks, and the audit trail.

## Revenue rubric truth table

| Parameter | Product evidence | Current claim rule |
|---|---|---|
| Activated signups | Account + first completed briefing | Count only `users.activated_at`, never account rows alone |
| Live quality | Cold-user account → connect → brief → call | Demonstrate on a judge's phone |
| Revenue | €49 / 90-day Founding Access | Count only server-verified paid records |
| Waitlist | Public email form | Deduplicated from activated-account claims during presentation |
| Business impact | Less human coordination and decision-prep latency | Use interview evidence and measured time saved, not invented savings |
| Moat | Permissioned workflow state, longitudinal memory, phone habit, audit history | Show what compounds after repeated calls |

## Partner-power-up status

| Partner | Status | Evidence needed |
|---|---|---|
| Hermes (eligibility) | Live | Service status + live briefing response |
| Dodo Payments | Not integrated; no partner power-up claimed | A real Dodo transaction would be required |
| Stripe | LIVE: dedicated Product/Price (`price_1Ts1Y134Yg3URJegbAhhM7zl`, €49) + signed webhook fulfillment deployed | An independent paid transaction |
| ElevenLabs | Not integrated | Real voice work, not a decorative clip |
| Convex | Not used | SQLite is the current source of truth |
| Linkup | Not used | Open-Meteo provides live weather; this earns no Linkup power-up |
| Cloudflare | DNS/proxy only; do not claim power-up yet | A Worker/hosting/AI product must do real work |
| Wispr Flow | Manual builder evidence | Show 500+ dictated words in Wispr stats |

## Highest-ROI actions before judging

| Priority | Owner | Action | Expected scoring impact | Confidence |
|---:|---|---|---:|---:|
| 1 | Founder | ✅ Live Stripe connected (catalog + webhook deployed) — now land one independent customer payment | Direct Revenue-track proof; no Dodo partner power-up claimed | 98% rule confidence |
| 2 | Founder | Recruit 26 real users through account + first briefing | Moves signup level from L2 to L3: +20 points | 95% |
| 3 | Founder | Complete one Google connection and one actual phone call on the judge device | Protects live-quality and Hermes eligibility proof | 95% |
| 4 | Founder | Capture a 30-second call-demo clip and publish it | Cross-track distribution upside, capped at +50 | 80% |
| 5 | Founder | Ask three buyers for one-sentence pain and value evidence | Strengthens right-to-win and business impact | 85% |

Do not claim test accounts, teammate activity, checkout intent, or QA calls as
users/revenue. The production database was returned to zero after QA.

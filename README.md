# Consierge

Trusted, situationally aware, phone-first private agent for people planning a
50+ year relationship with their technology.

## What is live

- Premium mobile-first acquisition page under `/consierge/`
- Email/password accounts with scrypt hashes (PBKDF2 fallback on older runtimes) and HttpOnly sessions
- Activated-signup event only after a user completes a first live briefing
- Live weather plus optional Google Calendar / Microsoft Outlook context
- Hermes as the runtime for every briefing and phone turn
- AgentPhone callback flow with signed, replay-protected webhooks
- Stripe catalog-backed Checkout with signed, idempotent webhook fulfillment
- Privacy-safe public proof metrics and per-user audit history

## Local run

```bash
export CONSIERGE_APP_SECRET="$(openssl rand -hex 32)"
export CONSIERGE_DB="$(pwd)/consierge.sqlite3"
python3 server.py
```

The static frontend expects the API at the relative `api/` path. In production,
nginx strips `/consierge/api/` before proxying to port 8140.

## Security model

Composio entity IDs come only from authenticated server sessions. OAuth state
is signed and expires after 15 minutes. Provider tokens never enter this app.
AgentPhone webhooks require HMAC-SHA256 signatures and reject replays. Hermes is
unprivileged, loopback-only, bearer-authenticated, and has no host toolsets.
Stripe revenue is accepted only from signed Checkout events that match the
configured live price, offer, amount, currency, and authenticated Consierge user.
Signed refund and dispute events reduce public net revenue and revoke access;
merchant-won disputes restore an otherwise valid, unexpired entitlement.

## Revenue-track proof

`GET /consierge/api/proof` exposes aggregate counts and masked recent events.
An activated signup is strictly defined as account creation plus a completed
situational briefing. Revenue is counted only after a server-verified paid
checkout; a configured payment link alone is not counted.

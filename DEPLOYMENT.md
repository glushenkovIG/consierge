# Deployment and rollback

## Runtime

- Static releases: `/var/www/releases/consierge/<UTC release>/`
- Public symlink: `/var/www/html/undistracted.one/consierge`
- API code: `/opt/consierge/server.py`
- Persistent state: `/var/lib/consierge/consierge.sqlite3`
- Secrets: `/etc/consierge/*.env` (root-owned, group-readable by `consierge`)
- API: `127.0.0.1:8140` via `consierge.service`
- Hermes: `127.0.0.1:8642` via `hermes-consierge.service`
- Nginx routes: `/etc/nginx/snippets/consierge.conf`

## Health checks

```bash
curl -fsS https://www.undistracted.one/consierge/api/health
systemctl is-active consierge.service hermes-consierge.service nginx.service
```

## Static rollback

Point the public symlink at the previous timestamped release, then verify the
public HTML and API. Static rollback does not touch accounts or payments.

## API rollback

Copy a known-good `server.py` into `/opt/consierge/`, run `python3 -m
py_compile`, and restart `consierge.service`. Back up the SQLite database before
schema changes. Never copy credentials into the repository or release tree.

## Provider configuration

- Composio uses post-cutover `POST /api/v3/connected_accounts/link`, not the
  retired managed-OAuth `initiate` endpoint.
- Google and Microsoft auth config IDs live server-side.
- AgentPhone's per-agent webhook points to
  `/consierge/api/agentphone/webhook`; updating it rotates the HMAC secret, so
  update the server env and restart the API atomically.
- Stripe uses a dedicated Consierge Product and one-time Price. Store their IDs,
  the restricted/live secret key, and the signing secret for the endpoint at
  `/consierge/api/stripe/webhook` in `/etc/consierge/app.env`, then restart the
  API. Only signed live-mode payments matching that catalog price enter proof.
  Subscribe the endpoint to Checkout completion/async-payment events plus
  `charge.refunded` and `charge.dispute.*` so net revenue and access reconcile.
- `DODO_CHECKOUT_URL` remains a fallback only when Stripe is not configured.

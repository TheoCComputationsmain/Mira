# Mira

Mira is a calm, always-on digital worker. A Telegram message, WhatsApp note, email, or scheduled tick wakes one bounded serverless pass; Mira does the work while your device is off, asks [Grant](https://grant-approve.vercel.app) before anything sensitive, and exits.

- Live: <https://mira-worker.vercel.app>
- Pricing and referral ladder: <https://mira-worker.vercel.app/pricing> · <https://mira-worker.vercel.app/referrals>
- Grant receipt integration: every sensitive action returns a signed, zero-custody receipt.

## Why this shape

Vercel Hobby runs one native cron per day, so Mira uses it only for the daily Morning “While You Slept” brief. A free external scheduler (`.github/workflows/mira-tick.yml`) calls `/api/cron/tick` every five minutes. Tier intervals decide what actually executes on each pass:

| Plan | Price | Execution | Active tasks | Workers |
| --- | --- | --- | --- | --- |
| Free | ₹0 / $0 | 2 hrs/day cloud window, hourly | 3 | 1 |
| Plus | ₹299 / $15 | 24/7, every 60 min | 15 | 1 |
| Pro | ₹999 / $39 | 24/7, every 15 min | 30 | 3 |
| Max | ₹3,499 / $149 | 24/7, every 5 min | 100 | 10 |

Referral links look like `/r/{code}`. A referral counts only after a unique verified email and device plus one real background task. Milestones 20 / 50 / 100 grant one free month of Plus / Pro / Max.

## Safety model

- One idempotency key per run slot; manual runs get a fresh slot.
- Hard timeouts and a budget-bounded tick. Claimed work that cannot finish stays due for the next pass.
- Any timeout, external failure, malformed response, unverified Grant receipt, or crash moves the task to `paused_safe_hold`.
- Pending, executing, or uncertain approvals block resume so Mira never double-acts.
- A circuit breaker records a cooldown after repeated failures. A human resume explicitly clears it.
- Grant requests redact emails and secret-like fields before they leave Mira.
- No raw passwords or card data. Cashfree links are hosted by Cashfree.

## Local development

```powershell
cd Mira
python -m pip install -r requirements.txt
python -m pytest -q
uvicorn main:app --reload
```

Without a `DATABASE_URL` Mira uses SQLite (`MIRA_DB`). Tests use an isolated temp database and clear production-only env.

## Deploy

```powershell
cd Mira
vercel link --project mira-worker
vercel --prod --yes
```

Production env lives in Vercel and in the gitignored `.env.local`:

- `DATABASE_URL` — Neon pooled Postgres; Mira only creates `mira_*` tables.
- `MIRA_SESSION_SECRET`, `MIRA_HASH_SALT` — session signing and salted identity hashes.
- `CRON_SECRET` — required for `/api/cron/tick` and `/api/cron/brief`.
- `MIRA_PUBLIC_BASE_URL`, `MIRA_GRANT_BASE_URL`.
- `MIRA_EMAIL_PROVIDER=agentmail`, `AGENTMAIL_API_KEY`, `MIRA_AGENTMAIL_INBOX`, `MIRA_EMAIL_FROM`.
- Optional: Telegram/WhatsApp webhook secrets, VAPID push keys, Cashfree credentials or hosted form URLs.
- Optional: `MIRA_OPERATOR_SECRET` for the operator billing recording path.

If a channel secret is absent in production, that webhook fails closed. If Cashfree is not configured, `/checkout/{plan}` returns to pricing with a “billing is not available” notice instead of sending anyone to a dead payment page.

### Billing pattern

Mira shares Grant’s hosted-checkout model and AgentGrid’s operator-recording model:

1. `/checkout/{plan}` redirects to a fresh Cashfree Payment Link when the API is approved, or to the fixed monthly Payment Form configured in `MIRA_CASHFREE_*_MONTHLY_URL`.
2. `/v1/billing/webhook` verifies the Cashfree signature, stores the event exactly once, and activates the matching account by email.
3. A payment made before signup is claimed automatically on sign-in, or manually from `/pricing` with the Cashfree Payment ID / Order ID.
4. `/pricing` shows the signed-in account’s billing history with masked references.
5. An operator can record an external payment idempotently:

```powershell
curl -X POST https://mira-worker.vercel.app/v1/billing/operator/record `
  -H "x-mira-operator-secret: $env:MIRA_OPERATOR_SECRET" `
  -H "content-type: application/json" `
  -d '{"email":"buyer@example.com","plan":"plus","reference":"1021206","amount":299,"currency":"INR"}'
```

Repeating the same reference is a no-op. `GET /v1/billing/history` returns the same masked history as JSON.

## Scheduling

`/api/cron/tick` claims due work with `FOR UPDATE SKIP LOCKED`, polls Grant approvals, recovers interrupted runs, and defers work rather than overrunning the function budget. Point QStash, cron-job.org, or the included GitHub Action at it with:

```text
Authorization: Bearer $CRON_SECRET
```

`/api/cron/brief` runs once daily at `00:30 UTC` through Vercel’s native cron.

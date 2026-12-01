# Construction Management Platform

Software for contractors that runs a job from first contact to final payment:

```
Request  →  Quote  →  Job  →  Invoice  →  Payment
```

Each record converts into the next and carries its details forward. Clients never need an account: they get a private link to view a quote and accept it, or to view an invoice and pay it.

This repository is the open-source core of a hosted product. Some features of the hosted product are not included here.

## Features

- **Requests, quotes, jobs and invoices**, each with its own list, detail page and edit form. Edit forms work on a draft, so Cancel throws changes away.
- **Client pages**: a token-protected public page for each quote (accept, or request changes) and each invoice (pay online). The app tracks when the client opened it.
- **Payments**: Stripe Connect and PayPal for invoice payments, and receipts for paid invoices. Optional Stripe Billing if you charge for your own subscription plans.
- **Estimates** with per-category markup, formulas, revisions, templates and a price book.
- **Jobs workspace**: schedule and phases, punch list, daily logs, photos, project documents, budget, change orders and payment plans.
- **Project board** with task lists, plus a calendar and timeline.
- **Expenses and materials**, with receipts attached as files.
- **Crew and subcontractors**: timesheets, overtime rules, weekly or bi-weekly payroll approval, and wage data visible only to the owner and operations roles.
- **Business documents**: a shared library of company files.
- **Business financials and insights**: cash accounts, debts, A/R aging, revenue against expenses, and the sales funnel.
- **Organizations**: invite team members, assign roles and set permissions per area, with plans (`free`, `starter`, `pro`, `business`).
- **Offline-tolerant**: every save writes to the browser first and syncs in the background. Files wait in IndexedDB until storage has them.
- **English and Spanish** throughout, including the emails a client receives.

## Stack

| Layer | What it is |
|---|---|
| Frontend | Vanilla JavaScript single-page app with no build step: `dashboard.html` + `dashboard.css`, plus `login.html` and the public `quote.html` / `invoice.html` pages |
| Backend | FastAPI (Python 3.12). All routes are in `backend/main.py`; supporting logic is in focused modules |
| Database | Supabase: Postgres, Auth (JWT), Storage (private buckets with signed URLs), Realtime Broadcast |
| Payments | Stripe Connect, Stripe Billing, PayPal |
| Email | Resend |
| Hosting | Built for Vercel (frontend) and Railway (backend); anything that serves static files and runs `uvicorn` works |

## How it fits together

- **One JSONB document per record.** Every entity table has `id`, `user_id`, `org_id`, a few typed columns used for filtering (`status`, sequence numbers) and a `data` JSONB column that holds the whole object the browser works with. New fields go into `data`; a typed column is added only when the server must query by it.
- **Write-through sync.** `save*()` writes `localStorage` at once, then `POST /api/sync` upserts in bulk. The server checks ownership on every record, merges a job's rows and a crew member's hours instead of replacing them, never lets a stale copy undo a payment (`invoice_guard.py`), and gives out each record number only once (`number_guard.py`).
- **Auth.** Every route depends on `auth.get_current_user_id()`, which validates Supabase JWTs: ES256/RS256 through JWKS, and legacy HS256. Row Level Security (`supabase/rls.sql`) is a second layer for direct database access.
- **Multi-tenancy.** `organizations` and `org_members` carry roles and per-area permissions. A user without an organization passes the plan gates, so solo accounts work without setup.
- **Two separate Stripe integrations.** Stripe Connect moves the contractor's money: their clients paying invoices. Stripe Billing moves the platform's money: subscriptions. They have separate webhooks and secrets.
- **Live collaboration.** Teammates in one organization see each other's changes through Supabase Realtime Broadcast.

## Running it

### 1. Supabase

1. Create a project at [supabase.com](https://supabase.com).
2. In the SQL editor, run `supabase/schema.sql`, then `supabase/rls.sql`, then `supabase/realtime.sql`. `rls.sql` also creates the seven private storage buckets for files (job photos, receipts, quote, request, punch-list and project files, and business documents).

### 2. Backend

```bash
cd backend
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # fill in at least the three SUPABASE_* values
uvicorn main:app --reload   # http://localhost:8000, health check at /health
```

### 3. Frontend

The pages are static files. Before you serve them, replace the placeholders:

- `YOUR_SUPABASE_PROJECT_REF` and `YOUR_SUPABASE_ANON_KEY` in `login.html` and `dashboard.html`
- `https://api.example.com` (your backend) and `https://app.example.com` (where the pages are served) in the HTML files and `backend/.env`
- `YOUR_PAYPAL_CLIENT_ID` in `dashboard.html`, if you use PayPal

On `localhost` the dashboard calls the backend at `http://localhost:8000` automatically. Then serve the repository root, for example with `python3 -m http.server 5500`, and open `/login.html`. Add the origin you use to `EXTRA_CORS_ORIGINS` in `backend/.env`.

`privacy.html` and `terms.html` are placeholders. Replace them with your own before anyone else uses your copy.

### 4. Payments and email (optional)

See `docs/` for Stripe Connect, Stripe subscriptions and PayPal setup. Email needs a Resend API key and a verified sending domain.

## Tests

```bash
cd backend
pip install -r requirements-dev.txt
pytest -q
```

Some tests run the real functions from `dashboard.html` in Node, so Node.js must be installed. CI (`.github/workflows/ci.yml`) runs the suite and a boot check on every push.

## License

[GNU Affero General Public License v3.0](LICENSE). If you run a modified version as a network service, you must offer its source code to that service's users.

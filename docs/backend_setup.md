# Workflow: Backend Setup (Free Tier Stack)

## Stack Summary
| Layer | Service | Free Tier | Cost at Scale |
|-------|---------|-----------|---------------|
| Auth + Database | Supabase | 500MB DB, 50k MAU, 1GB storage | $25/mo Pro |
| API Backend | Railway | $5 credit/mo | ~$10–20/mo |
| Frontend Host | Vercel | Unlimited static sites | $20/mo Pro |
| File Storage | Supabase Storage | 1GB free | $0.021/GB |
| Payments | Stripe | No monthly fee | 2.9% + $0.30/txn |

**Total at launch: $0/mo** (free tier covers everything for early-stage)

---

## Step 1 — Create Supabase Project (10 min)

1. Go to https://supabase.com → **Start your project**
2. Create a new project (choose the region closest to your users)
3. Save your database password somewhere secure
4. Wait ~2 minutes for provisioning

### Run the schema

1. In Supabase Dashboard → **SQL Editor** → **New query**
2. Paste the contents of `supabase/schema.sql` → **Run**
3. Create another query, paste `supabase/rls.sql` → **Run**

### Get your keys

Go to **Settings → API**:
- **Project URL** → `SUPABASE_URL`
- **anon / public key** → `SUPABASE_ANON_KEY` (safe to expose in frontend)
- **service_role key** → `SUPABASE_SERVICE_KEY` (backend only — never expose)
- **JWT Secret** → Settings → API → JWT Settings → `SUPABASE_JWT_SECRET`

---

## Step 2 — Configure login.html

Open `login.html` and set the two constants at the top of the `<script>` section:

```javascript
var SUPABASE_URL      = 'https://your-project-ref.supabase.co';
var SUPABASE_ANON_KEY = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...';
```

Save the file. Reload it in your browser — the mode notice should switch from
"LOCAL MODE" to "CLOUD MODE".

**Test it**: Create an account. Supabase will send a confirmation email (or you
can disable email confirmation in Supabase → Auth → Settings → "Enable email
confirmations" off for development).

---

## Step 3 — Set up the FastAPI backend

### Local development

```bash
cd backend
cp .env.example .env
# Fill in SUPABASE_URL, SUPABASE_SERVICE_KEY, SUPABASE_JWT_SECRET

pip install -r requirements.txt
uvicorn main:app --reload --port 8000
```

Test: `curl http://localhost:8000/health`

### Deploy to Railway

1. Go to https://railway.app → **New Project → Deploy from GitHub repo**
2. Select this repository
3. Set the **Root Directory** to `backend/`
4. Railway auto-detects `railway.toml` and uses nixpacks
5. Add environment variables in Railway → Variables:
   - `SUPABASE_URL`
   - `SUPABASE_SERVICE_KEY`
   - `SUPABASE_JWT_SECRET`
6. Railway generates a public URL like `https://cmp-api.up.railway.app`

---

## Step 4 — Connect dashboard to backend

In `dashboard.html`, the `API_URL` constant defaults to `''` (disabled).
Set it to your Railway URL before the IIFE runs. The cleanest approach is to
add a tiny `config.js` file next to `dashboard.html`:

```html
<!-- In dashboard.html <head>, before the IIFE -->
<script>window.API_URL = 'https://cmp-api.up.railway.app';</script>
```

Or set it directly at the top of the IIFE where `API_URL` is declared:
```javascript
var API_URL = 'https://cmp-api.up.railway.app';
```

Once set, every sign-in will include a JWT `access_token` in `CURRENT_USER`.
The `apiCall()` function automatically attaches it to every backend request.

### Migrate existing localStorage data

After signing in with a cloud account, call `syncToBackend()` once to push all
existing localStorage data to Supabase:

```javascript
// Run from the browser console after signing in:
var backup = {};
uLS.ownKeys().forEach(function(k) {
  var short = k.slice(USER_NS.length);
  try { backup[short] = JSON.parse(localStorage.getItem(k)); } catch(e) { backup[short] = localStorage.getItem(k); }
});
syncToBackend(backup);
```

---

## Step 5 — Deploy frontend to Vercel

1. Go to https://vercel.com → **Add New Project → Import from GitHub**
2. Set the **Root Directory** to `/` (or `Construction Dashboard/`)
3. No build command needed — it's static HTML
4. Vercel deploys and gives you a URL like `https://app.example.com`
5. In Supabase → Auth → URL Configuration, add your Vercel URL to:
   - Site URL
   - Redirect URLs

---

## Step 6 — Enable Supabase Email Auth settings

In Supabase Dashboard → **Authentication → Providers → Email**:
- Enable Sign-ups: ON
- Confirm email: ON for production, OFF for development
- Minimum password length: 8

---

## Architecture After Setup

```
Browser (dashboard.html on Vercel)
  │
  ├── Supabase Auth JS (CDN) ──── supabase.co (auth tokens)
  │
  ├── localStorage (offline cache)
  │
  └── apiCall() ─────────────── Railway (FastAPI backend)
                                    │
                                    └── Supabase PostgreSQL (data)
```

**Data flow on save:**
1. Dashboard writes to localStorage immediately (instant, offline-safe)
2. `apiCall()` sends the same data to the backend async (non-blocking)
3. Backend validates JWT, writes to Supabase with `user_id` column
4. On next login from any device: backend data is the source of truth

---

## Cost Breakdown (Free Tier)

| Service | Free Limit | Overage |
|---------|-----------|---------|
| Supabase DB | 500MB | $0.125/GB |
| Supabase Auth | 50,000 MAU | $0.00325/MAU |
| Supabase Storage | 1GB | $0.021/GB |
| Railway | $5 credit/mo | ~$0.000463/vCPU-min |
| Vercel | Unlimited | $20/mo Pro |
| Stripe | No fee | 2.9% + $0.30/txn |

**First paid threshold**: Railway credit runs out around ~180 hrs/mo at 256MB RAM.
Upgrade to $10/mo Hobby plan for unlimited.

---

## Security Notes

- `SUPABASE_SERVICE_KEY` is **server-side only** — never put it in `login.html` or `dashboard.html`
- The anon key (`SUPABASE_ANON_KEY`) is safe to expose — Row Level Security enforces access
- RLS policies in `supabase/rls.sql` ensure users can never read each other's data, even if the API is bypassed
- JWT validation in `backend/auth.py` uses `SUPABASE_JWT_SECRET` — any forged token is rejected
- CORS in `backend/main.py` allows `*` in development — tighten to your Vercel domain before launch

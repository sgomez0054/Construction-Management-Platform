
-- Enable UUID extension (already enabled on Supabase by default)
-- CREATE EXTENSION IF NOT EXISTS "uuid-ossp";


-- ── User Settings ─────────────────────────────────────────────────────────────
-- Stores the SETTINGS object (company info, tax rate, payment prefs, etc.)
CREATE TABLE IF NOT EXISTS user_settings (
  user_id  UUID    PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
  data     JSONB   NOT NULL DEFAULT '{}',
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

-- ── User Counters ─────────────────────────────────────────────────────────────
-- Tracks auto-increment numbers for invoices, jobs, quotes, requests
CREATE TABLE IF NOT EXISTS user_counters (
  user_id  UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  key      TEXT    NOT NULL,
  value    INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (user_id, key)
);

-- ── Project Groups ────────────────────────────────────────────────────────────
-- Monday.com-style project board groups
CREATE TABLE IF NOT EXISTS project_groups (
  id         TEXT    PRIMARY KEY,
  user_id    UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  name       TEXT    NOT NULL,
  color      TEXT,
  collapsed  BOOLEAN DEFAULT FALSE,
  sort_order INTEGER DEFAULT 0,
  data       JSONB   NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

-- ── Tasks ─────────────────────────────────────────────────────────────────────
-- Tasks within project groups
CREATE TABLE IF NOT EXISTS tasks (
  id         TEXT    PRIMARY KEY,
  user_id    UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  group_id   TEXT    REFERENCES project_groups(id) ON DELETE CASCADE,
  status     TEXT    DEFAULT 'not-started',
  priority   TEXT    DEFAULT 'none',
  sort_order INTEGER DEFAULT 0,
  data       JSONB   NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

-- ── Requests ──────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS requests (
  id         TEXT    PRIMARY KEY,
  user_id    UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  req_num    INTEGER,
  status     TEXT    DEFAULT 'new',
  data       JSONB   NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_requests_user ON requests(user_id);
CREATE INDEX IF NOT EXISTS idx_requests_status ON requests(user_id, status);

-- ── Invoices ──────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS invoices (
  id           TEXT    PRIMARY KEY,
  user_id      UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  invoice_num  INTEGER,
  status       TEXT    DEFAULT 'draft',
  issued_date  DATE,
  public_token TEXT    UNIQUE DEFAULT encode(gen_random_bytes(32), 'hex'),
  data         JSONB   NOT NULL DEFAULT '{}',
  created_at   TIMESTAMPTZ DEFAULT NOW(),
  updated_at   TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_invoices_user         ON invoices(user_id);
CREATE INDEX IF NOT EXISTS idx_invoices_status       ON invoices(user_id, status);
CREATE INDEX IF NOT EXISTS idx_invoices_date         ON invoices(user_id, issued_date);
CREATE INDEX IF NOT EXISTS idx_invoices_public_token ON invoices(public_token);

-- Migration: add public_token to existing deployments (safe to run multiple times)
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS
  public_token TEXT UNIQUE DEFAULT encode(gen_random_bytes(32), 'hex');
CREATE INDEX IF NOT EXISTS idx_invoices_public_token ON invoices(public_token);

-- ── Invoice Views ─────────────────────────────────────────────────────────────
-- One row per public-link open. Backs the "Last opened on …" surface and the
-- per-invoice view history shown to owners. Bot user-agents are filtered before
-- writing, but rows are otherwise unfiltered so contractors can audit access.
CREATE TABLE IF NOT EXISTS invoice_views (
  id          UUID    PRIMARY KEY DEFAULT gen_random_uuid(),
  invoice_id  TEXT    REFERENCES invoices(id) ON DELETE CASCADE NOT NULL,
  user_id     UUID    NOT NULL,
  viewed_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  ip_hash     TEXT,
  user_agent  TEXT
);

CREATE INDEX IF NOT EXISTS idx_invoice_views_invoice ON invoice_views(invoice_id, viewed_at DESC);
CREATE INDEX IF NOT EXISTS idx_invoice_views_user    ON invoice_views(user_id, viewed_at DESC);

-- ── Jobs ──────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS jobs (
  id       TEXT    PRIMARY KEY,
  user_id  UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  job_num  INTEGER,
  status   TEXT    DEFAULT 'upcoming',
  data     JSONB   NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_jobs_user   ON jobs(user_id);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(user_id, status);

-- ── Quotes ────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS quotes (
  id           TEXT    PRIMARY KEY,
  user_id      UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  quote_num    INTEGER,
  status       TEXT    DEFAULT 'draft',
  public_token TEXT    UNIQUE DEFAULT encode(gen_random_bytes(32), 'hex'),
  data         JSONB   NOT NULL DEFAULT '{}',
  created_at   TIMESTAMPTZ DEFAULT NOW(),
  updated_at   TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_quotes_user         ON quotes(user_id);
CREATE INDEX IF NOT EXISTS idx_quotes_status       ON quotes(user_id, status);
CREATE INDEX IF NOT EXISTS idx_quotes_public_token ON quotes(public_token) WHERE public_token IS NOT NULL;

-- Migration: add public_token to existing deployments (safe to re-run).
-- CREATE TABLE above won't run if the table already exists, so this ALTER
-- is the actual migration path for production databases.
ALTER TABLE quotes
  ADD COLUMN IF NOT EXISTS public_token TEXT UNIQUE DEFAULT encode(gen_random_bytes(32), 'hex');
CREATE INDEX IF NOT EXISTS idx_quotes_public_token ON quotes(public_token) WHERE public_token IS NOT NULL;

-- Backfill: any rows inserted before the column existed get a token now.
UPDATE quotes SET public_token = encode(gen_random_bytes(32), 'hex')
  WHERE public_token IS NULL;

-- ── Clients ───────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS clients (
  id       TEXT    PRIMARY KEY,
  user_id  UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  data     JSONB   NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_clients_user ON clients(user_id);

-- ── Estimates ─────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS estimates (
  id       TEXT    PRIMARY KEY,
  user_id  UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  status   TEXT    DEFAULT 'draft',
  data     JSONB   NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

-- ── Estimate Templates ────────────────────────────────────────────────────────
-- Reusable line-item templates for the Cost Estimator
CREATE TABLE IF NOT EXISTS estimate_templates (
  id         TEXT    PRIMARY KEY,
  user_id    UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  org_id     UUID    REFERENCES organizations(id),
  data       JSONB   NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_estimate_templates_user ON estimate_templates(user_id);
CREATE INDEX IF NOT EXISTS idx_estimate_templates_org  ON estimate_templates(org_id)
  WHERE org_id IS NOT NULL;

-- ── Expenses ──────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS expenses (
  id       TEXT    PRIMARY KEY,
  user_id  UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  data     JSONB   NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

-- ── Crew ──────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS crew (
  id       TEXT    PRIMARY KEY,
  user_id  UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  data     JSONB   NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

-- ── Materials ─────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS materials (
  id       TEXT    PRIMARY KEY,
  user_id  UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  data     JSONB   NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

-- ── Punch Lists ───────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS punch_lists (
  id       TEXT    PRIMARY KEY,
  user_id  UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  data     JSONB   NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);


-- ── PayPal Connect ────────────────────────────────────────────────────────────
-- Stores each user's PayPal merchant connection (one row per user)
CREATE TABLE IF NOT EXISTS user_paypal (
  id                  UUID        DEFAULT gen_random_uuid() PRIMARY KEY,
  user_id             UUID        NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  merchant_id         TEXT,
  paypal_email        TEXT,
  onboarding_complete BOOLEAN     DEFAULT false,
  created_at          TIMESTAMPTZ DEFAULT NOW(),
  updated_at          TIMESTAMPTZ DEFAULT NOW(),
  UNIQUE(user_id)
);

CREATE INDEX IF NOT EXISTS idx_user_paypal_user ON user_paypal(user_id);


-- ── Stripe Connect ────────────────────────────────────────────────────────────
-- Stores each user's Stripe connected account (one row per user)
CREATE TABLE IF NOT EXISTS user_stripe (
  id                  UUID        DEFAULT gen_random_uuid() PRIMARY KEY,
  user_id             UUID        NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  stripe_account_id   TEXT        NOT NULL,
  stripe_email        TEXT,
  onboarding_complete BOOLEAN     DEFAULT false,
  created_at          TIMESTAMPTZ DEFAULT NOW(),
  UNIQUE(user_id)
);

CREATE INDEX IF NOT EXISTS idx_user_stripe_user ON user_stripe(user_id);


-- ── Receipts ──────────────────────────────────────────────────────────────────
-- One row per payment event. Created automatically by webhook handlers.
CREATE TABLE IF NOT EXISTS receipts (
  id              TEXT        PRIMARY KEY DEFAULT encode(gen_random_bytes(16), 'hex'),
  user_id         UUID        NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  invoice_id      TEXT        NOT NULL,
  invoice_num     TEXT,
  amount_paid     NUMERIC(12,2),
  payment_method  TEXT,           -- 'stripe' | 'paypal'
  transaction_id  TEXT,           -- Stripe PaymentIntent ID or PayPal Capture ID
  paid_at         TIMESTAMPTZ DEFAULT NOW(),
  client_email    TEXT,
  client_name     TEXT,
  receipt_sent    BOOLEAN     DEFAULT false,   -- client email sent successfully
  owner_notified  BOOLEAN     DEFAULT false,   -- owner copy sent successfully
  send_error      TEXT,                        -- last error message if send failed
  created_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_receipts_user       ON receipts(user_id);
CREATE INDEX IF NOT EXISTS idx_receipts_invoice    ON receipts(user_id, invoice_id);
CREATE INDEX IF NOT EXISTS idx_receipts_paid_at    ON receipts(user_id, paid_at DESC);

-- ── Auto-update updated_at trigger ────────────────────────────────────────────
CREATE OR REPLACE FUNCTION set_updated_at()
RETURNS TRIGGER AS $$
BEGIN
  NEW.updated_at = NOW();
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DO $$
DECLARE
  t TEXT;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'project_groups','tasks','requests','invoices','jobs',
    'quotes','clients','estimates','estimate_templates','expenses','crew',
    'materials','punch_lists','user_settings','user_paypal'
  ] LOOP
    EXECUTE format(
      'CREATE TRIGGER trg_%I_updated_at
       BEFORE UPDATE ON %I
       FOR EACH ROW EXECUTE FUNCTION set_updated_at()',
      t, t
    );
  END LOOP;
END $$;


-- ═══════════════════════════════════════════════════════════════════════════════
-- MULTI-TENANT ORGANIZATION SYSTEM
-- Run this block AFTER the base schema above.
-- ═══════════════════════════════════════════════════════════════════════════════

-- ── Organizations ─────────────────────────────────────────────────────────────
-- One org per subscription. Owner can invite members up to member_cap.
CREATE TABLE IF NOT EXISTS organizations (
  id                          UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
  name                        TEXT        NOT NULL,
  plan                        TEXT        NOT NULL DEFAULT 'starter',
  stripe_customer_id          TEXT,
  stripe_subscription_id      TEXT,
  stripe_subscription_status  TEXT        DEFAULT 'trialing',
    -- 'trialing' | 'active' | 'past_due' | 'canceled' | 'inactive'
  trial_ends_at               TIMESTAMPTZ,
  member_cap                  INTEGER,
    -- 1 = free, 10 = starter, 20 = pro, 50 = business (NULL = legacy unlimited; backfill via migration)
  domain_lock                 TEXT,
    -- if set, only emails with this domain can be invited (business-tier only)
  owner_user_id               UUID        UNIQUE REFERENCES auth.users(id),
    -- UNIQUE: one user can own at most one organization
  created_at                  TIMESTAMPTZ DEFAULT NOW(),
  updated_at                  TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_organizations_owner ON organizations(owner_user_id);

CREATE TRIGGER trg_organizations_updated_at
  BEFORE UPDATE ON organizations
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();


-- ── Org Members ───────────────────────────────────────────────────────────────
-- Tracks all members (including owner) and pending invites for an org.
CREATE TABLE IF NOT EXISTS org_members (
  id              UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id          UUID        NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  user_id         UUID        REFERENCES auth.users(id),
    -- NULL until the invite is accepted
  invited_email   TEXT        NOT NULL,
  role            TEXT        NOT NULL DEFAULT 'member',
  invite_token    TEXT        UNIQUE DEFAULT encode(gen_random_bytes(32), 'hex'),
  invite_status   TEXT        NOT NULL DEFAULT 'pending',
    -- 'pending' | 'accepted' | 'revoked'
  invited_at      TIMESTAMPTZ DEFAULT NOW(),
  accepted_at     TIMESTAMPTZ,
  permissions     JSONB
    -- Per-member permission overrides. NULL = use role defaults.
    -- Shape: { "<domain>": { "<action>": <bool>, ... }, ... }
    -- Owner is never stored here — owners always have full access.
    -- Domains/actions are validated against _PERMISSION_DOMAINS in backend/main.py
    -- and _role_default_grant in supabase/rls.sql (kept in sync).
    -- Updated via PATCH /api/org/members/{id}/permissions.
);

-- Backfill column on existing deployments (idempotent — no-op if column exists).
ALTER TABLE org_members ADD COLUMN IF NOT EXISTS permissions JSONB;

CREATE INDEX IF NOT EXISTS idx_org_members_org    ON org_members(org_id);
CREATE INDEX IF NOT EXISTS idx_org_members_user   ON org_members(user_id);
CREATE INDEX IF NOT EXISTS idx_org_members_token  ON org_members(invite_token);
CREATE INDEX IF NOT EXISTS idx_org_members_email  ON org_members(org_id, invited_email);

-- One accepted membership per user across all orgs.
-- Pending/revoked rows are excluded so re-invites and historical records are allowed.
CREATE UNIQUE INDEX IF NOT EXISTS idx_org_members_one_accepted_per_user
  ON org_members(user_id)
  WHERE invite_status = 'accepted' AND user_id IS NOT NULL;


-- ── Add org_id to all data tables ─────────────────────────────────────────────
-- Nullable so existing rows are unaffected. Set when an org is created or when
-- a new row is created by an org member.

ALTER TABLE clients        ADD COLUMN IF NOT EXISTS org_id UUID REFERENCES organizations(id);
ALTER TABLE invoices       ADD COLUMN IF NOT EXISTS org_id UUID REFERENCES organizations(id);
ALTER TABLE jobs           ADD COLUMN IF NOT EXISTS org_id UUID REFERENCES organizations(id);
ALTER TABLE quotes         ADD COLUMN IF NOT EXISTS org_id UUID REFERENCES organizations(id);
ALTER TABLE requests       ADD COLUMN IF NOT EXISTS org_id UUID REFERENCES organizations(id);
ALTER TABLE estimates      ADD COLUMN IF NOT EXISTS org_id UUID REFERENCES organizations(id);
ALTER TABLE expenses       ADD COLUMN IF NOT EXISTS org_id UUID REFERENCES organizations(id);
ALTER TABLE crew           ADD COLUMN IF NOT EXISTS org_id UUID REFERENCES organizations(id);
ALTER TABLE materials      ADD COLUMN IF NOT EXISTS org_id UUID REFERENCES organizations(id);
ALTER TABLE punch_lists    ADD COLUMN IF NOT EXISTS org_id UUID REFERENCES organizations(id);
ALTER TABLE project_groups ADD COLUMN IF NOT EXISTS org_id UUID REFERENCES organizations(id);
ALTER TABLE tasks          ADD COLUMN IF NOT EXISTS org_id UUID REFERENCES organizations(id);
ALTER TABLE user_settings  ADD COLUMN IF NOT EXISTS org_id UUID REFERENCES organizations(id);

CREATE INDEX IF NOT EXISTS idx_clients_org        ON clients(org_id)        WHERE org_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_invoices_org       ON invoices(org_id)       WHERE org_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_jobs_org           ON jobs(org_id)           WHERE org_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_quotes_org         ON quotes(org_id)         WHERE org_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_requests_org       ON requests(org_id)       WHERE org_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_estimates_org      ON estimates(org_id)      WHERE org_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_expenses_org       ON expenses(org_id)       WHERE org_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_crew_org           ON crew(org_id)           WHERE org_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_materials_org      ON materials(org_id)      WHERE org_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_punch_lists_org    ON punch_lists(org_id)    WHERE org_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_project_groups_org ON project_groups(org_id) WHERE org_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tasks_org          ON tasks(org_id)          WHERE org_id IS NOT NULL;

-- ── Finance Records ───────────────────────────────────────────────────────────
-- Business Financial Dashboard inputs that don't exist elsewhere in the app:
-- cash accounts, recurring subscriptions, debts, and the module's settings doc.
-- Each row is one record; data.type discriminates ('account' | 'subscription' |
-- 'debt' | 'settings'). Derived numbers (revenue, expenses, receivables,
-- inventory) are computed client-side from invoices/expenses/materials — they
-- are never stored here.
CREATE TABLE IF NOT EXISTS finance_records (
  id         TEXT    PRIMARY KEY,
  user_id    UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  org_id     UUID    REFERENCES organizations(id),
  data       JSONB   NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_finance_records_user ON finance_records(user_id);
CREATE INDEX IF NOT EXISTS idx_finance_records_org  ON finance_records(org_id) WHERE org_id IS NOT NULL;

CREATE TRIGGER trg_finance_records_updated_at
  BEFORE UPDATE ON finance_records
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ── Business Documents ────────────────────────────────────────────────────────
-- Org-wide internal document library (processes, SDs, SOPs, policies). Each row
-- is one uploaded file plus its metadata; the file itself lives in the private
-- Supabase Storage bucket `business-documents` (never public). All metadata —
-- title, description, category, original_file_name, mime_type, file_size_bytes,
-- storage_bucket, storage_path, has_file, uploaded_by, uploaded_by_name,
-- uploaded_at — is stored in data JSONB (no extra typed columns needed). Shared
-- across org members via the app-layer org-aware helpers; allowed file types are
-- restricted (PDF/MD/CSV/XLS/XLSX/DOC/DOCX) at the UI, the upload-url validator,
-- and the bucket's allowed_mime_types.
CREATE TABLE IF NOT EXISTS business_documents (
  id         TEXT    PRIMARY KEY,
  user_id    UUID    REFERENCES auth.users(id) ON DELETE CASCADE NOT NULL,
  org_id     UUID    REFERENCES organizations(id),
  data       JSONB   NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_business_documents_user ON business_documents(user_id);
CREATE INDEX IF NOT EXISTS idx_business_documents_org  ON business_documents(org_id) WHERE org_id IS NOT NULL;

CREATE TRIGGER trg_business_documents_updated_at
  BEFORE UPDATE ON business_documents
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();


CREATE TABLE IF NOT EXISTS user_consents (
  id              UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id         UUID         NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  policy_version  TEXT         NOT NULL,                              -- e.g. '4.2'
  document_set    TEXT         NOT NULL DEFAULT 'tos+privacy',     -- bundle identifier
  accepted_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
  ip              INET,                                                -- recorded for audit
  user_agent      TEXT,                                                -- truncated to 500 chars by API
  locale          TEXT,                                                -- 'en' | 'es' (which language the user read)
  UNIQUE (user_id, policy_version, document_set)
);

CREATE INDEX IF NOT EXISTS idx_user_consents_user
  ON user_consents(user_id);

CREATE INDEX IF NOT EXISTS idx_user_consents_user_current
  ON user_consents(user_id, policy_version, document_set);


-- ═══════════════════════════════════════════════════════════════════════════════
-- WEBHOOK IDEMPOTENCY LEDGER — processed_webhook_events
-- Stripe retries webhooks aggressively (up to 3 days). Without dedup, a retried
-- invoice.paid or checkout.session.completed re-runs side-effects: duplicate
-- receipt emails, plan double-applied, subscription status set repeatedly.
-- Each webhook handler INSERTs the event id here ON CONFLICT DO NOTHING; when
-- no row is returned the event was already processed and the handler short-
-- circuits. Rows are retained indefinitely (cheap, tiny, audit-useful).
-- ═══════════════════════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS processed_webhook_events (
  event_id    TEXT         PRIMARY KEY,
  source      TEXT         NOT NULL DEFAULT '',  -- 'stripe_platform' | 'stripe_user' | 'stripe_subscription' | 'paypal'
  received_at TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_processed_webhook_events_received
  ON processed_webhook_events(received_at DESC);


-- ═══════════════════════════════════════════════════════════════════════════════
-- NEXT COUNTER RPC — atomic auto-increment for invoice/job/quote/request numbers
-- Replaces the prior application-side SELECT → +1 → UPDATE pattern that had a
-- TOCTOU race: two concurrent invoice creates could read the same value and
-- produce duplicate invoice_num. This RPC does the insert/update in one
-- statement under Postgres row-level locking, so concurrent callers serialize.
-- Requires the PRIMARY KEY (user_id, key) that user_counters already has.
-- ═══════════════════════════════════════════════════════════════════════════════

CREATE OR REPLACE FUNCTION next_counter(p_user UUID, p_key TEXT)
RETURNS INTEGER
LANGUAGE SQL
AS $$
  INSERT INTO user_counters (user_id, key, value)
  VALUES (p_user, p_key, 1)
  ON CONFLICT (user_id, key)
  DO UPDATE SET value = user_counters.value + 1
  RETURNING value;
$$;


-- ═══════════════════════════════════════════════════════════════════════════════
-- PAST-DUE GRACE WINDOW — organizations.past_due_since
-- Stripe's smart-retry schedule for failed charges runs ~3 weeks before the
-- subscription transitions to canceled. Previously the backend returned HTTP 402
-- the moment status flipped to past_due, which meant users lost access on the
-- very first failed charge with no warning — a severe churn driver.
-- The subscription webhook now stamps past_due_since when the status transitions
-- into past_due, and clears it when it transitions back to active/trialing.
-- require_org_plan in backend/main.py honors a 7-day grace window from
-- past_due_since before issuing 402. The frontend banner uses this column to
-- warn the user to update their payment method during the grace period.
-- ═══════════════════════════════════════════════════════════════════════════════

ALTER TABLE organizations ADD COLUMN IF NOT EXISTS past_due_since TIMESTAMPTZ;


CREATE TABLE IF NOT EXISTS workspace_events (
  id          UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id     UUID         NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  org_id      UUID         REFERENCES organizations(id) ON DELETE SET NULL,
  project_id  TEXT         NOT NULL DEFAULT '',
  event       TEXT         NOT NULL,
  actor       TEXT         NOT NULL DEFAULT '',
  detail      JSONB        NOT NULL DEFAULT '{}'::JSONB,
  occurred_at TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- Primary read: newest events for one project.
CREATE INDEX IF NOT EXISTS idx_workspace_events_project_time
  ON workspace_events(project_id, occurred_at DESC);
-- Org-shared read: all org members' events for a project.
CREATE INDEX IF NOT EXISTS idx_workspace_events_org_time
  ON workspace_events(org_id, occurred_at DESC) WHERE org_id IS NOT NULL;
-- Solo read + cascade cleanup.
CREATE INDEX IF NOT EXISTS idx_workspace_events_user_time
  ON workspace_events(user_id, occurred_at DESC);
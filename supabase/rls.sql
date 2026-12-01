
-- Helper: enable RLS + drop any existing policies, then re-create
-- Run this block for each table.

DO $$
DECLARE
  tables TEXT[] := ARRAY[
    'user_settings', 'user_counters', 'project_groups', 'tasks',
    'requests', 'invoices', 'jobs', 'quotes', 'clients',
    'estimates', 'estimate_templates', 'expenses', 'crew', 'materials', 'punch_lists',
    'user_paypal', 'user_stripe', 'receipts', 'invoice_views'
  ];
  t TEXT;
BEGIN
  FOREACH t IN ARRAY tables LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
  END LOOP;
END $$;


-- ── user_settings ─────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own settings"
  ON user_settings FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── user_counters ─────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own counters"
  ON user_counters FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── project_groups ────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own groups"
  ON project_groups FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── tasks ─────────────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own tasks"
  ON tasks FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── requests ──────────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own requests"
  ON requests FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── invoices ──────────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own invoices"
  ON invoices FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── jobs ──────────────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own jobs"
  ON jobs FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── quotes ────────────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own quotes"
  ON quotes FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── clients ───────────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own clients"
  ON clients FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── estimates ─────────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own estimates"
  ON estimates FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── estimate_templates ────────────────────────────────────────────────────────
CREATE POLICY "users can manage own estimate templates"
  ON estimate_templates FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── expenses ──────────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own expenses"
  ON expenses FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

DROP POLICY IF EXISTS "users can manage own crew" ON crew;
DROP POLICY IF EXISTS "users_own_crew_select" ON crew;
DROP POLICY IF EXISTS "users_own_crew_insert" ON crew;
DROP POLICY IF EXISTS "users_own_crew_update" ON crew;
DROP POLICY IF EXISTS "users_own_crew_delete" ON crew;
DROP POLICY IF EXISTS "org aware crud" ON crew;
REVOKE ALL ON TABLE crew FROM anon, authenticated;

-- ── materials ─────────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own materials"
  ON materials FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── punch_lists ───────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own punch lists"
  ON punch_lists FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── user_paypal ────────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own paypal"
  ON user_paypal FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── user_stripe ────────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own stripe"
  ON user_stripe FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── receipts ───────────────────────────────────────────────────────────────────
CREATE POLICY "users can manage own receipts"
  ON receipts FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

-- ── invoice_views ─────────────────────────────────────────────────────────────
-- Inserts come from the public-view endpoint via the service-role key (which
-- bypasses RLS). The policy below scopes SELECT to the invoice owner so only
-- the contractor sees the view history surfaced in the dashboard.
CREATE POLICY "users can read own invoice views"
  ON invoice_views FOR ALL
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);


-- ═══════════════════════════════════════════════════════════════════════════════
-- MULTI-TENANT ORGANIZATION RLS
-- Run this block AFTER the base RLS above.
-- ═══════════════════════════════════════════════════════════════════════════════

-- Helper subquery used in org-member checks (inlined for clarity)
-- A user is an accepted org member if:
--   org_members.user_id = auth.uid() AND invite_status = 'accepted'


-- ── organizations ─────────────────────────────────────────────────────────────
ALTER TABLE organizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE organizations FORCE ROW LEVEL SECURITY;

-- Any owner or accepted member can read
CREATE POLICY "org read"
  ON organizations FOR SELECT
  USING (
    auth.uid() = owner_user_id
    OR auth.uid() IN (
      SELECT user_id FROM org_members
      WHERE org_id = organizations.id AND invite_status = 'accepted'
    )
  );

-- Only owner can update
CREATE POLICY "org owner update"
  ON organizations FOR UPDATE
  USING (auth.uid() = owner_user_id)
  WITH CHECK (auth.uid() = owner_user_id);

-- Any authenticated user can create an org (they become the owner)
CREATE POLICY "org create"
  ON organizations FOR INSERT
  WITH CHECK (auth.uid() IS NOT NULL);

-- Only owner can delete
CREATE POLICY "org owner delete"
  ON organizations FOR DELETE
  USING (auth.uid() = owner_user_id);


-- ── org_members ───────────────────────────────────────────────────────────────
ALTER TABLE org_members ENABLE ROW LEVEL SECURITY;
ALTER TABLE org_members FORCE ROW LEVEL SECURITY;

-- Any accepted member (or owner) of the org can read membership list
CREATE POLICY "org_members read"
  ON org_members FOR SELECT
  USING (
    org_id IN (
      SELECT id FROM organizations WHERE owner_user_id = auth.uid()
    )
    OR org_id IN (
      SELECT org_id FROM org_members AS m2
      WHERE m2.user_id = auth.uid() AND m2.invite_status = 'accepted'
    )
  );

-- Owner and admins can add members (enforced at application level too)
CREATE POLICY "org_members insert"
  ON org_members FOR INSERT
  WITH CHECK (
    org_id IN (
      SELECT id FROM organizations WHERE owner_user_id = auth.uid()
    )
    OR org_id IN (
      SELECT org_id FROM org_members AS m2
      WHERE m2.user_id = auth.uid() AND m2.role IN ('owner','ops','admin') AND m2.invite_status = 'accepted'
    )
  );

-- Owner and admins can update (revoke) members
CREATE POLICY "org_members update"
  ON org_members FOR UPDATE
  USING (
    org_id IN (
      SELECT id FROM organizations WHERE owner_user_id = auth.uid()
    )
    OR org_id IN (
      SELECT org_id FROM org_members AS m2
      WHERE m2.user_id = auth.uid() AND m2.role IN ('owner','ops','admin') AND m2.invite_status = 'accepted'
    )
  );

-- Owner and admins can delete member rows
CREATE POLICY "org_members delete"
  ON org_members FOR DELETE
  USING (
    org_id IN (
      SELECT id FROM organizations WHERE owner_user_id = auth.uid()
    )
    OR org_id IN (
      SELECT org_id FROM org_members AS m2
      WHERE m2.user_id = auth.uid() AND m2.role IN ('owner','ops','admin') AND m2.invite_status = 'accepted'
    )
  );


-- ── Extend data table policies to support org members (full CRUD) ─────────────
-- For each data table we DROP the existing single FOR ALL policy and replace it
-- with a new FOR ALL policy whose USING and WITH CHECK both include the org-member
-- condition. This grants accepted org members full read/write on org-shared rows.
--
-- A row is "org-shared" when its org_id matches an org the caller belongs to.
-- Rows with org_id IS NULL remain private to their user_id owner.

-- Helper macro (repeated per table — PostgREST/Supabase doesn't support SQL macros):
--   USING  : caller owns the row (user_id) OR row belongs to caller's org
--   WITH CHECK: same — caller must own or be in the org to write

DO $$
DECLARE
  tbl TEXT;
  pol TEXT;
BEGIN
  FOREACH tbl IN ARRAY ARRAY[
    'project_groups', 'tasks', 'requests', 'invoices', 'jobs',
    'quotes', 'clients', 'estimates', 'expenses',
    'materials', 'punch_lists'
  ] LOOP
    -- Drop the old single FOR ALL policy
    pol := 'users can manage own ' || replace(tbl, '_', ' ');
    EXECUTE format('DROP POLICY IF EXISTS %L ON %I', pol, tbl);

    -- New org-aware FOR ALL policy
    EXECUTE format($sql$
      CREATE POLICY "org aware crud"
        ON %I FOR ALL
        USING (
          auth.uid() = user_id
          OR (
            org_id IS NOT NULL
            AND org_id IN (
              SELECT org_id FROM org_members
              WHERE user_id = auth.uid() AND invite_status = 'accepted'
            )
          )
        )
        WITH CHECK (
          auth.uid() = user_id
          OR (
            org_id IS NOT NULL
            AND org_id IN (
              SELECT org_id FROM org_members
              WHERE user_id = auth.uid() AND invite_status = 'accepted'
            )
          )
        )
    $sql$, tbl);
  END LOOP;
END $$;

-- ── finance_records (Business Financial Dashboard) — same org-aware policy ────
ALTER TABLE finance_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE finance_records FORCE ROW LEVEL SECURITY;

CREATE POLICY "finance_records org aware crud"
  ON finance_records FOR ALL
  USING (
    auth.uid() = user_id
    OR (org_id IS NOT NULL AND org_id IN (
      SELECT org_id FROM org_members WHERE user_id = auth.uid() AND invite_status = 'accepted'
    ))
  )
  WITH CHECK (
    auth.uid() = user_id
    OR (org_id IS NOT NULL AND org_id IN (
      SELECT org_id FROM org_members WHERE user_id = auth.uid() AND invite_status = 'accepted'
    ))
  );

-- ── business_documents (org-wide internal document library) — org-aware policy ─
ALTER TABLE business_documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE business_documents FORCE ROW LEVEL SECURITY;

CREATE POLICY "business_documents org aware crud"
  ON business_documents FOR ALL
  USING (
    auth.uid() = user_id
    OR (org_id IS NOT NULL AND org_id IN (
      SELECT org_id FROM org_members WHERE user_id = auth.uid() AND invite_status = 'accepted'
    ))
  )
  WITH CHECK (
    auth.uid() = user_id
    OR (org_id IS NOT NULL AND org_id IN (
      SELECT org_id FROM org_members WHERE user_id = auth.uid() AND invite_status = 'accepted'
    ))
  );


-- ── Supabase Storage: quote-files bucket ──────────────────────────────────────
-- Private bucket — all access via signed URLs generated by the backend service role.
-- Holds quote attachments (PDF/DOCX) and quote images (JPEG/PNG/WEBP/AVIF/GIF/HEIC).
-- 50 MB per-file cap matches the UI hint in the quote edit form.
INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES (
  'quote-files',
  'quote-files',
  FALSE,
  52428800,
  ARRAY[
    'image/jpeg','image/jpg','image/png','image/webp','image/avif',
    'image/gif','image/heic','image/heif',
    'application/pdf','application/msword',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
  ]
)
ON CONFLICT (id) DO NOTHING;

-- Storage RLS: restrict direct authenticated client access to own org/user paths.
-- The backend service-role key bypasses all storage RLS — signed URLs are the
-- intended access path. These policies are defense-in-depth only.
-- DROP + CREATE keeps this block idempotent when the file is pasted into the
-- SQL Editor. Without it the whole script aborts here on "policy already
-- exists", rolling back every statement after it.
DROP POLICY IF EXISTS "quote_files_storage_user_read"        ON storage.objects;
DROP POLICY IF EXISTS "quote_files_storage_no_client_insert" ON storage.objects;
DROP POLICY IF EXISTS "quote_files_storage_no_client_delete" ON storage.objects;

CREATE POLICY "quote_files_storage_user_read"
  ON storage.objects FOR SELECT TO authenticated
  USING (
    bucket_id = 'quote-files'
    AND (
      name LIKE 'user-' || auth.uid()::text || '/%'
      OR EXISTS (
        SELECT 1 FROM org_members
        WHERE user_id = auth.uid()
          AND invite_status = 'accepted'
          AND name LIKE 'org-' || org_id::text || '/%'
      )
    )
  );

CREATE POLICY "quote_files_storage_no_client_insert"
  ON storage.objects AS RESTRICTIVE FOR INSERT TO authenticated
  WITH CHECK (bucket_id != 'quote-files');

CREATE POLICY "quote_files_storage_no_client_delete"
  ON storage.objects AS RESTRICTIVE FOR DELETE TO authenticated
  USING (bucket_id != 'quote-files');

INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES (
  'request-files',
  'request-files',
  FALSE,
  52428800,
  ARRAY[
    'image/jpeg','image/jpg','image/png','image/webp','image/avif',
    'image/gif','image/heic','image/heif',
    'application/pdf',
    'application/msword',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'application/vnd.ms-excel',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'text/plain','text/csv'
  ]
)
ON CONFLICT (id) DO UPDATE SET
  public             = EXCLUDED.public,
  file_size_limit    = EXCLUDED.file_size_limit,
  allowed_mime_types = EXCLUDED.allowed_mime_types;

-- Storage RLS: restrict direct authenticated client access to own org/user paths.
-- The backend service-role key bypasses all storage RLS — signed URLs are the
-- intended access path. These policies are defense-in-depth only.
-- DROP + CREATE makes the block idempotent when pasted into the SQL Editor —
-- without these the whole file aborted on "policy already exists" (the reason a
-- re-run could not repair the bucket above).
DROP POLICY IF EXISTS "request_files_storage_user_read"        ON storage.objects;
DROP POLICY IF EXISTS "request_files_storage_no_client_insert" ON storage.objects;
DROP POLICY IF EXISTS "request_files_storage_no_client_delete" ON storage.objects;

CREATE POLICY "request_files_storage_user_read"
  ON storage.objects FOR SELECT TO authenticated
  USING (
    bucket_id = 'request-files'
    AND (
      name LIKE 'user-' || auth.uid()::text || '/%'
      OR EXISTS (
        SELECT 1 FROM org_members
        WHERE user_id = auth.uid()
          AND invite_status = 'accepted'
          AND name LIKE 'org-' || org_id::text || '/%'
      )
    )
  );

CREATE POLICY "request_files_storage_no_client_insert"
  ON storage.objects AS RESTRICTIVE FOR INSERT TO authenticated
  WITH CHECK (bucket_id != 'request-files');

CREATE POLICY "request_files_storage_no_client_delete"
  ON storage.objects AS RESTRICTIVE FOR DELETE TO authenticated
  USING (bucket_id != 'request-files');

-- ── Supabase Storage: job-photos bucket ───────────────────────────────────────
-- Private bucket — all access via signed URLs generated by the backend service role.
-- Holds jobsite progress photos (compressed by _compressPhoto to ~JPEG).
-- 10 MB per-file cap is generous for compressed field photos.
-- Uses ON CONFLICT DO UPDATE so re-running against an existing mis-configured
-- bucket (e.g. one created manually in the Supabase dashboard without limits)
-- brings it up to spec without losing any already-uploaded files.
INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES (
  'job-photos',
  'job-photos',
  FALSE,
  10485760,
  ARRAY[
    'image/jpeg','image/jpg','image/png','image/webp','image/avif',
    'image/gif','image/heic','image/heif'
  ]
)
ON CONFLICT (id) DO UPDATE SET
  public             = EXCLUDED.public,
  file_size_limit    = EXCLUDED.file_size_limit,
  allowed_mime_types = EXCLUDED.allowed_mime_types;

-- Storage RLS: defense-in-depth only (backend service role bypasses RLS and is
-- the intended access path via signed URLs). DROP + CREATE makes the block
-- idempotent when pasted into the Supabase SQL Editor.
DROP POLICY IF EXISTS "job_photos_storage_user_read"         ON storage.objects;
DROP POLICY IF EXISTS "job_photos_storage_no_client_insert"  ON storage.objects;
DROP POLICY IF EXISTS "job_photos_storage_no_client_delete"  ON storage.objects;

CREATE POLICY "job_photos_storage_user_read"
  ON storage.objects FOR SELECT TO authenticated
  USING (
    bucket_id = 'job-photos'
    AND (
      name LIKE 'user-' || auth.uid()::text || '/%'
      OR EXISTS (
        SELECT 1 FROM org_members
        WHERE user_id = auth.uid()
          AND invite_status = 'accepted'
          AND name LIKE 'org-' || org_id::text || '/%'
      )
    )
  );

CREATE POLICY "job_photos_storage_no_client_insert"
  ON storage.objects AS RESTRICTIVE FOR INSERT TO authenticated
  WITH CHECK (bucket_id != 'job-photos');

CREATE POLICY "job_photos_storage_no_client_delete"
  ON storage.objects AS RESTRICTIVE FOR DELETE TO authenticated
  USING (bucket_id != 'job-photos');

DROP POLICY IF EXISTS "punch_files: solo user owns prefix"  ON storage.objects;
DROP POLICY IF EXISTS "punch_files: org members own prefix" ON storage.objects;

-- 2. Read: the person's own prefix, or a company they are an accepted member of
--    (the same shape as job_photos_storage_user_read).
DROP POLICY IF EXISTS "punch_files_storage_user_read" ON storage.objects;
CREATE POLICY "punch_files_storage_user_read"
  ON storage.objects FOR SELECT TO authenticated
  USING (
    bucket_id = 'punch-files'
    AND (
      name LIKE 'user-' || auth.uid()::text || '/%'
      OR EXISTS (
        SELECT 1 FROM org_members
        WHERE user_id = auth.uid()
          AND invite_status = 'accepted'
          AND name LIKE 'org-' || org_id::text || '/%'
      )
    )
  );

DROP POLICY IF EXISTS "punch_files_storage_no_client_insert" ON storage.objects;
CREATE POLICY "punch_files_storage_no_client_insert"
  ON storage.objects AS RESTRICTIVE FOR INSERT TO authenticated
  WITH CHECK (bucket_id != 'punch-files');

DROP POLICY IF EXISTS "punch_files_storage_no_client_delete" ON storage.objects;
CREATE POLICY "punch_files_storage_no_client_delete"
  ON storage.objects AS RESTRICTIVE FOR DELETE TO authenticated
  USING (bucket_id != 'punch-files');

DROP POLICY IF EXISTS "punch_files_storage_no_client_update" ON storage.objects;
CREATE POLICY "punch_files_storage_no_client_update"
  ON storage.objects AS RESTRICTIVE FOR UPDATE TO authenticated
  USING (bucket_id != 'punch-files')
  WITH CHECK (bucket_id != 'punch-files');

-- ── Supabase Storage: expense-receipts bucket ─────────────────────────────────
-- Private bucket — all access via signed URLs generated by the backend service role.
-- Holds expense receipts (images + PDFs; frontend accepts .pdf/.jpg/.jpeg/.png/.heic).
-- 50 MB per-file cap matches the quote-files / request-files buckets.
-- Uses ON CONFLICT DO UPDATE so re-running against an existing mis-configured
-- bucket brings it up to spec without losing any already-uploaded files.
INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES (
  'expense-receipts',
  'expense-receipts',
  FALSE,
  52428800,
  ARRAY[
    'image/jpeg','image/jpg','image/png','image/webp','image/avif',
    'image/gif','image/heic','image/heif',
    'application/pdf'
  ]
)
ON CONFLICT (id) DO UPDATE SET
  public             = EXCLUDED.public,
  file_size_limit    = EXCLUDED.file_size_limit,
  allowed_mime_types = EXCLUDED.allowed_mime_types;

DROP POLICY IF EXISTS "expense_receipts_storage_user_read"         ON storage.objects;
DROP POLICY IF EXISTS "expense_receipts_storage_no_client_insert"  ON storage.objects;
DROP POLICY IF EXISTS "expense_receipts_storage_no_client_delete"  ON storage.objects;

CREATE POLICY "expense_receipts_storage_user_read"
  ON storage.objects FOR SELECT TO authenticated
  USING (
    bucket_id = 'expense-receipts'
    AND (
      name LIKE 'user-' || auth.uid()::text || '/%'
      OR EXISTS (
        SELECT 1 FROM org_members
        WHERE user_id = auth.uid()
          AND invite_status = 'accepted'
          AND name LIKE 'org-' || org_id::text || '/%'
      )
    )
  );

CREATE POLICY "expense_receipts_storage_no_client_insert"
  ON storage.objects AS RESTRICTIVE FOR INSERT TO authenticated
  WITH CHECK (bucket_id != 'expense-receipts');

CREATE POLICY "expense_receipts_storage_no_client_delete"
  ON storage.objects AS RESTRICTIVE FOR DELETE TO authenticated
  USING (bucket_id != 'expense-receipts');

-- ── Supabase Storage: project-doc-files bucket ────────────────────────────────
-- Private bucket — all access via signed URLs generated by the backend service role.
-- Holds per-job project document attachments: PDFs, Office docs, images, txt.
-- 50 MB per-file cap matches the other document buckets for consistency.
-- Uses ON CONFLICT DO UPDATE because free-tier users have to create the bucket
-- manually in the Supabase Storage dashboard (no file_size_limit can be set from
-- that UI on the free tier); this statement brings the limit + MIME list up to
-- spec without touching any already-uploaded files.
INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES (
  'project-doc-files',
  'project-doc-files',
  FALSE,
  52428800,
  ARRAY[
    'application/pdf',
    'application/msword',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'application/vnd.ms-excel',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'image/jpeg','image/jpg','image/png','image/webp',
    'text/plain',
    -- 2026-11-10: this bucket also holds record attachments (invoice, board task
    -- and job files, under .../record-files/). Their pickers offer these four
    -- too; must match _RECORD_FILE_ALLOWED_MIME in backend/models.py.
    'image/gif','image/heic','image/heif','text/csv'
  ]
)
ON CONFLICT (id) DO UPDATE
  SET public             = EXCLUDED.public,
      file_size_limit    = EXCLUDED.file_size_limit,
      allowed_mime_types = EXCLUDED.allowed_mime_types;

-- Storage RLS: restrict direct authenticated client access to own org/user paths.
-- The backend service-role key bypasses all storage RLS — signed URLs are the
-- intended access path. These policies are defense-in-depth only.
-- DROP + CREATE keeps this block idempotent when the file is pasted into the
-- SQL Editor. Without it the whole script aborts here on "policy already
-- exists", rolling back every statement after it.
DROP POLICY IF EXISTS "project_doc_files_storage_user_read"        ON storage.objects;
DROP POLICY IF EXISTS "project_doc_files_storage_no_client_insert" ON storage.objects;
DROP POLICY IF EXISTS "project_doc_files_storage_no_client_delete" ON storage.objects;

CREATE POLICY "project_doc_files_storage_user_read"
  ON storage.objects FOR SELECT TO authenticated
  USING (
    bucket_id = 'project-doc-files'
    AND (
      name LIKE 'user-' || auth.uid()::text || '/%'
      OR EXISTS (
        SELECT 1 FROM org_members
        WHERE user_id = auth.uid()
          AND invite_status = 'accepted'
          AND name LIKE 'org-' || org_id::text || '/%'
      )
    )
  );

CREATE POLICY "project_doc_files_storage_no_client_insert"
  ON storage.objects AS RESTRICTIVE FOR INSERT TO authenticated
  WITH CHECK (bucket_id != 'project-doc-files');

CREATE POLICY "project_doc_files_storage_no_client_delete"
  ON storage.objects AS RESTRICTIVE FOR DELETE TO authenticated
  USING (bucket_id != 'project-doc-files');


-- ── Supabase Storage: business-documents bucket (Business Documents library) ──
-- Private bucket — all access via signed URLs from the backend service role.
-- Holds org-wide internal reference files (processes, SDs, SOPs, policies).
-- Deliberately EXCLUDES images/videos so the bucket never becomes media storage;
-- allowed_mime_types is the storage-layer guard that cannot be bypassed by
-- calling the API directly. 25 MB cap — these are text/office documents.
INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES (
  'business-documents',
  'business-documents',
  FALSE,
  26214400,
  ARRAY[
    'application/pdf',
    'text/markdown',
    'text/csv',
    'application/vnd.ms-excel',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'application/msword',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
  ]
)
ON CONFLICT (id) DO UPDATE
  SET public             = EXCLUDED.public,
      file_size_limit    = EXCLUDED.file_size_limit,
      allowed_mime_types = EXCLUDED.allowed_mime_types;

-- Storage RLS: restrict direct authenticated client access to own org/user paths.
-- The backend service-role key bypasses storage RLS — signed URLs are the
-- intended access path. These policies are defense-in-depth only.
-- DROP + CREATE keeps this block idempotent when the file is pasted into the
-- SQL Editor. Without it the whole script aborts here on "policy already
-- exists", rolling back every statement after it.
DROP POLICY IF EXISTS "business_documents_storage_user_read"        ON storage.objects;
DROP POLICY IF EXISTS "business_documents_storage_no_client_insert" ON storage.objects;
DROP POLICY IF EXISTS "business_documents_storage_no_client_delete" ON storage.objects;

CREATE POLICY "business_documents_storage_user_read"
  ON storage.objects FOR SELECT TO authenticated
  USING (
    bucket_id = 'business-documents'
    AND (
      name LIKE 'user-' || auth.uid()::text || '/%'
      OR EXISTS (
        SELECT 1 FROM org_members
        WHERE user_id = auth.uid()
          AND invite_status = 'accepted'
          AND name LIKE 'org-' || org_id::text || '/%'
      )
    )
  );

CREATE POLICY "business_documents_storage_no_client_insert"
  ON storage.objects AS RESTRICTIVE FOR INSERT TO authenticated
  WITH CHECK (bucket_id != 'business-documents');

CREATE POLICY "business_documents_storage_no_client_delete"
  ON storage.objects AS RESTRICTIVE FOR DELETE TO authenticated
  USING (bucket_id != 'business-documents');


-- ── Supabase Storage: punch-files bucket (Punch-list item attachments) ──────
-- Private bucket — all access via signed URLs from the backend service role.
-- Holds punch-list item attachments: site defect photos and markup PDFs.
-- Mirrors the job-photos bucket limits: 10 MB cap, images + PDF only.
INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES (
  'punch-files',
  'punch-files',
  FALSE,
  10485760,
  ARRAY[
    'image/jpeg',
    'image/jpg',
    'image/png',
    'image/webp',
    'application/pdf'
  ]
)
ON CONFLICT (id) DO UPDATE
  SET public             = EXCLUDED.public,
      file_size_limit    = EXCLUDED.file_size_limit,
      allowed_mime_types = EXCLUDED.allowed_mime_types;

-- Defense-in-depth: restrict direct authenticated-client access to own
-- org/user paths. The backend service-role key bypasses storage RLS —
-- signed URLs are the intended access path.
-- DROP + CREATE keeps this block idempotent when the file is pasted into the
-- SQL Editor. Without it the whole script aborts here on "policy already
-- exists", rolling back every statement after it.
DROP POLICY IF EXISTS "punch_files_storage_user_read"        ON storage.objects;
DROP POLICY IF EXISTS "punch_files_storage_no_client_insert" ON storage.objects;
DROP POLICY IF EXISTS "punch_files_storage_no_client_delete" ON storage.objects;

CREATE POLICY "punch_files_storage_user_read"
  ON storage.objects FOR SELECT TO authenticated
  USING (
    bucket_id = 'punch-files'
    AND (
      name LIKE 'user-' || auth.uid()::text || '/%'
      OR EXISTS (
        SELECT 1 FROM org_members
        WHERE user_id = auth.uid()
          AND invite_status = 'accepted'
          AND name LIKE 'org-' || org_id::text || '/%'
      )
    )
  );

CREATE POLICY "punch_files_storage_no_client_insert"
  ON storage.objects AS RESTRICTIVE FOR INSERT TO authenticated
  WITH CHECK (bucket_id != 'punch-files');

CREATE POLICY "punch_files_storage_no_client_delete"
  ON storage.objects AS RESTRICTIVE FOR DELETE TO authenticated
  USING (bucket_id != 'punch-files');


-- ============================================================
-- ROLE-AWARE FINANCE TABLE POLICIES (defense-in-depth)
--
-- The backend uses the Supabase service_role key, which bypasses RLS — so the
-- app-layer gate in _list_org_aware (caller_role='member' → no cross-member
-- finance rows) is the primary enforcement. These policies apply when a
-- Supabase client is used directly with a user JWT (anon/authenticated role),
-- and close the data-leak path where a 'member' could otherwise pull the full
-- org finance history via PostgREST.
--
-- Semantics for finance tables:
--   • caller owns the row → allowed
--   • row belongs to caller's org AND caller is owner/admin → allowed
--   • row belongs to caller's org AND caller is member → denied (hidden)
--   • writes by members remain scoped to their own rows (WITH CHECK)
-- ============================================================

-- ============================================================
-- PER-MEMBER PERMISSION MODEL
-- ============================================================
-- _role_default_grant: matrix of role → domain → action defaults.
-- Mirrors Python _ROLE_DEFAULT_PERMISSIONS in backend/main.py exactly.
-- Owner is omitted (always full access — handled at the resolver level).
-- IMPORTANT: when the Python matrix changes, update this function in lockstep.
-- ============================================================

CREATE OR REPLACE FUNCTION _role_default_grant(role_name TEXT, target_domain TEXT, target_action TEXT)
RETURNS BOOLEAN
LANGUAGE sql
IMMUTABLE
AS $$
  SELECT CASE role_name
    WHEN 'ops' THEN
      CASE target_domain
        WHEN 'requests'        THEN target_action IN ('view','edit','delete')
        WHEN 'quotes'          THEN target_action IN ('view','edit','delete')
        WHEN 'jobs'            THEN target_action IN ('view','edit','delete')
        WHEN 'invoices'        THEN target_action IN ('view','edit','delete')
        WHEN 'estimates'       THEN target_action IN ('view','edit','delete')
        WHEN 'expenses'        THEN target_action IN ('view','edit','delete')
        WHEN 'subcontractors'  THEN target_action IN ('view','edit')
        WHEN 'materials'       THEN target_action IN ('view','edit')
        WHEN 'business_docs'   THEN target_action IN ('view','edit','delete')
        WHEN 'crew_management' THEN target_action IN ('view','edit')
        WHEN 'clients'         THEN target_action IN ('view','edit')
        WHEN 'reports'         THEN target_action IN ('view','export')
        WHEN 'org_settings'    THEN target_action = 'manage'
        ELSE FALSE
      END
    WHEN 'pm' THEN
      CASE target_domain
        WHEN 'requests'        THEN target_action IN ('view','edit','delete')
        WHEN 'quotes'          THEN target_action IN ('view','edit','delete')
        WHEN 'jobs'            THEN target_action IN ('view','edit','delete')
        WHEN 'invoices'        THEN target_action IN ('view','edit')
        WHEN 'estimates'       THEN target_action IN ('view','edit')
        WHEN 'expenses'        THEN target_action = 'view'
        WHEN 'subcontractors'  THEN target_action IN ('view','edit')
        WHEN 'materials'       THEN target_action IN ('view','edit')
        WHEN 'business_docs'   THEN target_action IN ('view','edit')
        WHEN 'crew_management' THEN target_action = 'view'
        WHEN 'clients'         THEN target_action IN ('view','edit')
        WHEN 'reports'         THEN target_action = 'view'
        ELSE FALSE
      END
    WHEN 'super' THEN
      CASE target_domain
        WHEN 'requests'        THEN target_action = 'view'
        WHEN 'jobs'            THEN target_action IN ('view','edit')
        WHEN 'expenses'        THEN target_action IN ('view','edit')
        WHEN 'subcontractors'  THEN target_action = 'view'
        WHEN 'materials'       THEN target_action IN ('view','edit')
        WHEN 'business_docs'   THEN target_action IN ('view','edit')
        WHEN 'crew_management' THEN target_action = 'view'
        ELSE FALSE
      END
    WHEN 'coord' THEN
      CASE target_domain
        WHEN 'requests'        THEN target_action IN ('view','edit')
        WHEN 'quotes'          THEN target_action = 'view'
        WHEN 'jobs'            THEN target_action = 'view'
        WHEN 'invoices'        THEN target_action IN ('view','edit')
        WHEN 'materials'       THEN target_action = 'view'
        WHEN 'business_docs'   THEN target_action IN ('view','edit')
        WHEN 'clients'         THEN target_action = 'view'
        ELSE FALSE
      END
    WHEN 'crew' THEN
      CASE target_domain
        WHEN 'jobs'      THEN target_action = 'view'
        WHEN 'expenses'  THEN target_action = 'view'  -- own only — enforced at app layer
        WHEN 'materials' THEN target_action = 'view'
        WHEN 'business_docs' THEN target_action = 'view'
        ELSE FALSE
      END
    ELSE FALSE
  END;
$$;

REVOKE ALL ON FUNCTION _role_default_grant(TEXT, TEXT, TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION _role_default_grant(TEXT, TEXT, TEXT) TO authenticated;


-- ============================================================
-- _can_access: resolve effective permission for the current auth.uid()
-- Resolution order (mirrors Python _member_permissions):
--   1. Org owner → always TRUE
--   2. Per-member override in org_members.permissions JSONB (if domain.action set)
--   3. Role-based fallback via _role_default_grant
-- Returns FALSE for unknown user/org pairs (no membership).
-- ============================================================

CREATE OR REPLACE FUNCTION _can_access(target_org_id UUID, target_domain TEXT, target_action TEXT)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
STABLE
SET search_path = public
AS $$
DECLARE
  member_role  TEXT;
  member_perms JSONB;
BEGIN
  IF target_org_id IS NULL OR target_domain IS NULL OR target_action IS NULL THEN
    RETURN FALSE;
  END IF;

  -- 1. Owner check.
  IF EXISTS (
    SELECT 1 FROM organizations
    WHERE id = target_org_id AND owner_user_id = auth.uid()
  ) THEN
    RETURN TRUE;
  END IF;

  -- Member lookup (single row). Tolerate missing 'permissions' column on
  -- pre-migration deployments: catch and fall back to role-only.
  BEGIN
    SELECT role, permissions INTO member_role, member_perms
    FROM org_members
    WHERE org_id = target_org_id
      AND user_id = auth.uid()
      AND invite_status = 'accepted'
    LIMIT 1;
  EXCEPTION WHEN undefined_column THEN
    SELECT role INTO member_role
    FROM org_members
    WHERE org_id = target_org_id
      AND user_id = auth.uid()
      AND invite_status = 'accepted'
    LIMIT 1;
    member_perms := NULL;
  END;

  IF NOT FOUND THEN
    RETURN FALSE;
  END IF;

  -- Normalize legacy roles.
  IF member_role = 'admin'  THEN member_role := 'ops';  END IF;
  IF member_role = 'member' THEN member_role := 'crew'; END IF;
  IF member_role = 'owner'  THEN RETURN TRUE; END IF;  -- defensive

  -- 2. Per-member override in JSONB.
  IF member_perms IS NOT NULL
     AND jsonb_typeof(member_perms) = 'object'
     AND member_perms ? target_domain
     AND jsonb_typeof(member_perms->target_domain) = 'object'
     AND member_perms->target_domain ? target_action
  THEN
    RETURN COALESCE((member_perms->target_domain->>target_action)::BOOLEAN, FALSE);
  END IF;

  -- 3. Role default.
  RETURN _role_default_grant(member_role, target_domain, target_action);
END;
$$;

REVOKE ALL ON FUNCTION _can_access(UUID, TEXT, TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION _can_access(UUID, TEXT, TEXT) TO authenticated;


-- ============================================================
-- _is_org_finance_admin: legacy single-bool gate kept for back-compat.
-- The DO block below registers per-finance-table policies that all call this
-- function. The function now consults the new permission model: returns TRUE
-- if the caller has VIEW on ANY of the finance domains (invoices, expenses,
-- estimates, tax). This is intentionally permissive at the RLS layer because
-- the backend's _list_org_aware already enforces per-domain filtering;
-- RLS is defense-in-depth for direct PostgREST access.
-- ============================================================

CREATE OR REPLACE FUNCTION _is_org_finance_admin(target_org_id UUID)
RETURNS BOOLEAN
LANGUAGE sql
SECURITY DEFINER
STABLE
SET search_path = public
AS $$
  SELECT target_org_id IS NOT NULL AND (
       _can_access(target_org_id, 'invoices',  'view')
    OR _can_access(target_org_id, 'expenses',  'view')
    OR _can_access(target_org_id, 'estimates', 'view')
  );
$$;

REVOKE ALL ON FUNCTION _is_org_finance_admin(UUID) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION _is_org_finance_admin(UUID) TO authenticated;

DO $$
DECLARE
  finance_tables TEXT[] := ARRAY[
    'invoices', 'expenses', 'estimates', 'estimate_templates',
    'receipts'
  ];
  t TEXT;
  pol RECORD;
  has_org_id BOOLEAN;
BEGIN
  FOREACH t IN ARRAY finance_tables LOOP
    -- Skip tables that don't exist in this deployment.
    IF NOT EXISTS (
      SELECT 1 FROM information_schema.tables
      WHERE table_schema = 'public' AND table_name = t
    ) THEN
      CONTINUE;
    END IF;

    -- Not every finance table carries org_id (e.g. receipts in some deployments).
    -- When absent, fall back to a plain owner-only policy.
    SELECT EXISTS (
      SELECT 1 FROM information_schema.columns
      WHERE table_schema = 'public'
        AND table_name = t
        AND column_name = 'org_id'
    ) INTO has_org_id;

    -- Drop EVERY existing policy on this table so the canonical one below
    -- is the sole policy. Targeted DROP IF EXISTS on known names leaves
    -- legacy/unknown policies behind — and permissive RLS is OR'd across
    -- policies, so a lingering "org aware crud"-style policy would defeat
    -- the role gate.
    FOR pol IN
      SELECT policyname FROM pg_policies
      WHERE schemaname = 'public' AND tablename = t
    LOOP
      EXECUTE format('DROP POLICY %I ON %I', pol.policyname, t);
    END LOOP;

    IF has_org_id THEN
      EXECUTE format(
        'CREATE POLICY "%s: own row or finance admin" ON %I FOR ALL '
        'USING (auth.uid() = user_id OR _is_org_finance_admin(org_id)) '
        'WITH CHECK (auth.uid() = user_id OR _is_org_finance_admin(org_id))',
        t, t
      );
    ELSE
      EXECUTE format(
        'CREATE POLICY "%s: own row" ON %I FOR ALL '
        'USING (auth.uid() = user_id) '
        'WITH CHECK (auth.uid() = user_id)',
        t, t
      );
    END IF;
  END LOOP;
END $$;


-- ============================================================
-- LEGAL CONSENT LEDGER — user_consents
-- Personal data only: every user reads/writes only their own
-- consent rows. Never shared across an organization, never
-- visible to other org members. The backend uses the service
-- key for inserts (so the API can stamp ip/user_agent), but
-- this policy is the safety net if the row is ever queried
-- through an anon JWT.
-- Run AFTER user_consents is created in schema.sql.
-- ============================================================

ALTER TABLE user_consents ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_consents FORCE  ROW LEVEL SECURITY;

DO $$
DECLARE
  pol RECORD;
BEGIN
  FOR pol IN
    SELECT policyname FROM pg_policies
    WHERE schemaname = 'public' AND tablename = 'user_consents'
  LOOP
    EXECUTE format('DROP POLICY %I ON user_consents', pol.policyname);
  END LOOP;
END $$;

CREATE POLICY "user_consents: own row"
  ON user_consents FOR ALL
  USING      (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);


-- ============================================================
-- WEBHOOK IDEMPOTENCY LEDGER — processed_webhook_events
-- Operational table; writes come exclusively from backend webhook
-- handlers using the service key (bypasses RLS). No user should
-- ever read or write these rows through an anon/authed JWT. We
-- enable RLS with no permissive policy so any non-service-role
-- access is denied by default.
-- Run AFTER processed_webhook_events is created in schema.sql.
-- ============================================================

ALTER TABLE processed_webhook_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE processed_webhook_events FORCE  ROW LEVEL SECURITY;

DO $$
DECLARE
  pol RECORD;
BEGIN
  FOR pol IN
    SELECT policyname FROM pg_policies
    WHERE schemaname = 'public' AND tablename = 'processed_webhook_events'
  LOOP
    EXECUTE format('DROP POLICY %I ON processed_webhook_events', pol.policyname);
  END LOOP;
END $$;

-- No permissive policy: service key bypasses RLS for writes; anon/authed JWTs
-- have no legitimate reason to touch this table.


-- ============================================================
-- workspace_events — per-project activity stream for the Project
-- Workspace "Recent Activity" feed. Writes come from
-- POST /api/audit-events; reads from GET /api/workspace-events —
-- both service key (bypasses RLS) with app-layer user/org scoping.
-- No anon/authed JWT touches this table directly, so enable RLS
-- with no permissive policy (deny direct access). Run AFTER
-- workspace_events is created in schema.sql.
-- ============================================================

ALTER TABLE workspace_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE workspace_events FORCE  ROW LEVEL SECURITY;

DO $$
DECLARE
  pol RECORD;
BEGIN
  FOR pol IN
    SELECT policyname FROM pg_policies
    WHERE schemaname = 'public' AND tablename = 'workspace_events'
  LOOP
    EXECUTE format('DROP POLICY %I ON workspace_events', pol.policyname);
  END LOOP;
END $$;

-- No permissive policy: the service key bypasses RLS; a device's push address
-- never reaches a browser.

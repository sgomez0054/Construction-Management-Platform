"""

Every POST/PUT endpoint uses one of these models so bad data is rejected
at the API boundary before it reaches the database.

Design choices:
  - model_config extra='allow' on entity bodies — the dashboard stores
    the full JS object in a JSONB column, so we accept arbitrary extra
    fields while still enforcing the critical ones (id, status enums).
  - Validators are strict on IDs, but the SHAPE depends on the column.
    `user_id` / `org_id` are real UUIDs; entity primary keys are TEXT,
    minted client-side as '<prefix>' + Date.now() + rand ('inv...', 'g...',
    'tvnd...'). Asserting UUID on an entity id breaks the route silently —
    it is why no Stripe or PayPal payment reconciled for ~170 days. Use
    _require_uuid for the former and _require_safe_id for the latter.
  - Validators are lenient on optional fields (None is always acceptable).
"""

import re
from datetime import date as _date
from typing import Any, List, Optional
from pydantic import BaseModel, field_validator, model_validator, ConfigDict

# Canonical entity-id pattern, defined once in security.py and imported rather
# than restated — the UUID regex below already exists in six places across the
# repo, which is the class of bug this module is fixing.
# security.py does not import models, so there is no cycle.
from security import _SAFE_ID_RE

# ── UUID pattern ───────────────────────────────────────────────────────────────

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def _require_uuid(v: str) -> str:
    if not _UUID_RE.match(str(v or "")):
        raise ValueError(f"'{v}' is not a valid UUID")
    return v


def _require_safe_id(v: str) -> str:
    """
    Pydantic-layer twin of security.require_safe_id, for TEXT entity ids.

    require_safe_id() raises HTTPException(400) because it guards path params;
    a field_validator must raise ValueError so FastAPI renders a 422. Same
    pattern (_SAFE_ID_RE), different exception type.
    """
    if not _SAFE_ID_RE.match(str(v or "")):
        raise ValueError(f"'{v}' is not a valid entity id")
    return v


# ── Base entity body ───────────────────────────────────────────────────────────

class EntityBody(BaseModel):
    """
    Base for all entity upsert payloads.
    Requires a valid UUID id; allows any additional fields the dashboard sends.
    """
    model_config = ConfigDict(extra="allow")

    id: str

    @field_validator("id")
    @classmethod
    def id_must_be_uuid(cls, v: str) -> str:
        return _require_uuid(v)


# ── Typed entity bodies ────────────────────────────────────────────────────────

_REQUEST_STATUSES = {"new", "scheduled", "in-progress", "completed", "cancelled"}
_INVOICE_STATUSES = {"draft", "sent", "paid", "past-due", "cancelled"}
_JOB_STATUSES     = {"upcoming", "in-progress", "completed", "cancelled", "on-hold"}
_QUOTE_STATUSES   = {"draft", "awaiting-response", "changes-requested", "approved", "converted"}


class RequestBody(EntityBody):
    status: Optional[str] = "new"

    @field_validator("status")
    @classmethod
    def valid_status(cls, v: Optional[str]) -> Optional[str]:
        if v and v not in _REQUEST_STATUSES:
            raise ValueError(f"Invalid request status '{v}'. Allowed: {_REQUEST_STATUSES}")
        return v


class InvoiceBody(EntityBody):
    status: Optional[str] = "draft"

    @field_validator("status")
    @classmethod
    def valid_status(cls, v: Optional[str]) -> Optional[str]:
        if v and v not in _INVOICE_STATUSES:
            raise ValueError(f"Invalid invoice status '{v}'. Allowed: {_INVOICE_STATUSES}")
        return v


class JobBody(EntityBody):
    status: Optional[str] = "upcoming"

    @field_validator("status")
    @classmethod
    def valid_status(cls, v: Optional[str]) -> Optional[str]:
        if v and v not in _JOB_STATUSES:
            raise ValueError(f"Invalid job status '{v}'. Allowed: {_JOB_STATUSES}")
        return v


class QuoteBody(EntityBody):
    status: Optional[str] = "draft"

    @field_validator("status")
    @classmethod
    def valid_status(cls, v: Optional[str]) -> Optional[str]:
        if v and v not in _QUOTE_STATUSES:
            raise ValueError(f"Invalid quote status '{v}'. Allowed: {_QUOTE_STATUSES}")
        return v


class ClientBody(EntityBody):
    pass


class GroupBody(EntityBody):
    pass


class SimpleEntityBody(EntityBody):
    """Used for estimates, expenses, crew, materials, documents, punch_lists."""
    pass


_SAFE_DOC_ID_RE = re.compile(r'^[a-zA-Z0-9_\-]{1,128}$')
_SAFE_FILENAME_RE = re.compile(r'^[a-zA-Z0-9 ._\-()\[\]]+$')


# extension → canonical MIME (values mirror the bucket's allowed_mime_types)
_BIZDOC_EXT_MIME = {
    "pdf":  "application/pdf",
    "md":   "text/markdown",
    "csv":  "text/csv",
    "xls":  "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "doc":  "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
_BIZDOC_ALLOWED_MIME = set(_BIZDOC_EXT_MIME.values())
_BIZDOC_MAX_BYTES = 25 * 1024 * 1024  # 25 MB — matches the bucket file_size_limit


class BusinessDocUploadUrlRequest(BaseModel):
    """POST /api/business_documents/upload-url — request a signed upload URL for a Business Documents file."""
    doc_id:    str
    file_name: str
    mime_type: str
    file_size: int

    @field_validator("doc_id")
    @classmethod
    def valid_doc_id(cls, v: str) -> str:
        if not _SAFE_DOC_ID_RE.match(str(v or "")):
            raise ValueError("Invalid doc_id — must be alphanumeric/dash/underscore, max 128 chars")
        return v

    @field_validator("file_name")
    @classmethod
    def safe_file_name(cls, v: str) -> str:
        v = v.strip()
        if not v or len(v) > 255:
            raise ValueError("file_name must be 1-255 chars")
        if not _SAFE_FILENAME_RE.match(v):
            raise ValueError("file_name contains invalid characters")
        ext = v.rsplit(".", 1)[-1].lower() if "." in v else ""
        if ext not in _BIZDOC_EXT_MIME:
            raise ValueError(
                f"file type '.{ext}' not allowed. Allowed: {sorted(_BIZDOC_EXT_MIME)}"
            )
        return v

    @field_validator("mime_type")
    @classmethod
    def allowed_mime(cls, v: str) -> str:
        if v not in _BIZDOC_ALLOWED_MIME:
            raise ValueError(f"mime_type '{v}' not allowed. Allowed: {sorted(_BIZDOC_ALLOWED_MIME)}")
        return v

    @field_validator("file_size")
    @classmethod
    def size_limit(cls, v: int) -> int:
        if v <= 0 or v > _BIZDOC_MAX_BYTES:
            raise ValueError(f"file_size must be between 1 byte and {_BIZDOC_MAX_BYTES // (1024 * 1024)} MB")
        return v


# ── Job Photo Storage ──────────────────────────────────────────────────────────

_PHOTO_ALLOWED_MIME = {"image/jpeg", "image/jpg", "image/png", "image/webp"}


class JobPhotoUploadUrlRequest(BaseModel):
    """POST /api/jobs/photos/upload-url — request a signed upload URL for a job photo."""
    photo_id:  str
    job_id:    str
    file_name: str = "photo.jpg"
    mime_type: str = "image/jpeg"

    @field_validator("photo_id", "job_id")
    @classmethod
    def valid_ids(cls, v: str) -> str:
        if not re.match(r'^[a-zA-Z0-9_\-]{1,128}$', str(v or "")):
            raise ValueError(f"'{v}' must be alphanumeric/dash/underscore, max 128 chars")
        return v

    @field_validator("mime_type")
    @classmethod
    def allowed_mime(cls, v: str) -> str:
        if v not in _PHOTO_ALLOWED_MIME:
            raise ValueError(f"mime_type '{v}' not allowed")
        return v

    @field_validator("file_name")
    @classmethod
    def safe_file_name(cls, v: str) -> str:
        v = (v or "photo.jpg").strip()
        return v[:255] if len(v) > 255 else v


class JobPhotoStoragePathRequest(BaseModel):
    """Shared model for /api/jobs/photos/download-url and /delete — just a storage_path."""
    storage_path: str

    @field_validator("storage_path")
    @classmethod
    def safe_path(cls, v: str) -> str:
        v = (v or "").strip()
        if not v or len(v) > 512:
            raise ValueError("storage_path must be 1–512 chars")
        if ".." in v:
            raise ValueError("storage_path must not contain path traversal sequences")
        if "/job-photos/" not in v:
            raise ValueError("storage_path must reference the job-photos bucket")
        return v


# ── Expense Receipt Storage ────────────────────────────────────────────────────

_RECEIPT_ALLOWED_MIME = {
    "image/jpeg", "image/jpg", "image/png", "image/webp", "image/avif",
    "image/gif", "image/heic", "image/heif",
    "application/pdf",
}


class ExpenseReceiptUploadUrlRequest(BaseModel):
    """POST /api/expenses/receipts/upload-url — request a signed upload URL for an expense receipt."""
    expense_id: str
    file_id:    str = ""
    file_name:  str = "receipt.jpg"
    mime_type:  str = "image/jpeg"

    @field_validator("expense_id")
    @classmethod
    def valid_expense_id(cls, v: str) -> str:
        if not re.match(r'^[a-zA-Z0-9_\-]{1,128}$', str(v or "")):
            raise ValueError(f"'{v}' must be alphanumeric/dash/underscore, max 128 chars")
        return v

    @field_validator("file_id")
    @classmethod
    def valid_file_id(cls, v: str) -> str:
        if v == "":
            return v  # optional for legacy single-receipt clients
        if not re.match(r'^[a-zA-Z0-9_\-]{1,128}$', str(v or "")):
            raise ValueError(f"'{v}' must be alphanumeric/dash/underscore, max 128 chars")
        return v

    @field_validator("mime_type")
    @classmethod
    def allowed_mime(cls, v: str) -> str:
        if v not in _RECEIPT_ALLOWED_MIME:
            raise ValueError(f"mime_type '{v}' not allowed")
        return v

    @field_validator("file_name")
    @classmethod
    def safe_file_name(cls, v: str) -> str:
        v = (v or "receipt.jpg").strip()
        return v[:255] if len(v) > 255 else v


class ExpenseReceiptStoragePathRequest(BaseModel):
    """Shared model for /api/expenses/receipts/download-url and /delete."""
    storage_path: str

    @field_validator("storage_path")
    @classmethod
    def safe_path(cls, v: str) -> str:
        v = (v or "").strip()
        if not v or len(v) > 512:
            raise ValueError("storage_path must be 1–512 chars")
        if ".." in v:
            raise ValueError("storage_path must not contain path traversal sequences")
        if "/expense-receipts/" not in v:
            raise ValueError("storage_path must reference the expense-receipts bucket")
        return v


_QUOTE_ALLOWED_MIME = {
    "image/jpeg", "image/jpg", "image/png", "image/webp",
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


class QuoteFileUploadUrlRequest(BaseModel):
    """POST /api/quotes/files/upload-url — request a signed upload URL for a quote file."""
    quote_id:  str
    file_id:   str
    kind:      str
    file_name: str = "file"
    mime_type: str = "application/octet-stream"

    @field_validator("quote_id", "file_id")
    @classmethod
    def valid_ids(cls, v: str) -> str:
        if not re.match(r'^[a-zA-Z0-9_\-]{1,128}$', str(v or "")):
            raise ValueError(f"'{v}' must be alphanumeric/dash/underscore, max 128 chars")
        return v

    @field_validator("kind")
    @classmethod
    def valid_kind(cls, v: str) -> str:
        if v not in ("attachments", "images"):
            raise ValueError("kind must be 'attachments' or 'images'")
        return v

    @field_validator("mime_type")
    @classmethod
    def allowed_mime(cls, v: str) -> str:
        if v not in _QUOTE_ALLOWED_MIME:
            raise ValueError(f"mime_type '{v}' not allowed. Allowed: {sorted(_QUOTE_ALLOWED_MIME)}")
        return v

    @field_validator("file_name")
    @classmethod
    def safe_file_name(cls, v: str) -> str:
        v = (v or "file").strip()
        return v[:255] if len(v) > 255 else v


class QuoteFileStoragePathRequest(BaseModel):
    """Shared model for /api/quotes/files/download-url and /delete."""
    storage_path: str

    @field_validator("storage_path")
    @classmethod
    def safe_path(cls, v: str) -> str:
        v = (v or "").strip()
        if not v or len(v) > 512:
            raise ValueError("storage_path must be 1–512 chars")
        if ".." in v:
            raise ValueError("storage_path must not contain path traversal sequences")
        if "/quote-files/" not in v:
            raise ValueError("storage_path must reference the quote-files bucket")
        return v


_REQUEST_ALLOWED_MIME = {"image/jpeg", "image/jpg", "image/png", "image/webp", "application/pdf"}

_REQUEST_NOTE_ALLOWED_MIME = _REQUEST_ALLOWED_MIME | {
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/plain",
    "text/csv",
}

_REQUEST_FILE_KINDS = {"images", "notes"}


class RequestFileUploadUrlRequest(BaseModel):
    """POST /api/requests/files/upload-url — signed upload URL for a request file.

    `kind` selects both the storage sub-path and the MIME allowlist:
      images (default) — request overview photos, narrow allowlist
      notes            — note attachments, wider allowlist
    Defaulted so every pre-existing caller keeps its exact behaviour.
    """
    request_id: str
    file_id:    str
    file_name:  str = "file"
    mime_type:  str = "application/octet-stream"
    kind:       str = "images"

    @field_validator("request_id", "file_id")
    @classmethod
    def valid_ids(cls, v: str) -> str:
        if not re.match(r'^[a-zA-Z0-9_\-]{1,128}$', str(v or "")):
            raise ValueError(f"'{v}' must be alphanumeric/dash/underscore, max 128 chars")
        return v

    @field_validator("kind")
    @classmethod
    def valid_kind(cls, v: str) -> str:
        if v not in _REQUEST_FILE_KINDS:
            raise ValueError(f"kind '{v}' not allowed. Allowed: {sorted(_REQUEST_FILE_KINDS)}")
        return v

    # MIME depends on kind, so it cannot be a per-field validator — field
    # validators cannot see sibling fields and would silently apply the image
    # rule to a note attachment.
    @model_validator(mode="after")
    def allowed_mime_for_kind(self):
        allowed = _REQUEST_NOTE_ALLOWED_MIME if self.kind == "notes" else _REQUEST_ALLOWED_MIME
        if self.mime_type not in allowed:
            raise ValueError(
                f"mime_type '{self.mime_type}' not allowed for kind '{self.kind}'. "
                f"Allowed: {sorted(allowed)}"
            )
        return self

    @field_validator("file_name")
    @classmethod
    def safe_file_name(cls, v: str) -> str:
        v = (v or "file").strip()
        return v[:255] if len(v) > 255 else v


class RequestFileStoragePathRequest(BaseModel):
    """Shared model for /api/requests/files/download-url and /delete."""
    storage_path: str

    @field_validator("storage_path")
    @classmethod
    def safe_path(cls, v: str) -> str:
        v = (v or "").strip()
        if not v or len(v) > 512:
            raise ValueError("storage_path must be 1–512 chars")
        if ".." in v:
            raise ValueError("storage_path must not contain path traversal sequences")
        if "/request-files/" not in v:
            raise ValueError("storage_path must reference the request-files bucket")
        return v


_PROJDOC_ALLOWED_MIME = {
    "image/jpeg", "image/jpg", "image/png", "image/webp",
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


class ProjectDocFileUploadUrlRequest(BaseModel):
    """POST /api/projectdocs/files/upload-url — request a signed upload URL for a project document attachment."""
    job_id:    str
    doc_id:    str
    file_id:   str
    file_name: str = "file"
    mime_type: str = "application/octet-stream"

    @field_validator("job_id", "doc_id", "file_id")
    @classmethod
    def valid_ids(cls, v: str) -> str:
        if not re.match(r'^[a-zA-Z0-9_\-]{1,128}$', str(v or "")):
            raise ValueError(f"'{v}' must be alphanumeric/dash/underscore, max 128 chars")
        return v

    @field_validator("mime_type")
    @classmethod
    def allowed_mime(cls, v: str) -> str:
        if v not in _PROJDOC_ALLOWED_MIME:
            raise ValueError(f"mime_type '{v}' not allowed. Allowed: {sorted(_PROJDOC_ALLOWED_MIME)}")
        return v

    @field_validator("file_name")
    @classmethod
    def safe_file_name(cls, v: str) -> str:
        v = (v or "file").strip()
        return v[:255] if len(v) > 255 else v


class ProjectDocFileStoragePathRequest(BaseModel):
    """Shared model for /api/projectdocs/files/download-url and /delete."""
    storage_path: str

    @field_validator("storage_path")
    @classmethod
    def safe_path(cls, v: str) -> str:
        v = (v or "").strip()
        if not v or len(v) > 512:
            raise ValueError("storage_path must be 1–512 chars")
        if ".." in v:
            raise ValueError("storage_path must not contain path traversal sequences")
        if "/project-doc-files/" not in v:
            raise ValueError("storage_path must reference the project-doc-files bucket")
        return v


# ── Record attachments (invoice attachments, board task files, job attachments) ──
# Files a user attaches to a record. They used to travel inside the record as
# base64, which made the record too large to save. Stored in the
# project-doc-files bucket under a /record-files/ segment of their own.
_RECORD_FILE_KINDS = {"invoice", "task", "job"}
_RECORD_FILE_ALLOWED_MIME = {
    "image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif",
    "image/heic", "image/heif",
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/plain", "text/csv",
}


class RecordFileUploadUrlRequest(BaseModel):
    """POST /api/attachments/files/upload-url — signed upload URL for a file attached to a record."""
    kind:      str
    record_id: str
    file_id:   str
    file_name: str = "file"
    mime_type: str = "application/octet-stream"

    @field_validator("kind")
    @classmethod
    def known_kind(cls, v: str) -> str:
        if v not in _RECORD_FILE_KINDS:
            raise ValueError(f"kind must be one of {sorted(_RECORD_FILE_KINDS)}")
        return v

    @field_validator("record_id", "file_id")
    @classmethod
    def valid_ids(cls, v: str) -> str:
        if not re.match(r'^[a-zA-Z0-9_\-]{1,128}$', str(v or "")):
            raise ValueError(f"'{v}' must be alphanumeric/dash/underscore, max 128 chars")
        return v

    @field_validator("mime_type")
    @classmethod
    def allowed_mime(cls, v: str) -> str:
        if v not in _RECORD_FILE_ALLOWED_MIME:
            raise ValueError(f"mime_type '{v}' not allowed. Allowed: {sorted(_RECORD_FILE_ALLOWED_MIME)}")
        return v

    @field_validator("file_name")
    @classmethod
    def safe_file_name(cls, v: str) -> str:
        v = (v or "file").strip()
        return v[:255] if len(v) > 255 else v


class RecordFileStoragePathRequest(BaseModel):
    """Shared model for /api/attachments/files/download-url and /delete."""
    storage_path: str

    @field_validator("storage_path")
    @classmethod
    def safe_path(cls, v: str) -> str:
        v = (v or "").strip()
        if not v or len(v) > 512:
            raise ValueError("storage_path must be 1–512 chars")
        if ".." in v:
            raise ValueError("storage_path must not contain path traversal sequences")
        if "/record-files/" not in v:
            raise ValueError("storage_path must reference a record attachment")
        return v


_PUNCH_ALLOWED_MIME = {"image/jpeg", "image/jpg", "image/png", "image/webp", "application/pdf"}


class PunchFileUploadUrlRequest(BaseModel):
    """POST /api/punch/files/upload-url — request a signed upload URL for a punch-list attachment."""
    job_id:    str
    item_id:   str
    file_id:   str
    file_name: str = "file"
    mime_type: str = "application/octet-stream"

    @field_validator("job_id", "item_id", "file_id")
    @classmethod
    def valid_ids(cls, v: str) -> str:
        if not re.match(r'^[a-zA-Z0-9_\-]{1,128}$', str(v or "")):
            raise ValueError(f"'{v}' must be alphanumeric/dash/underscore, max 128 chars")
        return v

    @field_validator("mime_type")
    @classmethod
    def allowed_mime(cls, v: str) -> str:
        if v not in _PUNCH_ALLOWED_MIME:
            raise ValueError(f"mime_type '{v}' not allowed. Allowed: {sorted(_PUNCH_ALLOWED_MIME)}")
        return v

    @field_validator("file_name")
    @classmethod
    def safe_file_name(cls, v: str) -> str:
        v = (v or "file").strip()
        return v[:255] if len(v) > 255 else v


class PunchFileStoragePathRequest(BaseModel):
    """Shared model for /api/punch/files/download-url and /delete."""
    storage_path: str

    @field_validator("storage_path")
    @classmethod
    def safe_path(cls, v: str) -> str:
        v = (v or "").strip()
        if not v or len(v) > 512:
            raise ValueError("storage_path must be 1–512 chars")
        if ".." in v:
            raise ValueError("storage_path must not contain path traversal sequences")
        if "/punch-files/" not in v:
            raise ValueError("storage_path must reference the punch-files bucket")
        return v


# ── Messaging bodies ───────────────────────────────────────────────────────────
# Credentials are intentionally NOT accepted here.
# The backend fetches them from the user's stored settings in Supabase.

class SendInvoiceEmailBody(BaseModel):
    """POST /api/email/invoice — credentials come from server, not the client."""
    invoice: dict[str, Any]


class ReceiptEmailBody(BaseModel):
    """POST /api/invoices/{id}/receipt/email — the server loads the stored
    invoice and its client email itself. Only a language hint is accepted
    (the client's msgLang, resolved by the frontend); unknown values fall
    back to the invoice's own client language, then English."""
    lang: Optional[str] = None


class SendQuoteEmailBody(BaseModel):
    """POST /api/email/quote — credentials come from server, not the client."""
    quote: dict[str, Any]


class QuoteAcceptBody(BaseModel):
    """POST /api/public/quote/{token}/accept"""
    name: str
    signature_image: Optional[str] = None  # base64 data URL from canvas pad

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name is required")
        return v

    @field_validator("signature_image")
    @classmethod
    def validate_sig_image(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        if not v.startswith("data:image/"):
            raise ValueError("invalid signature image format")
        if len(v) > 200_000:
            raise ValueError("signature image too large")
        return v


class QuoteRequestChangesBody(BaseModel):
    """POST /api/public/quote/{token}/request-changes"""
    name: str
    note: Optional[str] = ""

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name is required")
        return v


class SendPunchNotifyBody(BaseModel):
    """POST /api/punch/notify — notify an assignee about a punch-list item.

    Sends an email (Resend) with attachments inlined when they're images.
    `to_email` is required. There is no SMS counterpart: the platform does not
    send text messages server-side — the punch-list "text" button opens the
    user's own messaging app via an `sms:` deep link, client-side.

    The frontend passes the item's storage_paths (already validated against the
    caller's bucket prefix on upload) — the backend re-validates them
    server-side before fetching.
    """
    to_email:   Optional[str] = ""
    # Language to WRITE the email in — the assignee's, resolved on the frontend
    # from that contact's msgLang. Unknown values fall back to English.
    lang:       Optional[str] = "en"
    assignee:   Optional[str] = "there"
    job_title:  Optional[str] = ""
    item:       dict[str, Any]            # description, dueDate, priority
    attachments: list[dict[str, Any]] = []  # [{file_id, name, mime, storage_path}]
    job_id:     Optional[str] = None


# ── Settings body ──────────────────────────────────────────────────────────────

class SettingsBody(BaseModel):
    """PUT /api/settings — accepts any settings dict."""
    model_config = ConfigDict(extra="allow")


# ── Stripe bodies ──────────────────────────────────────────────────────────────

class StripeStatusBody(BaseModel):
    """
    POST /api/stripe/status
    Accepts an optional test_key for pre-save key verification in Settings.
    If omitted, the backend uses the key already saved in user_settings.
    """
    test_key: Optional[str] = None


class OnboardStripeBody(BaseModel):
    """
    POST /api/stripe/connect/onboard
    Accepts the user's email to pre-fill the Stripe onboarding form.
    """
    email: Optional[str] = None


class CreatePaymentLinkBody(BaseModel):
    """
    POST /api/stripe/create-payment-link
    The client sends only the invoice id (TEXT PK, e.g. 'inv1756934102847k3f9').
    The backend fetches the invoice from the DB and calculates the total
    server-side — the client cannot manipulate the payment amount.

    allow_ach: when True the backend attempts to include us_bank_account as
    an accepted payment method (ACH bank transfer, 0.8% capped $5). If the
    Stripe account does not have ACH enabled the request falls back to
    card-only rather than failing.
    """
    invoice_id: str
    allow_ach: bool = True  # default True — include ACH when the account supports it

    @field_validator("invoice_id")
    @classmethod
    def validate_invoice_id(cls, v: str) -> str:
        # invoices.id is TEXT, not UUID (supabase/schema.sql:71). Requiring a
        # UUID here 422'd every real invoice, so the in-app "Generate Payment
        # Link" button was dead and only the public-token path ever worked.
        return _require_safe_id(v)


# ── PayPal bodies ───────────────────────────────────────────────────────────────

class PayPalOnboardRequest(BaseModel):
    """
    POST /api/paypal/connect/onboard
    User supplies their PayPal Business email. user_id comes from the JWT.
    """
    email: Optional[str] = None

    @field_validator("email")
    @classmethod
    def email_not_empty(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not v.strip():
            raise ValueError("email cannot be blank")
        return v.strip() if v else v


class PayPalOnboardResponse(BaseModel):
    """Returned after onboarding URL is generated."""
    onboarding_url: str


class PayPalCreateOrderRequest(BaseModel):
    """
    POST /api/paypal/create-order
    The client sends the invoice amount, label, and optional invoice_id.
    When invoice_id is supplied it is embedded in custom_id as
    "user_id:invoice_id" so the webhook can auto-mark the invoice as paid.
    """
    amount:        float
    currency:      str          = "USD"
    service_label: str
    invoice_id:    Optional[str] = None

    @field_validator("amount")
    @classmethod
    def amount_must_be_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("amount must be greater than 0")
        return round(v, 2)

    @field_validator("invoice_id")
    @classmethod
    def validate_invoice_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        # Silently drop genuinely malformed IDs rather than blocking a live
        # payment with a 422 — that intent is deliberate and preserved.
        # What was wrong: entity ids are TEXT ('inv...'), never UUIDs, so the
        # previous _require_uuid check dropped EVERY real invoice id. custom_id
        # then carried only the user id and the webhook logged "manual
        # reconciliation required" instead of marking the invoice paid.
        try:
            return _require_safe_id(v)
        except ValueError:
            return None


class PayPalCreateOrderResponse(BaseModel):
    """Returned after a PayPal order is created."""
    order_id:     str
    approval_url: str


class PayPalCaptureRequest(BaseModel):
    """
    POST /api/paypal/capture-order
    The client sends the order_id returned from PayPalCreateOrderResponse.
    """
    order_id: str


class PayPalCaptureResponse(BaseModel):
    """Returned after a PayPal order is successfully captured."""
    status:         str
    transaction_id: str
    amount:         float


class PayPalStatusResponse(BaseModel):
    """
    GET /api/paypal/connect/status
    Reflects the current state of the user's PayPal connection.
    """
    connected:   bool
    email:       Optional[str] = None
    merchant_id: Optional[str] = None


class AuditEventBatch(BaseModel):
    """
    POST /api/audit-events — client-side workspace audit events forwarded to server log.
    Each entry is a dict with ts, event, actor, projectId, detail.
    Capped at 50 events per request (enforced in handler).
    """
    events: list[dict[str, Any]]


# ── Organization / Subscription models ────────────────────────────────────────

class OrgCreate(BaseModel):
    """POST /api/org/create — body contains just the organization name."""
    name: str


class OrgSettingsUpdate(BaseModel):
    """
    PATCH /api/org/settings
    Owner-only. name and domain_lock are independently optional.
    domain_lock can only be set if the org is on the 'business' plan.
    """
    name:        Optional[str] = None
    domain_lock: Optional[str] = None


class OrgMemberRoleUpdate(BaseModel):
    """
    PATCH /api/org/members/{member_id}
    Owner-only. Updates the workspace_role stored in org_members.role.
    Valid workspace roles: owner, ops, pm, super, coord, crew.
    Also accepts legacy values: admin, member, client (pass-through).
    'client' is being phased out — clients now belong to a separate concept,
    not the org member roster.
    """
    workspace_role: str

    @field_validator("workspace_role")
    @classmethod
    def valid_role(cls, v: str) -> str:
        allowed = {"owner", "ops", "pm", "super", "coord", "crew", "client", "admin", "member"}
        v = v.strip().lower()
        if v not in allowed:
            raise ValueError(f"workspace_role must be one of: {', '.join(sorted(allowed))}")
        return v


class OrgMemberPermissionsUpdate(BaseModel):
    """
    PATCH /api/org/members/{member_id}/permissions
    Owner or org_settings.manage required.

    Body shape:
        {
          "permissions": {
            "<domain>": { "<action>": <bool>, ... },
            ...
          }
        }
    Pass `null` (or omit) to reset to role defaults. Unknown domains/actions
    are silently dropped server-side (validated against _PERMISSION_DOMAINS).
    Owner permissions are not editable — attempts to PATCH the owner's row
    are rejected with 403.
    """
    permissions: Optional[dict[str, dict[str, Any]]] = None


class InviteCreate(BaseModel):
    """POST /api/org/invite — invite a new member by email."""
    email: str

    @field_validator("email")
    @classmethod
    def valid_email(cls, v: str) -> str:
        v = v.strip().lower()
        if not v or "@" not in v:
            raise ValueError("A valid email address is required")
        return v


class InviteAccept(BaseModel):
    """
    POST /api/org/invite/accept — called after the invitee authenticates.

    """
    token:   str
    user_id: Optional[str] = None

    @field_validator("user_id")
    @classmethod
    def validate_uuid(cls, v: Optional[str]) -> Optional[str]:
        # Absent is fine — the handler ignores this field entirely. When a
        # client does send it, still require UUID shape so junk doesn't ride
        # through into logs.
        if v is None or v == "":
            return None
        from models import _require_uuid  # avoid circular at module level
        return _require_uuid(v)


class InviteSignup(BaseModel):
    """
    POST /api/org/invite/signup — create account for an invited user.
    Bypasses email confirmation because the invite link already proved ownership.
    """
    token:    str
    email:    str
    password: str
    name:     Optional[str] = None

    @field_validator("email")
    @classmethod
    def valid_email(cls, v: str) -> str:
        v = v.strip().lower()
        if not v or "@" not in v:
            raise ValueError("A valid email address is required")
        return v

    @field_validator("password")
    @classmethod
    def password_length(cls, v: str) -> str:
        if not v or len(v) < 8:
            raise ValueError("Password must be at least 8 characters")
        return v


class SubscriptionCheckout(BaseModel):
    """POST /api/org/subscription/checkout — initiate Stripe Checkout for a paid plan,
    or activate the Free plan directly (no Stripe round-trip)."""
    plan: str

    @field_validator("plan")
    @classmethod
    def valid_plan(cls, v: str) -> str:
        if v not in ("free", "starter", "pro", "business"):
            raise ValueError("plan must be 'free', 'starter', 'pro', or 'business'")
        return v


class ConsentAcceptBody(BaseModel):
    """POST /api/consent/accept — record acceptance of the current policy bundle.

    The version is echoed back from the client so we reject a stale acceptance
    (e.g. user kept a tab open through a deploy that bumped the version).
    """
    policy_version: str
    locale:         Optional[str] = None

    @field_validator("policy_version")
    @classmethod
    def non_empty_version(cls, v: str) -> str:
        v = (v or "").strip()
        if not v or len(v) > 32:
            raise ValueError("policy_version is required and must be ≤32 chars")
        return v

    @field_validator("locale")
    @classmethod
    def short_locale(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip().lower()
        if len(v) > 8:
            raise ValueError("locale must be ≤8 chars")
        return v or None



# Workflow: PayPal Payments

## Objective
Enable contractors to receive payments from their clients via PayPal, integrated
directly into the Construction Platform dashboard alongside the existing Stripe option.

## Architecture
- **Frontend**: `dashboard.html` — Settings UI (Online Payments → PayPal), invoice
  "Generate PayPal Order" button
- **Backend**: `backend/main.py` — 5 FastAPI endpoints under `/api/paypal/`
- **Database**: `user_paypal` table in Supabase — one row per user, stores
  `merchant_id`, `paypal_email`, and `onboarding_complete` flag
- **Config**: Railway environment variables — `PAYPAL_CLIENT_ID`,
  `PAYPAL_CLIENT_SECRET`, `PAYPAL_MODE`

PayPal credentials are read exclusively from Railway env vars. The dashboard
never holds or transmits the secret. Order amounts are validated server-side
before any PayPal API call is made.

---

## Initial Setup

### 1. Get sandbox credentials
1. Sign in at https://developer.paypal.com
2. Go to **My Apps & Credentials** → **Sandbox** tab
3. Click **Create App** — give it a name (e.g., "Construction Platform")
4. Copy the **Client ID** and **Secret Key** shown on the app page

### 2. Add credentials to Railway
In your Railway project → **Variables**, add:

```
PAYPAL_CLIENT_ID=<your sandbox client ID>
PAYPAL_CLIENT_SECRET=<your sandbox secret>
PAYPAL_MODE=sandbox
```

Railway redeploys automatically on save. No restart needed.

### 3. Verify the backend is live
```
GET https://api.example.com/api/paypal/status
Authorization: Bearer <user JWT>
```
Should return `{ "connected": false }` — confirms the endpoint is reachable.

---

## Client Onboarding Flow

Each Construction Platform user connects their own PayPal account through a hosted PayPal form.

1. User opens `dashboard.html` → **Settings → Online Payments → PayPal**
2. User clicks **Connect PayPal**
3. Frontend calls `POST /api/paypal/connect/onboard` (no body required)
4. Backend calls PayPal's `/v2/customer/partner-referrals` and returns an
   `onboarding_url`
5. Frontend redirects the user to that URL — PayPal hosts a KYC/consent form
6. After completing the form, PayPal redirects to:
   `dashboard.html?paypal=connected`
7. Frontend calls `GET /api/paypal/status` to confirm `connected: true`

**Note**: `onboarding_complete` is set to `true` in `user_paypal` once the user
returns and your backend confirms it with PayPal. Until then, `create-order`
returns 403.

---

## Receiving Payments (Invoice Flow)

1. Open any invoice → **Collect Payment** panel
2. Click **Generate PayPal Order**
3. Frontend calls `POST /api/paypal/create-order` with the invoice amount,
   currency, and a service label (e.g., "Invoice #0042")
4. Backend verifies `onboarding_complete = true`, then calls PayPal Orders API v2
5. Response includes `order_id` and `approval_url`
6. Frontend opens `approval_url` in a new tab — the client (the contractor's
   customer) completes payment on PayPal's hosted page
7. After paying, the client is redirected back to your app
8. Frontend calls `POST /api/paypal/capture-order` with the `order_id`
9. Backend captures the funds; response includes `status`, `transaction_id`,
   and the captured `amount`
10. Frontend updates the invoice status to "paid"

---

## Switching from Sandbox to Live

When ready to accept real payments:

1. Go to https://developer.paypal.com → **My Apps & Credentials** → **Live** tab
2. Create (or select) your Live app — copy the **Live Client ID** and **Secret**
3. In Railway → **Variables**, update:
   ```
   PAYPAL_CLIENT_ID=<live client ID>
   PAYPAL_CLIENT_SECRET=<live secret>
   PAYPAL_MODE=live
   ```
4. Railway redeploys automatically
5. All users will need to re-complete onboarding (sandbox and live accounts are
   separate in PayPal) — existing `user_paypal` rows can be cleared or users can
   click **Reconnect** in Settings

**Do not mix sandbox credentials with `PAYPAL_MODE=live` — PayPal will reject
all API calls.**

---

## API Endpoints

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/paypal/status` | JWT | Connection state for current user |
| POST | `/api/paypal/connect/onboard` | JWT | Generate PayPal onboarding URL |
| DELETE | `/api/paypal/connect/disconnect` | JWT | Remove user's PayPal connection |
| POST | `/api/paypal/create-order` | JWT | Create a PayPal Order v2 |
| POST | `/api/paypal/capture-order` | JWT | Capture an approved order |

---

## Known Constraints

- **Partner Referral vs Direct**: The onboarding flow uses PayPal's Partner
  Referral API (`/v2/customer/partner-referrals`). This requires your Construction Platform
  PayPal app to be approved as a PayPal Partner for full marketplace features.
  For simple use cases, users can alternatively connect with their own Client ID
  directly (future Settings UI option).
- **`onboarding_complete` must be set manually**: PayPal does not call a webhook
  when a user finishes onboarding. After the user returns to
  `dashboard.html?paypal=connected`, the frontend must call a backend endpoint
  (or the status check) that flips `onboarding_complete = true` in `user_paypal`.
  Until this is implemented in the Settings UI, the flag can be set manually in
  Supabase for testing.
- **No webhook auto-pay yet**: Unlike Stripe (which has a webhook that
  auto-marks invoices as paid), PayPal capture is initiated client-side after
  the payer returns. A PayPal webhook handler can be added to `main.py` later
  using `/v1/notifications/webhooks` for fully automated status updates.
- **Currency**: Defaults to USD. `currency` is accepted as a parameter in
  `create-order` if other currencies are needed.
- **Sandbox limitations**: PayPal sandbox payments do not move real money.
  Always use sandbox credentials for development and testing.

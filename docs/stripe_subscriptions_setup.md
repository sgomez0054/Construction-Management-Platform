# Stripe Billing — Subscription Setup Guide

This document covers the one-time manual steps needed in the Stripe Dashboard before the
subscription system goes live. Do these steps in **both test mode and live mode**.

---

## 1. Create Products and Prices

In the Stripe Dashboard → **Products** → **Add product**, create three products:

### Legacy Starter
- Name: `Legacy Starter`
- Pricing model: Standard pricing
- Price: **$49.00 / month** (recurring, monthly)
- Free trial: **30 days** (set via `trial_period_days = 30` on the Price object, or configure on
  the checkout session — the backend handles this via `subscription_data[trial_period_days]`)
- After saving, copy the **Price ID** (format: `price_xxx`)

### Legacy Pro
- Name: `Legacy Pro`
- Price: **$99.00 / month** (recurring, monthly)
- Free trial: **30 days**
- Copy the **Price ID**

### Legacy Business
- Name: `Legacy Business`
- Price: **$179.00 / month** (recurring, monthly)
- Free trial: **30 days**
- Copy the **Price ID**

---

## 2. Add Environment Variables

Add these to Railway (or your backend host) environment variables.

**Test mode** (run first to verify end-to-end):
```
STRIPE_PRICE_STARTER=price_test_xxx
STRIPE_PRICE_PRO=price_test_xxx
STRIPE_PRICE_BUSINESS=price_test_xxx
STRIPE_SUBSCRIPTION_WEBHOOK_SECRET=whsec_test_xxx   # see step 3
```

**Live mode** (after testing):
```
STRIPE_PRICE_STARTER=price_live_xxx
STRIPE_PRICE_PRO=price_live_xxx
STRIPE_PRICE_BUSINESS=price_live_xxx
STRIPE_SUBSCRIPTION_WEBHOOK_SECRET=whsec_live_xxx   # see step 3
```

> These are entirely separate from the existing `STRIPE_PLATFORM_*` variables used for Stripe
> Connect invoice payments. Do not reuse or mix those secrets.

---

## 3. Register the Subscription Webhook

In the Stripe Dashboard → **Developers** → **Webhooks** → **Add endpoint**:

- **Endpoint URL**:
  ```
  https://api.example.com/api/org/subscription/webhook
  ```
- **Events to listen for**:
  - `checkout.session.completed`
  - `customer.subscription.updated`
  - `customer.subscription.deleted`
  - `invoice.payment_failed`

After creating the endpoint, click **Reveal signing secret** and copy the `whsec_xxx` value.
Add it as `STRIPE_SUBSCRIPTION_WEBHOOK_SECRET` in Railway.

> This webhook uses `STRIPE_SUBSCRIPTION_WEBHOOK_SECRET` for signature verification.
> The existing platform webhook at `/api/stripe/platform-webhook` uses
> `STRIPE_PLATFORM_WEBHOOK_SECRET`. These are two different endpoints with two different secrets.

---

## 4. Enable the Customer Portal

In the Stripe Dashboard → **Settings** → **Billing** → **Customer portal**:

- Turn on the Customer Portal
- Enable: Allow customers to cancel subscriptions, update payment methods, view invoices
- Save the configuration

The backend calls `POST /api/org/subscription/portal` to create a portal session for the org
owner to manage their subscription without touching any code.

---

## 5. Plan → member_cap Mapping

| Plan      | Price ID env var         | Monthly price | member_cap |
|-----------|--------------------------|---------------|------------|
| starter   | STRIPE_PRICE_STARTER     | $49           | 10         |
| pro       | STRIPE_PRICE_PRO         | $99           | 20         |
| business  | STRIPE_PRICE_BUSINESS    | $179          | 50         |

The backend resolves the plan name from the Stripe Price ID by comparing
`price_id == os.getenv("STRIPE_PRICE_STARTER")` etc. in the webhook handler.

---

## 6. Testing Checklist

Use Stripe's test card `4242 4242 4242 4242` (any future expiry, any CVC).

1. Create an org in the dashboard (Settings → Subscription → Create Organization)
2. Click **Upgrade Plan** → select Starter → should redirect to Stripe Checkout
3. Complete checkout → Stripe fires `checkout.session.completed` → org row updated
4. Verify `stripe_subscription_status = 'trialing'` in the `organizations` table
5. In Stripe Dashboard → simulate `invoice.payment_failed` → verify status becomes `past_due`
6. Simulate subscription cancellation → verify status becomes `canceled`
7. Test the Customer Portal link (Manage Billing button)

---

## 7. Going Live

1. Repeat steps 1–3 in **live mode** in the Stripe Dashboard
2. Replace test Price IDs and webhook secret with live equivalents in Railway
3. Deploy
4. Verify with a real $0 trial checkout

---

## Notes

- The 30-day trial is enforced via `subscription_data[trial_period_days]=30` in the
  Checkout Session. No credit card is required until the trial ends (Stripe default).
- If any `STRIPE_PRICE_*` or `STRIPE_SUBSCRIPTION_WEBHOOK_SECRET` env vars are missing,
  the subscription endpoints return **503** so the app never crashes on startup.
- Stripe Connect (invoice payments) and Stripe Billing (subscriptions) share the same
  `STRIPE_PLATFORM_SECRET_KEY` platform key but use separate webhook secrets.

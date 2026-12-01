# Workflow: PayPal Integration Testing

## Prerequisites
- Backend deployed to Railway (or running locally via `uvicorn main:app --reload`)
- `dashboard.html` served from a local server or Vercel preview
- A PayPal developer account at developer.paypal.com (free, uses your personal PayPal login)

---

## Part 1 — Create Sandbox Accounts

PayPal provides two types of sandbox accounts: **Business** (the contractor/seller)
and **Personal** (the client/buyer). You need both.

1. Go to https://developer.paypal.com and sign in with your PayPal account.

2. In the left sidebar click **Testing → Sandbox Accounts**.

3. You will see two pre-created accounts — one `Business` and one `Personal`.
   If they are missing, click **Create Account** for each type.

4. Click the **Business** account row → **View/Edit Account** → note:
   - Email address (e.g. `sb-xxxxx@business.example.com`)
   - Password (shown under the account details panel)
   - This account acts as the contractor receiving payments.

5. Click the **Personal** account row → **View/Edit Account** → note:
   - Email address (e.g. `sb-yyyyy@personal.example.com`)
   - Password
   - This account acts as the client paying an invoice.

6. Go to **Apps & Credentials** → confirm you are on the **Sandbox** tab.

7. Click **Create App** (or use the default app PayPal creates).
   - App Type: **Merchant**
   - Name: `Construction Platform-Sandbox`

8. After creation, copy:
   - **Client ID** — starts with `AY...` or `AT...`
   - **Secret** — click "Show" to reveal

---

## Part 2 — Configure Backend for Sandbox

9. Open `backend/.env` (copy from `backend/.env.example` if it doesn't exist).

10. Set the following values:
    ```
    PAYPAL_CLIENT_ID=<Client ID from step 8>
    PAYPAL_CLIENT_SECRET=<Secret from step 8>
    PAYPAL_MODE=sandbox
    ```

11. Set `FRONTEND_URL` to wherever your dashboard is running:
    ```
    FRONTEND_URL=http://localhost:5500
    ```
    This is the base URL PayPal will redirect back to after onboarding
    (`dashboard.html?paypal=connected`).

12. If running the backend locally, restart uvicorn to pick up the new env vars:
    ```
    uvicorn main:app --reload
    ```

13. Confirm the backend is reading the vars correctly:
    ```
    curl http://localhost:8000/api/paypal/status \
      -H "Authorization: Bearer <your test JWT>"
    ```
    Expected: `{"connected": false, "email": null, "merchant_id": null}`

---

## Part 3 — Test the Onboarding Flow

14. Open `dashboard.html` in a browser and sign in.

15. Go to **Settings → Online Payments → PayPal tab**.

16. The panel should show "Connect your PayPal account" with a "Connect PayPal" button.
    If it shows an error instead, check that the backend is running and the JWT is valid.

17. Click **Connect PayPal**.
    - The button should change to "Connecting…" briefly.
    - A new tab should open pointing to `sandbox.paypal.com/...`.
    - The original tab should update to "PayPal opened in a new tab — complete setup there".

18. In the new tab, sign in with the **Business** sandbox account from step 4.

19. Complete the consent/onboarding form PayPal presents (takes ~1 minute).

20. After submitting, PayPal will redirect back to:
    `http://localhost:5500/dashboard.html?paypal=connected`

21. The dashboard should automatically:
    - Call `GET /api/paypal/status`
    - Show the green "PayPal Connected" badge with the sandbox email
    - Scroll to the Payments section

22. **Known gap**: `onboarding_complete` in the `user_paypal` table is currently set
    to `false` by the onboard endpoint and must be flipped manually for order creation
    to work (the capture endpoint guards on this flag). To do this in Supabase:
    ```sql
    UPDATE user_paypal
    SET onboarding_complete = true
    WHERE user_id = '<your test user UUID>';
    ```
    This step will be replaced by a PayPal webhook or a status-check endpoint in a
    future update.

---

## Part 4 — Simulate a Full Payment

23. Navigate to any invoice in the dashboard.

24. Call `renderPayPalPayButton` in the browser console to test it standalone:
    ```javascript
    var testDiv = document.createElement('div');
    document.body.appendChild(testDiv);
    renderPayPalPayButton(testDiv, {
      amount: 150.00,
      currency: 'USD',
      serviceLabel: 'Test Invoice #0001',
      onSuccess: function(d){ console.log('SUCCESS', d); },
      onError:   function(e){ console.log('ERROR',   e); }
    });
    ```

25. Click the **Pay with PayPal** button that appears.
    - A popup should open pointing to sandbox PayPal checkout.
    - The button should change to "Waiting for payment…".

26. In the popup, sign in with the **Personal** sandbox account from step 5.

27. Review the payment summary and click **Pay Now**.

28. Close the popup (or PayPal closes it automatically after payment).

29. The dashboard button should change to "Confirming…" and then "✓ Payment received".

30. Check the browser console for the `onSuccess` log — it should contain:
    - `status: "COMPLETED"`
    - `transaction_id: "..."` — a PayPal capture ID (starts with numbers)
    - `amount: 150` — the captured value

---

## Part 5 — Confirm in PayPal Developer Dashboard

31. Go to https://developer.paypal.com → **Testing → Sandbox → Activity**.

32. Select your **Business** sandbox account from the dropdown.

33. You should see one completed transaction matching the amount from step 24.

34. Click the transaction → confirm:
    - Status: **Completed**
    - Gross amount: $150.00 USD
    - `custom_id` field: your test user's UUID (set by `create-order` for reconciliation)

35. Optionally, log in to sandbox PayPal directly at https://sandbox.paypal.com
    using the Business account credentials (step 4) to see the transaction in the
    standard PayPal UI.

36. Go to **Notifications → Webhooks** in the developer dashboard if you want to
    verify event payloads. No webhook handler is implemented yet — this is logged
    for future reference.

---

## Part 6 — Disconnect and Reconnect Test

37. In Settings → Online Payments → PayPal, click **Disconnect PayPal Account**.

38. Confirm the dialog. The panel should revert to "Connect your PayPal account".

39. Check Supabase `user_paypal` table — the row for your user should be deleted.

40. Reconnect using steps 16–22 to confirm the full round-trip works cleanly.

---

## Part 7 — Going Live

When you are ready to accept real payments, make the following changes only.
Do not mix sandbox credentials with `PAYPAL_MODE=live`.

41. Go to https://developer.paypal.com → **Apps & Credentials** → **Live tab**.

42. Create a new app (or use an existing one) and copy the **Live Client ID** and
    **Live Secret**. These are different values from the sandbox credentials.

43. In Railway → **Variables**, update:
    ```
    PAYPAL_CLIENT_ID=<live Client ID>
    PAYPAL_CLIENT_SECRET=<live Secret>
    PAYPAL_MODE=live
    FRONTEND_URL=https://app.example.com
    ```
    Railway redeploys automatically.

44. Update `FRONTEND_URL` to the production Vercel URL so PayPal redirects land
    on the live dashboard after onboarding, not localhost.

45. Any existing users with sandbox connections will need to reconnect — their
    `user_paypal` rows reference sandbox merchant IDs which are invalid in live mode.
    Either clear the table or have users click Disconnect → Reconnect in Settings.

46. Run a real test payment of $1.00 with a real PayPal account to confirm
    end-to-end before announcing the feature to users.

47. Check Railway logs after the first live payment to confirm no 502 errors from
    the PayPal API. If you see `PayPal auth failed`, the credentials are mismatched
    with `PAYPAL_MODE` — double check step 43.

---

## Quick Reference — Sandbox URLs

| Resource | URL |
|---|---|
| Developer dashboard | https://developer.paypal.com |
| Sandbox account login | https://sandbox.paypal.com |
| Sandbox activity log | developer.paypal.com → Testing → Sandbox → Activity |
| Orders API docs | https://developer.paypal.com/docs/api/orders/v2/ |
| Partner Referrals docs | https://developer.paypal.com/docs/multiparty/seller-onboarding/ |

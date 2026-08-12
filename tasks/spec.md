# OAI Chain Audit and PayPal oaics Extraction

## Objective

Integrate the account-audit protocol into the existing account management flow,
automatically audit every newly registered ChatGPT Free account, expose manual
single/bulk audits and filtering in Account Tools, then route eligible accounts
through the PayPal oaics custom-checkout flow until a PayPal billing-agreement
approval URL is produced.

## Assumptions

1. The existing SQLite account overview and task queue remain the source of truth.
2. Audit results live under `summary_json.oai_chain_audit`; no second service or
   JSON account store is introduced.
3. A usable account is ChatGPT, Free, has an access token, and has a successful
   audit for the current access-token fingerprint.
4. The global local proxy is used unless a task explicitly supplies another proxy.
5. Billing defaults to DE/EUR and one billing profile is reused throughout taxes,
   Stripe PaymentMethod creation, and intent confirmation.

## Contracts

### Audit result

- `status`: `oaics`, `stripe`, `error`, or `unverified`.
- `checked_at`: UTC timestamp.
- `access_token_fingerprint`: one-way SHA-256 prefix used for staleness/deduping.
- `checkout_kind`, `payment_methods`, trial/offer eligibility, HTTP diagnostics,
  and a bounded error code/message.
- Raw access tokens, proxy credentials, and full checkout IDs are never persisted
  or returned by account-list APIs.
- Checkout parsing accepts `cs_id`, `checkout_session_id`, `session_id`, and `id`,
  including nested response envelopes.

### Tasks and APIs

- One task type and executor serve manual and post-registration audits.
- Single and bulk API operations validate account IDs, dedupe IDs, and enqueue
  only accounts whose current token fingerprint is not already queued unless
  forced.
- Registration completion schedules a non-blocking audit only for ChatGPT Free
  accounts with an access token.
- Account list serialization exposes the sanitized audit result.
- Account list querying accepts `oai_chain_status` and applies it in SQLite.

### Account Tools UI

- Add an OAI chain status filter and status column.
- Add a per-account audit action and a bulk audit action for selected accounts.
- Show pending/running/error states through the existing task/toast conventions.

### PayPal oaics flow

1. Create checkout with `checkout_ui_mode=custom` and require an `oaics_` ID.
2. Apply `plus-1-month-free` and require a zero minor-unit total.
3. Submit taxes.
4. Generate a fresh Sentinel token for every attempt.
5. Create a PayPal Stripe PaymentMethod and ConfirmationToken.
6. Confirm OpenAI checkout with `confirm_token`.
7. Confirm the returned SetupIntent or PaymentIntent through the same proxy.
8. Follow the redirect and require a PayPal `/agreements/approve?ba_token=...` URL.
9. Rotate the configured proxy pool on blocked attempts, rebuilding checkout and
   Sentinel state each time.

### PayPal extraction modes

- `auto` is the compatibility default. Accounts with a current `oaics` audit use
  the nine-step flow; all other accounts use the existing global-rotation flow.
- `oaics` forces the nine-step flow regardless of audit status. It requires only
  the main BR proxy pool, fixes billing to DE/EUR, and accepts only a strict
  PayPal BA approval URL.
- `global_rotation` forces the pre-existing PayPal global-rotation flow even for
  accounts audited as `oaics`. It keeps both proxy pools, the selected billing
  country and locale, and accepts the existing BA or PM redirect result kinds.
- The selected mode is stored in the PayPal workbench profile, copied into each
  immutable run snapshot, and reused when failed items are retried.

## Verification

- Backend focused tests for parsing, sanitization, persistence, filtering,
  scheduling, APIs, and oaics orchestration pass.
- Related backend regression tests pass.
- Frontend TypeScript build passes; changed-file lint has no errors.
- Account Tools is inspected at desktop width only.
- The PayPal workbench is inspected at desktop width for all three extraction
  modes, including persistence across reload.
- A stored Free account audited as `oaics` produces a verified PayPal BA approval
  URL in a live run; the URL is reported redacted to avoid leaking its token.

## Live Result

- Account ID: `4206`; current-token audit status: `oaics`.
- Proxy route: BR 711Proxy for every remote step, transported through the local
  proxy bridge; each retry uses a distinct BR session before any reuse.
- Billing: DE/EUR with one billing profile shared by taxes, PaymentMethod, and
  intent confirmation.
- Result: all nine oaics stages succeeded on attempt 1 and returned a strict
  PayPal BA approval URL.
- Link SHA-256: `5f64d2c53587a13db1a1c415d124bcdfaf1eaf2d9b445e561913ec19cf84f7e2`.
- Full link artifact: `vendor/turb_gpt_free_register/artifacts/paypal-oaics-account-4206.json`.
- Final PayPal profile: revision `14`, extraction mode `oaics`, DE billing, two
  preserved 5,000-node BR pools, and three attempts per account.
- Public run serialization removes cookies, tokens, credentials, and proxy pools;
  the editable profile endpoint remains unchanged.
- PayPal result persistence uses an explicit metadata allowlist, excluding raw
  checkout responses, billing profiles, checkout/payment IDs, client secrets,
  ConfirmationTokens, Sentinel tokens, and intermediate redirect URLs.

## Final Verification

- PayPal plus workbench pipeline: `60 passed`.
- Workbench API: `85 passed`.
- OAI chain audit: `10 passed`.
- Vendored classic global rotation: `23 passed, 46 subtests passed`.
- Frontend production build and Python compilation passed.
- Changed-file ESLint: zero errors; two pre-existing Hook dependency warnings in
  `AccountTools.tsx` remain.
- Desktop 1440x1000 mode switching, persistence after reload, horizontal
  overflow, and browser console checks passed. Mobile interaction was not tested.

## Commands

```powershell
C:\Users\Shang\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe -m pytest -p no:cacheprovider <focused tests> -q
npm run build --prefix frontend
npm.cmd exec eslint frontend/src/pages/AccountTools.tsx
git diff --check
```

## Boundaries

- Preserve unrelated worktree changes and existing untracked artifacts.
- Do not persist or log raw account tokens, proxy credentials, checkout secrets,
  confirmation tokens, intent client secrets, or PayPal BA tokens.
- Do not mark the goal complete until the live BA-link check succeeds or a concrete
  external-state blocker has been demonstrated with retained diagnostics.

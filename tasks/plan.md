# Implementation Plan

## Phase 1: Native OAI audit service

- Add failing tests for checkout response parsing, including `cs_id` and nested
  envelopes, status classification, token fingerprinting, and sanitization.
- Implement a focused audit module using the existing `curl_cffi` dependency.

## Phase 2: Persistence, task queue, and APIs

- Persist sanitized results in account overview summary JSON.
- Add the shared audit task creator/executor with queued-token deduplication.
- Add single and bulk audit endpoints.
- Add account list serialization and `oai_chain_status` filtering.
- Schedule audits after all successful ChatGPT Free registration paths and after
  subscription verification first confirms an account as Free.

## Phase 3: Account Tools UI

- Extend frontend account/list/task types.
- Add status filter, column, row action, and selected-account bulk action.
- Build, lint, and inspect responsive and interaction states.

## Phase 4: PayPal oaics extraction

- Keep the existing hosted-checkout path intact for Stripe sessions.
- Implement the custom-checkout oaics orchestration and protocol helpers.
- Enforce zero total, identifiers, consistent billing/proxy state, fresh Sentinel
  per retry, intent confirmation, and strict BA URL validation.
- Wire the bridge entry point to select oaics for audited eligible accounts.

## Phase 4a: Switchable PayPal extraction

- Preserve the existing global-rotation implementation as an explicit mode.
- Add `auto`, forced `oaics`, and forced `global_rotation` routing at the profile,
  run snapshot, bridge, allocator, and extraction boundaries.
- Make proxy requirements and billing controls mode-aware in the desktop UI.
- Persist the verified BR plus DE/EUR profile with `oaics` selected while keeping
  the other two modes available from the workbench.

## Phase 5: Live verification and review

- Audit stored Free accounts and select only a current `oaics` result.
- Run PayPal extraction through BR proxies with DE/EUR billing and verify the
  terminal BA approval URL.
- Run focused and related tests, frontend checks, `git diff --check`, and a final
  correctness/security review.
- Verify all extraction-mode controls and persistence at desktop width; mobile
  interaction testing is outside this task.

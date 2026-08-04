# Direct-card extension

The direct-card protocol is integrated as an isolated runtime rather than as a
new branch inside the existing workbench pipeline. This keeps `core/*`, the
Kakao workflow, and existing task/database behavior unchanged.

## Runtime boundary

- Protocol source: `extensions/direct_card/core/` and `flow.py`
- FastAPI adapter: `extensions/direct_card/service.py` and `api/direct_card.py`
- Configuration snapshot: `extensions/direct_card/config.json`
- Sticky fingerprints: `${APP_DATA_DIR}/direct_card/fingerprint_profiles.json`
- Tasks: process memory only; an application restart clears them
- Stop behavior: stop scheduling new accounts while submitted accounts finish
- Capacity: at most 100 queued/running tasks in the process
- Network access: loopback only unless `APP_PASSWORD` enables application auth
- Proxy roles: pool 1 uses the configured US/USD bind-payment region; pool 2
  uses the configured PH/PHP checkout-link region

The browser creates Stripe PaymentMethods through Stripe Elements. Raw card
numbers and CVC values never enter the application API, and billing addresses
come from the vendored address-only provider. The task adapter also
does not persist Access Tokens, proxy credentials, PaymentMethod IDs, or billing
addresses in the application database or task results.

## API

- `GET /api/direct-card/info`
- `POST /api/direct-card/fingerprints/allocate`
- `POST /api/direct-card/fingerprints/allocate-batch`
- `POST /api/direct-card/billing-address`
- `POST /api/direct-card/preflight`
- `POST /api/direct-card/tasks`
- `POST /api/direct-card/tasks/batch`
- `GET /api/direct-card/tasks/{task_id}`
- `POST /api/direct-card/tasks/clear`

The batch endpoint accepts at most 50 accounts and releases a wave against one
shared start timestamp. Supported modes are `full`, `bind_only`, `link_pay`,
and `link_only`.

See `UPSTREAM.md` for snapshot provenance and licensing notes.

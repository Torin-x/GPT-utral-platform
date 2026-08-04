# Direct-card extension

The direct-card protocol is integrated as an isolated runtime rather than as a
new branch inside the existing workbench pipeline. This keeps `core/*`, the
Kakao workflow, and existing task/database behavior unchanged.

## Runtime boundary

- Protocol source: `extensions/direct_card/core/` and `flow.py`
- FastAPI adapter: `extensions/direct_card/service.py` and `api/direct_card.py`
- Configuration snapshot: `extensions/direct_card/config.json`
- Sticky fingerprints: `${APP_DATA_DIR}/direct_card/fingerprint_profiles.json`
- Saved business proxy pools: project database profile `direct_card`
- Tasks: process memory only; an application restart clears them
- Stop behavior: stop scheduling new accounts while submitted accounts finish
- Capacity: at most 100 queued/running tasks in the process
- Network access: loopback only unless `APP_PASSWORD` enables application auth
- Proxy roles: pool 1 uses the configured US/USD bind-payment region; pool 2
  uses the configured PH/PHP checkout-link region

Remote HTTP proxy nodes use the same local HTTP/1.0 CONNECT compatibility
bridge as the Kakao workbench. The outer route is read from the complete
`global_local_proxy_url` value in general settings; the separate port field is
ignored. The browser creates Stripe PaymentMethods through Stripe Elements. Raw card
numbers and CVC values never enter the application API, and billing addresses
come from the vendored address-only provider. The task adapter also
does not persist Access Tokens, PaymentMethod IDs, or billing addresses in the
application database or task results. Business proxy credentials are persisted
only when the user saves the direct-card proxy pools.

## API

- `GET /api/direct-card/info`
- `GET /api/direct-card/profile`
- `PUT /api/direct-card/profile`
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

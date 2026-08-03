# Direct-card protocol snapshot

This extension was imported on 2026-08-04 from the user-provided `zhika`
project snapshot. The corresponding source archive has SHA-256:

`5D0177B7737C3FD5CF055B6305AFB965026851167CD51565E21C94E0EDA93AB0`

The upstream snapshot did not include an explicit software license. Confirm
redistribution rights before publishing binaries or source outside the
authorized project environment.

Vendored protocol files kept byte-for-byte from the snapshot:

- `core/card_payment.py`
- `core/ph_shortlink_extractor.py`
- `core/register_profile.py`
- `core/__init__.py`

Integration-only changes:

- `flow.py` uses package-relative imports and the local `config.json`.
- `core/fingerprint_store.py` stores runtime fingerprints under the main
  application's data directory instead of the source tree.
- `service.py` and `api/direct_card.py` adapt the synchronous protocol to the
  authenticated FastAPI application without writing tokens, proxies, payment
  methods, or billing data to the project database.

Excluded from the import: virtual environments, caches, launch scripts, the
standalone web UI, archives, and the upstream runtime fingerprint store.

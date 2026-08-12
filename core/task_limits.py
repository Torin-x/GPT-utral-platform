"""Shared task concurrency limits."""

MAX_CODEX_OAUTH_CONCURRENCY = 20
MAX_OAI_CHAIN_AUDIT_CONCURRENCY = 10

# PayPal and other payment-link workbenches execute several independent
# account flows inside one task.  Keep this separate from the Codex OAuth
# limit so a workbench request is not accidentally capped at the OAuth value.
MAX_WORKBENCH_CONCURRENCY = 50

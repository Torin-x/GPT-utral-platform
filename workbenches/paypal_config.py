from __future__ import annotations

import re
from typing import Any

from workbenches.proxy_config import normalized_paypal_proxy_pool


PAYPAL_GLOBAL_BILLING_COUNTRIES = (
    "JP",
    "BR",
    "US",
    "GB",
    "IN",
    "ID",
    "TH",
    "KR",
    "CH",
    "SG",
    "PL",
    "MY",
    "NL",
    "AE",
    "AT",
    "DE",
    "UA",
    "VN",
    "PH",
    "BA",
    "BH",
)
PAYPAL_GLOBAL_PAYMENT_LOCALES = (
    "en",
    "zh-CN",
    "zh-TW",
    "ja",
    "ko",
    "nl",
    "de",
    "fr",
    "es",
    "id",
    "pt-BR",
)
PAYPAL_EXTRACTION_MODES = (
    "auto",
    "oaics",
    "cs",
)
PAYPAL_GLOBAL_FLOW_BUILD = (
    "explicit_pm_fallback_v7_ba_or_pm_compact403_21country_ba_bh_20260728"
)
_PAYPAL_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = int(default)
    return max(minimum, min(maximum, parsed))


def canonical_paypal_config(config: dict[str, Any]) -> dict[str, Any]:
    data = dict(config or {})
    main_pool = data.get("paypal_main_proxy_pool") or data.get("paypal_gb_proxy_pool")
    promotion_pool = data.get("paypal_promotion_proxy_pool") or data.get(
        "paypal_jp_proxy_pool"
    )
    country = str(
        data.get("paypal_billing_country")
        or data.get("paypal_checkout_country")
        or "JP"
    ).strip().upper()
    if country == "UK":
        country = "GB"
    if country not in PAYPAL_GLOBAL_BILLING_COUNTRIES:
        country = "JP"
    locale = str(data.get("paypal_payment_locale") or "en").strip()
    if locale not in PAYPAL_GLOBAL_PAYMENT_LOCALES:
        locale = "en"
    extraction_mode = str(
        data.get("paypal_extraction_mode") or "auto"
    ).strip().lower()
    if extraction_mode == "global_rotation":
        extraction_mode = "cs"
    if extraction_mode not in PAYPAL_EXTRACTION_MODES:
        extraction_mode = "auto"

    data["paypal_main_proxy_pool"] = normalized_paypal_proxy_pool(str(main_pool or ""))
    data["paypal_promotion_proxy_pool"] = normalized_paypal_proxy_pool(
        str(promotion_pool or "")
    )
    data["paypal_billing_country"] = country
    data["paypal_payment_locale"] = locale
    data["paypal_extraction_mode"] = extraction_mode
    billing_email = str(data.get("paypal_billing_email") or "").strip()
    # An empty value deliberately means "generate a fresh billing email for
    # each attempt". Never preserve UI placeholders or malformed values.
    data["paypal_billing_email"] = (
        billing_email if _PAYPAL_EMAIL_RE.fullmatch(billing_email) else ""
    )
    data["paypal_chatgpt_cookie"] = str(
        data.get("paypal_chatgpt_cookie") or ""
    ).strip()
    data["paypal_max_attempts"] = _bounded_int(
        data.get("paypal_max_attempts"), 100, 1, 500
    )
    data["paypal_apply_promotion"] = True
    data["paypal_result_mode"] = "ba"
    data["paypal_main_country"] = country
    data["paypal_flow_build"] = PAYPAL_GLOBAL_FLOW_BUILD

    for obsolete in (
        "paypal_gb_proxy_pool",
        "paypal_jp_proxy_pool",
        "paypal_outer_proxy",
        "paypal_timeout",
        "paypal_checkout_country",
        "paypal_provider_country",
        "paypal_approve_country",
        "paypal_promotion_country",
    ):
        data.pop(obsolete, None)
    return data

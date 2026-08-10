from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass, replace
from typing import Protocol

from extensions.gopay_link_extractor.proxy import ProxySpec


class ProviderError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class FinalReviewBlocked(ProviderError):
    def __init__(self):
        super().__init__("FINAL_REVIEW_BLOCKED", "最终确认暂未通过")


@dataclass(frozen=True, slots=True)
class CheckoutSession:
    id: str
    protocol: str
    methods: list[str]
    amount: int
    currency: str
    scenario: str


class ProviderAdapter(Protocol):
    async def create_checkout(self, at: str, payment_proxy: ProxySpec) -> CheckoutSession: ...

    async def apply_promotion(
        self,
        checkout: CheckoutSession,
        promo_proxy: ProxySpec,
    ) -> CheckoutSession: ...

    async def confirm(
        self,
        checkout: CheckoutSession,
        payment_proxy: ProxySpec,
        attempt: int,
    ) -> str: ...


class LocalFixtureProvider:
    """Deterministic provider fixture; it performs no external network calls."""

    def __init__(self, result_path_prefix: str = "/gopay-link-demo/provider") -> None:
        self.result_path_prefix = result_path_prefix.rstrip("/")

    async def _pause(self, scenario: str) -> None:
        await asyncio.sleep(0.08 if "slow" in scenario.lower() else 0)

    async def create_checkout(self, at: str, payment_proxy: ProxySpec) -> CheckoutSession:
        await self._pause(at)
        scenario = at.lower()
        if "token-invalid" in scenario:
            raise ProviderError("TOKEN_INVALID", "AT 校验未通过")
        digest = hashlib.sha256(at.encode("utf-8")).hexdigest()[:20]
        methods = ["card", "link"] if "no-gopay" in scenario else ["card", "link", "gopay"]
        return CheckoutSession(
            id=f"cs_test_{digest}",
            protocol="stripe",
            methods=methods,
            amount=150_000,
            currency="IDR",
            scenario=scenario,
        )

    async def apply_promotion(
        self,
        checkout: CheckoutSession,
        promo_proxy: ProxySpec,
    ) -> CheckoutSession:
        await self._pause(checkout.scenario)
        amount = checkout.amount if "nonzero" in checkout.scenario else 0
        return replace(checkout, amount=amount)

    async def confirm(
        self,
        checkout: CheckoutSession,
        payment_proxy: ProxySpec,
        attempt: int,
    ) -> str:
        await self._pause(checkout.scenario)
        match = re.search(r"blocked-(\d+)", checkout.scenario)
        blocked_attempts = int(match.group(1)) if match else 0
        if attempt <= blocked_attempts:
            raise FinalReviewBlocked()
        return f"{self.result_path_prefix}/{checkout.id}"


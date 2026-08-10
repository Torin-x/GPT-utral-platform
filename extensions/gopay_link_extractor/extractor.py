from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable

from extensions.gopay_link_extractor.models import (
    ExtractionRequest,
    ExtractionResult,
    ProgressEvent,
)
from extensions.gopay_link_extractor.provider import (
    FinalReviewBlocked,
    ProviderAdapter,
    ProviderError,
)
from extensions.gopay_link_extractor.proxy import ProxySpec, ProxyValidationError


ProgressCallback = Callable[[ProgressEvent], object]


class Extractor:
    def __init__(self, provider: ProviderAdapter, max_retries: int = 20):
        self.provider = provider
        self.max_retries = max_retries

    async def _emit(self, callback: ProgressCallback, event: ProgressEvent) -> None:
        result = callback(event)
        if inspect.isawaitable(result):
            await result

    @staticmethod
    def _cancelled(cancel_event: asyncio.Event) -> None:
        if cancel_event.is_set():
            raise asyncio.CancelledError

    async def run(
        self,
        request: ExtractionRequest,
        progress: ProgressCallback,
        cancel_event: asyncio.Event,
    ) -> ExtractionResult:
        payment: ProxySpec | None = None
        promo: ProxySpec | None = None
        try:
            self._cancelled(cancel_event)
            await self._emit(progress, ProgressEvent(step="proxy", message="校验印尼与泰国出口"))
            payment = ProxySpec.parse(request.indonesia_proxy, "ID")
            promo = ProxySpec.parse(request.thailand_proxy, "TH")
            await self._emit(
                progress,
                ProgressEvent(
                    step="proxy",
                    message="出口格式与国家标记已校验",
                    state="done",
                    details={"payment": payment.redacted_url, "promotion": promo.redacted_url},
                ),
            )

            self._cancelled(cancel_event)
            await self._emit(progress, ProgressEvent(step="checkout", message="创建本地结账会话"))
            checkout = await self.provider.create_checkout(request.at, payment)
            await self._emit(
                progress,
                ProgressEvent(
                    step="checkout",
                    message="结账会话已创建",
                    state="done",
                    details={"protocol": checkout.protocol},
                ),
            )

            self._cancelled(cancel_event)
            await self._emit(
                progress,
                ProgressEvent(
                    step="methods",
                    message="支付方式已读取",
                    state="done",
                    details={"methods": checkout.methods},
                ),
            )
            if "gopay" not in checkout.methods:
                return self._failure(
                    "GOPAY_UNAVAILABLE",
                    "当前会话未返回 GoPay",
                    checkout,
                    payment,
                    promo,
                )

            self._cancelled(cancel_event)
            await self._emit(progress, ProgressEvent(step="promotion", message="使用泰国出口计算优惠"))
            checkout = await self.provider.apply_promotion(checkout, promo)
            await self._emit(
                progress,
                ProgressEvent(
                    step="promotion",
                    message=f"金额校验完成：{checkout.amount} {checkout.currency}",
                    state="done" if checkout.amount == 0 else "warning",
                    details={"amount": checkout.amount, "currency": checkout.currency},
                ),
            )
            if checkout.amount != 0:
                return self._failure(
                    "AMOUNT_NOT_ZERO",
                    "优惠后金额不是 0",
                    checkout,
                    payment,
                    promo,
                )

            for attempt in range(1, self.max_retries + 2):
                self._cancelled(cancel_event)
                try:
                    await self._emit(
                        progress,
                        ProgressEvent(
                            step="confirm",
                            message=f"最终确认，第 {attempt} 次",
                            details={"attempt": attempt},
                        ),
                    )
                    provider_url = await self.provider.confirm(checkout, payment, attempt)
                    retries = attempt - 1
                    await self._emit(
                        progress,
                        ProgressEvent(
                            step="complete",
                            message="0 元支付链接已生成",
                            state="done",
                            details={"retries": retries},
                        ),
                    )
                    return ExtractionResult(
                        ok=True,
                        protocol=checkout.protocol,
                        methods=checkout.methods,
                        zero=True,
                        amount=checkout.amount,
                        currency=checkout.currency,
                        provider_url=provider_url,
                        retries=retries,
                        payment_proxy=payment.redacted_url,
                        promo_proxy=promo.redacted_url,
                    )
                except FinalReviewBlocked:
                    retries = attempt
                    if retries > self.max_retries:
                        return self._failure(
                            "FINAL_REVIEW_EXHAUSTED",
                            "最终确认重试次数已用完",
                            checkout,
                            payment,
                            promo,
                            retries=self.max_retries,
                        )
                    await self._emit(
                        progress,
                        ProgressEvent(
                            step="confirm",
                            message="本次确认未通过，轮换出口后继续",
                            state="warning",
                            details={"retry": retries, "max": self.max_retries},
                        ),
                    )
            raise AssertionError("unreachable")
        except asyncio.CancelledError:
            return ExtractionResult(
                ok=False,
                error_code="TASK_CANCELLED",
                error_message="任务已停止",
                payment_proxy=payment.redacted_url if payment else None,
                promo_proxy=promo.redacted_url if promo else None,
            )
        except (ProxyValidationError, ProviderError) as exc:
            return ExtractionResult(
                ok=False,
                error_code=exc.code,
                error_message=exc.message,
                payment_proxy=payment.redacted_url if payment else None,
                promo_proxy=promo.redacted_url if promo else None,
            )

    @staticmethod
    def _failure(code, message, checkout, payment, promo, retries=0):
        return ExtractionResult(
            ok=False,
            protocol=checkout.protocol,
            methods=checkout.methods,
            zero=checkout.amount == 0,
            amount=checkout.amount,
            currency=checkout.currency,
            retries=retries,
            payment_proxy=payment.redacted_url,
            promo_proxy=promo.redacted_url,
            error_code=code,
            error_message=message,
        )


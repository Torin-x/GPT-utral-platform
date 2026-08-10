from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import Any

from extensions.gopay_link_extractor.extractor import Extractor
from extensions.gopay_link_extractor.models import (
    ExtractionRequest,
    ExtractionResult,
    ProgressEvent,
)
from extensions.gopay_link_extractor.provider import LocalFixtureProvider
from extensions.gopay_link_extractor.proxy import redact_text


WorkbenchEventCallback = Callable[[dict[str, Any]], object]
CancelCheck = Callable[[], bool]


class GoPayWorkbenchError(RuntimeError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "GOPAY_WORKBENCH_ERROR")
        self.code = self.error_code


def _sanitize(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, dict):
        return {str(key): _sanitize(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize(item, secrets) for item in value]
    if isinstance(value, tuple):
        return [_sanitize(item, secrets) for item in value]
    return value


def _stage(step: str) -> str:
    normalized = str(step or "").strip().lower()
    return {
        "proxy": "gopay_proxy",
        "checkout": "gopay_checkout",
        "methods": "gopay_methods",
        "promotion": "gopay_promotion",
        "confirm": "gopay_confirm",
        "complete": "gopay_complete",
    }.get(normalized, "gopay_checkout")


async def _run_async(
    *,
    request: ExtractionRequest,
    extractor: Extractor,
    timeout: float,
    on_event: WorkbenchEventCallback,
    should_cancel: CancelCheck,
    secrets: list[str],
) -> ExtractionResult:
    cancel_event = asyncio.Event()
    if should_cancel():
        cancel_event.set()

    async def emit(event: ProgressEvent) -> None:
        if should_cancel():
            cancel_event.set()
        payload = {
            "stage": _stage(event.step),
            "step": str(event.step or ""),
            "message": _sanitize(str(event.message or ""), secrets),
            "state": str(event.state or "running"),
            "detail": _sanitize(dict(event.details or {}), secrets),
        }
        emitted = on_event(payload)
        if inspect.isawaitable(emitted):
            await emitted

    async def watch_cancel() -> None:
        while not cancel_event.is_set():
            if should_cancel():
                cancel_event.set()
                return
            await asyncio.sleep(0.05)

    worker = asyncio.create_task(extractor.run(request, emit, cancel_event))
    watcher = asyncio.create_task(watch_cancel())
    try:
        return await asyncio.wait_for(worker, timeout=max(5.0, float(timeout)))
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


def run_gopay_link_extraction(
    *,
    access_token: str,
    indonesia_proxy: str,
    thailand_proxy: str,
    max_retries: int = 20,
    timeout: float = 120,
    on_event: WorkbenchEventCallback | None = None,
    should_cancel: CancelCheck | None = None,
    extractor: Extractor | None = None,
) -> dict[str, Any]:
    """Run the protected async extractor behind a sanitized sync boundary."""

    token = str(access_token or "").strip()
    id_proxy = str(indonesia_proxy or "").strip()
    th_proxy = str(thailand_proxy or "").strip()
    secrets = [token, id_proxy, th_proxy]
    callback = on_event or (lambda _event: None)
    cancellation = should_cancel or (lambda: False)
    runtime = extractor or Extractor(
        LocalFixtureProvider(),
        max_retries=max(0, min(100, int(max_retries))),
    )

    try:
        request = ExtractionRequest(
            at=token,
            indonesia_proxy=id_proxy,
            thailand_proxy=th_proxy,
        )
        result = asyncio.run(
            _run_async(
                request=request,
                extractor=runtime,
                timeout=timeout,
                on_event=callback,
                should_cancel=cancellation,
                secrets=secrets,
            )
        )
    except TimeoutError:
        result = ExtractionResult(
            ok=False,
            error_code="TASK_TIMEOUT",
            error_message="GoPay 提链执行超时",
        )
    except Exception:
        result = ExtractionResult(
            ok=False,
            error_code="INTERNAL_ERROR",
            error_message="GoPay 提链执行异常",
        )

    payload = _sanitize(result.model_dump(), secrets)
    provider_url = str(payload.get("provider_url") or "").strip()
    payload["link"] = provider_url
    return payload

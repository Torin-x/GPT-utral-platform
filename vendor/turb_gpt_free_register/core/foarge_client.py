"""Small, strict client for the Foarge publisher task API."""

from __future__ import annotations

import os
import random
import threading
import time
from typing import Any
from urllib.parse import urlparse

import requests


DEFAULT_BASE_URL = "https://foarge.com/api/publisher/v1"
DEFAULT_TIMEOUT = 60.0
_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def _max_in_flight() -> int:
    try:
        return max(1, int(os.getenv("FOARGE_MAX_IN_FLIGHT") or 10))
    except (TypeError, ValueError):
        return 10


_REQUEST_LIMITER = threading.BoundedSemaphore(_max_in_flight())


class FoargeError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        error_code: str = "foarge_error",
        status_code: int | None = None,
        task: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "foarge_error")
        self.status_code = status_code
        self.task = dict(task or {})


def _validate_base_url(value: str) -> str:
    base_url = str(value or DEFAULT_BASE_URL).strip().rstrip("/")
    parsed = urlparse(base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("Foarge API Base 必须是有效的 HTTPS 地址")
    return base_url


def _normalize_proxy_url(value: str) -> str:
    proxy_url = str(value or "").strip()
    if proxy_url.lower() in {"", "0", "false", "none", "off", "direct"}:
        return ""
    if "://" not in proxy_url:
        proxy_url = f"http://{proxy_url}"
    parsed = urlparse(proxy_url)
    if parsed.scheme.lower() not in {"http", "https", "socks5", "socks5h"}:
        raise ValueError("Foarge local_proxy must use http, https, socks5, or socks5h")
    if not parsed.hostname or parsed.port is None:
        raise ValueError("Foarge local_proxy must include a host and port")
    return proxy_url


def _message(payload: dict[str, Any], fallback: str) -> str:
    for key in ("message", "detail", "hint"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    error = payload.get("error")
    if isinstance(error, dict):
        value = error.get("message") or error.get("detail")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return fallback


def _error_code(payload: dict[str, Any], fallback: str = "foarge_error") -> str:
    error = payload.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    if isinstance(error, dict):
        value = error.get("code") or error.get("error")
        if isinstance(value, str) and value.strip():
            return value.strip()
    code = payload.get("code")
    return str(code or fallback).strip()


def normalize_task(payload: dict[str, Any]) -> dict[str, Any]:
    """Accept documented top-level tasks and common response envelopes."""
    candidate: Any = payload
    for key in ("task", "data", "result"):
        nested = payload.get(key)
        if isinstance(nested, dict) and any(
            field in nested for field in ("id", "task_id", "status", "qr_needs_refresh")
        ):
            candidate = nested
            break
    if not isinstance(candidate, dict):
        raise FoargeError("Foarge 返回了无效任务数据", error_code="invalid_response")

    task = dict(candidate)
    task_id = str(task.get("task_id") or task.get("id") or "").strip()
    status = str(task.get("status") or payload.get("status") or "").strip().lower()
    if task_id:
        task["task_id"] = task_id
    if status:
        task["status"] = status
    return task


def normalize_task_list(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Accept the documented task list plus common paginated envelopes."""
    candidate: Any = payload.get("tasks")
    if not isinstance(candidate, list):
        candidate = payload.get("data")
    if isinstance(candidate, dict):
        candidate = candidate.get("tasks") or candidate.get("items") or candidate.get("results")
    if not isinstance(candidate, list):
        candidate = payload.get("items") or payload.get("results")
    if not isinstance(candidate, list):
        return []

    tasks: list[dict[str, Any]] = []
    for raw in candidate:
        if isinstance(raw, dict):
            tasks.append(normalize_task(raw))
    return tasks


class FoargeClient:
    def __init__(
        self,
        credential: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        session: Any | None = None,
        max_retries: int = 3,
        retry_backoff: float = 0.75,
        local_proxy: str = "",
    ) -> None:
        self.credential = str(credential or "").strip()
        if not self.credential:
            raise ValueError("请先配置 Foarge API Key 或 PBK")
        self.base_url = _validate_base_url(base_url)
        self.timeout = max(1.0, float(timeout))
        self.session = session or requests.Session()
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff = max(0.0, float(retry_backoff))
        self.local_proxy = _normalize_proxy_url(local_proxy)

    def _retry_delay(self, retry_index: int, response: Any | None = None) -> float:
        headers = getattr(response, "headers", None)
        retry_after = headers.get("Retry-After") if headers else None
        if retry_after:
            try:
                return max(0.0, min(30.0, float(retry_after)))
            except (TypeError, ValueError):
                pass
        maximum = min(15.0, self.retry_backoff * (2 ** max(0, retry_index)))
        return random.uniform(0.0, maximum) if maximum > 0 else 0.0

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        method_name = method.upper()
        normalized_path = f"/{path.lstrip('/')}"
        url = f"{self.base_url}{normalized_path}"
        kwargs: dict[str, Any] = {
            "headers": {
                "Accept": "application/json",
                "Authorization": f"Bearer {self.credential}",
            },
            "timeout": self.timeout,
        }
        if self.local_proxy:
            kwargs["proxies"] = {
                "http": self.local_proxy,
                "https": self.local_proxy,
            }
        if json_body is not None:
            kwargs["json"] = json_body
        if params is not None:
            kwargs["params"] = params
        safe_to_retry = method_name in {"GET", "HEAD", "OPTIONS"}
        total_attempts = 1 + (self.max_retries if safe_to_retry else 0)
        response: Any | None = None
        for attempt in range(1, total_attempts + 1):
            try:
                with _REQUEST_LIMITER:
                    response = self.session.request(method_name, url, **kwargs)
            except requests.RequestException as exc:
                if attempt < total_attempts:
                    time.sleep(self._retry_delay(attempt - 1))
                    continue
                raise FoargeError(
                    f"Foarge {method_name} {normalized_path} 请求失败"
                    f"（尝试 {attempt}/{total_attempts}）：{exc}",
                    error_code="network_error",
                ) from exc

            if (
                safe_to_retry
                and int(response.status_code) in _RETRYABLE_STATUS_CODES
                and attempt < total_attempts
            ):
                time.sleep(self._retry_delay(attempt - 1, response))
                continue
            break

        if response is None:
            raise FoargeError(
                f"Foarge {method_name} {normalized_path} 请求未返回响应",
                error_code="network_error",
            )

        try:
            payload = response.json()
        except (TypeError, ValueError) as exc:
            raise FoargeError(
                f"Foarge 返回了非 JSON 响应（HTTP {response.status_code}）",
                error_code="invalid_response",
                status_code=int(response.status_code),
            ) from exc
        if not isinstance(payload, dict):
            raise FoargeError(
                "Foarge 返回了无效 JSON 数据",
                error_code="invalid_response",
                status_code=int(response.status_code),
            )
        if not 200 <= int(response.status_code) < 300 or payload.get("ok") is False:
            code = _error_code(payload)
            raise FoargeError(
                _message(payload, f"Foarge 请求失败：{code}"),
                error_code=code,
                status_code=int(response.status_code),
            )
        return payload

    def create_task(
        self,
        *,
        account_email: str,
        markup_cny: float = 0.0,
        external_ref: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "payment_method": "upi",
            "account_email": str(account_email or "").strip(),
            "markup_cny": float(markup_cny or 0),
        }
        if external_ref:
            body["external_ref"] = str(external_ref)
        task = normalize_task(self._request("POST", "/tasks", json_body=body))
        if not task.get("task_id"):
            raise FoargeError("Foarge 创建任务响应缺少 task_id", error_code="invalid_response")
        return task

    def get_task(self, task_id: str) -> dict[str, Any]:
        return normalize_task(self._request("GET", f"/tasks/{task_id}"))

    def list_tasks(self, *, status: str = "", page: int = 1) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"page": max(1, int(page))}
        if status:
            params["status"] = str(status).strip().lower()
        return normalize_task_list(self._request("GET", "/tasks", params=params))

    def find_task_by_external_ref(
        self,
        external_ref: str,
        *,
        max_pages: int = 5,
    ) -> dict[str, Any] | None:
        expected = str(external_ref or "").strip()
        if not expected:
            return None
        for page in range(1, max(1, int(max_pages)) + 1):
            tasks = self.list_tasks(page=page)
            for task in tasks:
                if str(task.get("external_ref") or "").strip() == expected:
                    return task
            if not tasks:
                break
        return None

    def submit_checkout(
        self,
        task_id: str,
        access_token: str,
        pay_link: str,
    ) -> dict[str, Any]:
        payload = self._request(
            "POST",
            f"/tasks/{task_id}/submit-checkout",
            json_body={
                "checkout_data": {
                    "access_token": str(access_token or "").strip(),
                    "pay_link": str(pay_link or "").strip(),
                }
            },
        )
        return normalize_task(payload)

    def refresh_checkout(
        self,
        task_id: str,
        access_token: str,
        pay_link: str,
    ) -> dict[str, Any]:
        payload = self._request(
            "POST",
            f"/tasks/{task_id}/refresh-checkout",
            json_body={
                "checkout_data": {
                    "access_token": str(access_token or "").strip(),
                    "pay_link": str(pay_link or "").strip(),
                }
            },
        )
        return normalize_task(payload)

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        return normalize_task(self._request("POST", f"/tasks/{task_id}/cancel", json_body={}))

    def smart_release_task(self, task_id: str) -> dict[str, Any]:
        """Ask Foarge to verify the outcome and refund/capture the reserved use."""
        return normalize_task(
            self._request("POST", f"/tasks/{task_id}/smart-release", json_body={})
        )

    def get_capacity(self) -> dict[str, Any]:
        return self._request("GET", "/capacity", params={"payment_method": "upi"})

    def get_me(self) -> dict[str, Any]:
        return self._request("GET", "/me")

"""Thin task adapter for the isolated direct-card protocol runtime."""

from __future__ import annotations

import copy
import re
import threading
import time
import uuid
from typing import Any

from infrastructure.config_repository import ConfigRepository

from .flow import (
    allocate_fingerprint,
    allocate_fingerprints,
    fetch_billing_address as fetch_protocol_billing_address,
    preflight,
    run_flow,
    runtime_proxy_regions,
    validate_payload,
)


ALIGNED_BATCH_LIMIT = 50
FINGERPRINT_BATCH_LIMIT = 500
MAX_ACTIVE_TASKS = 100
_TERMINAL_STATUSES = {"done", "error"}
_STEP_EVENT_RE = re.compile(r"^FLOW_STEP:([a-z_]+):(start|done|error):(.*)$")
_STEP_LABELS = {
    "proxy": "分配代理",
    "card_method": "生成支付方式",
    "fingerprint": "加载指纹",
    "first_link": "首次提链",
    "bind": "绑卡",
    "payment_prepare": "验证支付方式",
    "second_link": "二次提链",
    "payment": "提交支付",
    "verify": "结果校验",
}


def safe_error(value: Any) -> str:
    """Return a user-safe error without access tokens or card identifiers."""

    text = re.sub(r"\s+", " ", str(value or "")).strip()
    text = re.sub(
        r'''(?ix)
        (
            ["']?\b(?:
                access_token|authorization|client_secret|payment_method(?:_id)?|
                card_number|card_cvv|cvc|cvv|pan|exp_month|exp_year|
                card_exp(?:iry)?(?:_month|_year)?|proxy
            )["']?\s*[:=]\s*
        )
        (?:"[^"]*"|'[^']*'|[^&\s,}\]]+)
        ''',
        r"\1<REDACTED>",
        text,
    )
    text = re.sub(
        r"(?i)\bBearer\s+[^\s,}]+",
        "Bearer <REDACTED>",
        text,
    )
    text = re.sub(
        r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*\b",
        "<JWT_REDACTED>",
        text,
    )
    text = re.sub(
        r"\bpm_[A-Za-z0-9_-]+(?:(?:…|\.\.\.)[A-Za-z0-9_-]+)?\b",
        "pm_<REDACTED>",
        text,
    )
    text = re.sub(
        r"(?i)\b(?:seti|pi|si|cs)_[A-Za-z0-9_-]*_secret_[A-Za-z0-9_-]+\b",
        "<STRIPE_SECRET_REDACTED>",
        text,
    )
    text = re.sub(
        r"(?i)\bsk_(?:live|test)_[A-Za-z0-9_-]+\b",
        "sk_<REDACTED>",
        text,
    )
    text = re.sub(
        r"(?i)(\b[a-z][a-z0-9+.-]*://)?[^\s/@:]+:[^\s/@]+@",
        lambda match: f"{match.group(1) or ''}<REDACTED>@",
        text,
    )
    lower = text.lower()
    if "curl: (35)" in lower or "tls connect error" in lower or "openssl_internal:invalid library" in lower:
        return "代理 TLS 握手失败，请检查代理协议、地址、端口和有效期。"
    if "card_declined" in lower or "your card was declined" in lower:
        return "绑卡未完成：发卡行拒绝了卡片，账号没有新增支付方式。"
    if "secret_key_required" in lower:
        return "支付接口权限不匹配，当前步骤没有获得所需的服务端权限。"
    if "invalidated" in lower or "token expired" in lower or "http 401" in lower:
        return "账号凭证已失效，请重新导入 Access Token。"
    if "at does not contain an account id" in lower or "at 缺少账号 id" in lower:
        return "该条不是可用的 Access Token（缺少账号 ID）。"
    if "timeout" in lower or "timed out" in lower:
        return "请求超时，请检查代理速度后重试。"
    if "proxy" in lower and any(word in lower for word in ("connect", "failed", "error")):
        return "代理连接失败，请检查代理格式、节点状态和网络。"
    if "http 403" in lower:
        return "请求被拒绝（HTTP 403），请检查账号状态和接口权限。"
    if "http 402" in lower:
        return "支付请求被拒绝（HTTP 402），请检查卡片状态。"
    if "failed to perform, curl" in lower:
        return "网络请求失败，请检查代理和本机网络。"
    return text[:500] or "任务执行失败。"


def _initial_steps(mode: str) -> list[dict[str, str]]:
    keys = ["proxy"]
    if mode != "link_only":
        keys.append("card_method")
    keys.extend(["fingerprint", "first_link"])
    if mode == "bind_only":
        keys.append("bind")
    elif mode == "link_pay":
        keys.extend(["payment_prepare", "second_link", "payment", "verify"])
    elif mode != "link_only":
        keys.extend(["bind", "second_link", "payment", "verify"])
    return [
        {
            "key": key,
            "label": "刷新支付链接" if mode == "link_pay" and key == "second_link" else _STEP_LABELS[key],
            "status": "done" if key in {"proxy", "card_method"} else "pending",
            "detail": (
                ("提链代理已分配" if mode == "link_only" else "双代理已分配")
                if key == "proxy"
                else "浏览器支付方式已创建"
                if key == "card_method"
                else "等待执行"
            ),
        }
        for key in keys
    ]


class DirectCardTaskService:
    """In-memory task facade around the vendored synchronous protocol flow."""

    def __init__(self) -> None:
        self._tasks: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()

    def info(self) -> dict[str, Any]:
        with self._lock:
            active = sum(
                1
                for task in self._tasks.values()
                if str(task.get("status") or "") not in _TERMINAL_STATUSES
            )
            total = len(self._tasks)
        return {
            "ok": True,
            "service": "direct-card-extension",
            "isolated_runtime": True,
            "project_database": False,
            "raw_card_data_on_server": False,
            "fingerprint_sticky_per_account": True,
            "task_persistence": "memory",
            "stop_behavior": "drain_running",
            "single_process_runtime": True,
            "fingerprint_batch_limit": FINGERPRINT_BATCH_LIMIT,
            "aligned_batch_limit": ALIGNED_BATCH_LIMIT,
            "max_active_tasks": MAX_ACTIVE_TASKS,
            "proxy_regions": runtime_proxy_regions(),
            "task_count": total,
            "active_task_count": active,
            "modes": ["full", "bind_only", "link_pay", "link_only"],
        }

    @staticmethod
    def _with_global_proxy(payload: dict[str, Any]) -> dict[str, Any]:
        prepared = dict(payload)
        prepared["outer_proxy"] = ConfigRepository().get_global_local_proxy_url()
        return prepared

    @staticmethod
    def allocate_fingerprint(payload: dict[str, Any]) -> dict[str, Any]:
        return allocate_fingerprint(payload)

    @staticmethod
    def allocate_fingerprints(payload: dict[str, Any]) -> dict[str, Any]:
        return allocate_fingerprints(payload)

    @staticmethod
    def fetch_billing_address(payload: dict[str, Any]) -> dict[str, Any]:
        """Use the allowlisted address-only provider and never fetch card fields."""

        result = fetch_protocol_billing_address(payload)
        billing = dict(result.get("billing") or {})
        email = str(payload.get("email") or "").strip()
        if email and not billing.get("email"):
            billing["email"] = email
        return {**result, "billing": billing}

    @staticmethod
    def preflight(payload: dict[str, Any]) -> dict[str, Any]:
        return preflight(DirectCardTaskService._with_global_proxy(payload))

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            task = self._tasks.get(str(task_id or ""))
            return copy.deepcopy(task) if task else None

    def clear_tasks(self) -> dict[str, Any]:
        with self._lock:
            removable = [
                task_id
                for task_id, task in self._tasks.items()
                if str(task.get("status") or "") in _TERMINAL_STATUSES
            ]
            for task_id in removable:
                self._tasks.pop(task_id, None)
            active = len(self._tasks)
        return {"ok": True, "removed": len(removable), "active": active}

    def submit(self, payload: dict[str, Any]) -> dict[str, Any]:
        prepared_payload = self._with_global_proxy(payload)
        validate_payload(prepared_payload, require_payment_method=True)
        task_id = uuid.uuid4().hex
        with self._lock:
            self._ensure_capacity_locked(1)
            self._tasks[task_id] = {
                "id": task_id,
                "status": "queued",
                "progress": 0,
                "stage": "直卡协议任务排队",
                "created_at": time.time(),
            }
            self._prune_locked()
        threading.Thread(
            target=self._run_task,
            args=(task_id, prepared_payload),
            daemon=True,
            name=f"direct-card-{task_id[:8]}",
        ).start()
        return {"ok": True, "task_id": task_id}

    def submit_batch(
        self,
        tasks: list[dict[str, Any]],
        *,
        start_delay_ms: int = 250,
    ) -> dict[str, Any]:
        if not tasks:
            raise ValueError("tasks must be a non-empty list")
        if len(tasks) > ALIGNED_BATCH_LIMIT:
            raise ValueError(f"aligned batch cannot exceed {ALIGNED_BATCH_LIMIT} accounts")

        prepared: list[tuple[str, dict[str, Any], str]] = []
        for item in tasks:
            if not isinstance(item, dict):
                raise ValueError("task item must be an object")
            client_id = str(item.get("client_id") or "")[:100]
            payload = item.get("payload")
            if not isinstance(payload, dict):
                raise ValueError("task payload must be an object")
            prepared_payload = self._with_global_proxy(payload)
            validate_payload(prepared_payload, require_payment_method=True)
            prepared.append((client_id, prepared_payload, uuid.uuid4().hex))

        start_group = uuid.uuid4().hex
        delay_ms = max(100, min(1000, int(start_delay_ms or 250)))
        start_at_monotonic = time.perf_counter() + (delay_ms / 1000)
        start_at_epoch = time.time() + (delay_ms / 1000)
        with self._lock:
            self._ensure_capacity_locked(len(prepared))
            for _client_id, _payload, task_id in prepared:
                self._tasks[task_id] = {
                    "id": task_id,
                    "status": "queued",
                    "progress": 0,
                    "stage": "等待同批账号同步起跑",
                    "start_group": start_group,
                    "created_at": time.time(),
                }
            self._prune_locked()
        for client_id, payload, task_id in prepared:
            threading.Thread(
                target=self._run_task,
                args=(task_id, payload, start_at_monotonic, start_group),
                daemon=True,
                name=f"direct-card-{task_id[:8]}",
            ).start()
        return {
            "ok": True,
            "start_group": start_group,
            "start_at": start_at_epoch,
            "items": [
                {"client_id": client_id, "task_id": task_id}
                for client_id, _payload, task_id in prepared
            ],
        }

    def _set_task(self, task_id: str, **values: Any) -> None:
        with self._lock:
            task = self._tasks.setdefault(task_id, {"id": task_id})
            task.update(values)
            self._prune_locked()

    def _ensure_capacity_locked(self, requested: int) -> None:
        active = sum(
            1
            for task in self._tasks.values()
            if str(task.get("status") or "") not in _TERMINAL_STATUSES
        )
        if active + requested > MAX_ACTIVE_TASKS:
            raise ValueError(
                f"direct-card active task limit exceeded ({MAX_ACTIVE_TASKS})"
            )

    def _prune_locked(self) -> None:
        if len(self._tasks) <= 2000:
            return
        terminal = sorted(
            (
                (float(task.get("finished_at") or task.get("created_at") or 0), task_id)
                for task_id, task in self._tasks.items()
                if str(task.get("status") or "") in _TERMINAL_STATUSES
            ),
        )
        for _timestamp, task_id in terminal[: max(0, len(self._tasks) - 1500)]:
            self._tasks.pop(task_id, None)

    def _update_step(self, task_id: str, key: str, status: str, detail: str) -> None:
        with self._lock:
            task = self._tasks.setdefault(task_id, {"id": task_id})
            steps = list(task.get("steps") or [])
            step = next((item for item in steps if item.get("key") == key), None)
            if step is None:
                step = {
                    "key": key,
                    "label": _STEP_LABELS.get(key, key),
                    "status": "pending",
                    "detail": "等待执行",
                }
                steps.append(step)
            step["status"] = status
            step["detail"] = safe_error(detail)[:240] or str(step.get("detail") or "")
            done = sum(1 for item in steps if item.get("status") == "done")
            progress = min(99, max(5, round(done * 100 / max(1, len(steps)))))
            task.update(
                steps=steps,
                progress=progress,
                current_step=key,
                stage=f"{step['label']}：{step['detail']}",
            )

    def _update_live_log(self, task_id: str, logs: list[str], message: str) -> None:
        with self._lock:
            task = self._tasks.setdefault(task_id, {"id": task_id})
            steps = list(task.get("steps") or [])
            running = next(
                (item for item in reversed(steps) if item.get("status") == "running"),
                None,
            )
            if running is not None:
                running["detail"] = message[:240]
                task["stage"] = f"{running['label']}：{running['detail']}"
            task["steps"] = steps
            task["logs"] = logs[-40:]

    def _fail_running_step(self, task_id: str, error: str) -> None:
        with self._lock:
            task = self._tasks.setdefault(task_id, {"id": task_id})
            steps = list(task.get("steps") or [])
            running = next(
                (item for item in reversed(steps) if item.get("status") == "running"),
                None,
            )
            if running is not None:
                running["status"] = "error"
                running["detail"] = error[:240]
                task["current_step"] = running.get("key")
                task["stage"] = f"{running['label']}失败：{error[:180]}"
            task["steps"] = steps

    def _run_task(
        self,
        task_id: str,
        payload: dict[str, Any],
        start_at_monotonic: float | None = None,
        start_group: str = "",
    ) -> None:
        logs: list[str] = []

        def log(message: str) -> None:
            event = _STEP_EVENT_RE.match(str(message or ""))
            if event:
                key, state, detail = event.groups()
                self._update_step(task_id, key, state, detail)
                return
            text = safe_error(message)
            if text:
                logs.append(text)
                del logs[:-40]
                self._update_live_log(task_id, logs, text)

        mode = str(payload.get("flow_mode") or "full").strip().lower()
        if start_at_monotonic is not None:
            delay = start_at_monotonic - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
        started_at = time.time()
        self._set_task(
            task_id,
            status="running",
            progress=5,
            stage="准备执行账号流程",
            current_step="fingerprint",
            steps=_initial_steps(mode),
            logs=[],
            start_group=start_group,
            started_at=started_at,
        )
        try:
            result = run_flow(payload, logger=log)
            self._set_task(
                task_id,
                status="done",
                progress=100,
                stage="直卡协议流程完成",
                result={**result, "logs": logs[-40:]},
                finished_at=time.time(),
            )
        except Exception as exc:  # noqa: BLE001
            error = safe_error(exc)
            self._fail_running_step(task_id, error)
            self._set_task(
                task_id,
                status="error",
                progress=100,
                error=error,
                logs=logs[-40:],
                finished_at=time.time(),
            )


direct_card_service = DirectCardTaskService()

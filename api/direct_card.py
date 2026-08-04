from __future__ import annotations

import ipaddress
import os
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from application.direct_card_settings import direct_card_settings_service
from extensions.direct_card.service import direct_card_service, safe_error


def _require_direct_card_access(request: Request) -> None:
    """Keep payment automation local unless the application password is enabled."""

    if os.environ.get("APP_PASSWORD", "").strip():
        return
    host = str(request.client.host if request.client else "").split("%", 1)[0]
    if host in {"localhost", "testclient"}:
        return
    try:
        address = ipaddress.ip_address(host)
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if address.is_loopback:
            return
    except ValueError:
        pass
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Remote direct-card access requires APP_PASSWORD",
    )


router = APIRouter(
    prefix="/direct-card",
    tags=["direct-card"],
    dependencies=[Depends(_require_direct_card_access)],
)


class DirectCardBatchItem(BaseModel):
    client_id: str = ""
    payload: dict[str, Any]


class DirectCardBatchRequest(BaseModel):
    tasks: list[DirectCardBatchItem] = Field(min_length=1, max_length=50)
    start_delay_ms: int = Field(default=250, ge=100, le=1000)


class DirectCardProfileSaveRequest(BaseModel):
    config: dict[str, Any] = Field(default_factory=dict)
    expected_revision: int | None = None


def _bad_request(exc: Exception) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=safe_error(exc))


@router.get("/info")
def get_direct_card_info():
    return direct_card_service.info()


@router.get("/profile")
def get_direct_card_profile():
    return direct_card_settings_service.get_profile()


@router.put("/profile")
def save_direct_card_profile(body: DirectCardProfileSaveRequest):
    try:
        return direct_card_settings_service.save_profile(
            body.config,
            expected_revision=body.expected_revision,
        )
    except ValueError as exc:
        detail = str(exc)
        code = (
            status.HTTP_409_CONFLICT
            if detail == "profile_revision_conflict"
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=detail) from exc


@router.post("/fingerprints/allocate")
def allocate_direct_card_fingerprint(body: dict[str, Any] = Body(...)):
    try:
        return direct_card_service.allocate_fingerprint(body)
    except Exception as exc:  # noqa: BLE001
        raise _bad_request(exc) from exc


@router.post("/fingerprints/allocate-batch")
def allocate_direct_card_fingerprints(body: dict[str, Any] = Body(...)):
    try:
        return direct_card_service.allocate_fingerprints(body)
    except Exception as exc:  # noqa: BLE001
        raise _bad_request(exc) from exc


@router.post("/billing-address")
def get_direct_card_billing_address(
    body: dict[str, Any] | None = Body(default=None),
):
    try:
        return direct_card_service.fetch_billing_address(body or {})
    except Exception as exc:  # noqa: BLE001
        raise _bad_request(exc) from exc


@router.post("/preflight")
def create_direct_card_preflight(body: dict[str, Any] = Body(...)):
    try:
        return direct_card_service.preflight(body)
    except Exception as exc:  # noqa: BLE001
        raise _bad_request(exc) from exc


@router.post("/tasks", status_code=status.HTTP_202_ACCEPTED)
def create_direct_card_task(body: dict[str, Any] = Body(...)):
    try:
        return direct_card_service.submit(body)
    except Exception as exc:  # noqa: BLE001
        raise _bad_request(exc) from exc


@router.post("/tasks/batch", status_code=status.HTTP_202_ACCEPTED)
def create_direct_card_batch(body: DirectCardBatchRequest):
    try:
        return direct_card_service.submit_batch(
            [item.model_dump() for item in body.tasks],
            start_delay_ms=body.start_delay_ms,
        )
    except Exception as exc:  # noqa: BLE001
        raise _bad_request(exc) from exc


@router.get("/tasks/{task_id}")
def get_direct_card_task(task_id: str):
    task = direct_card_service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="直卡协议任务不存在")
    return {"ok": True, "task": task}


@router.post("/tasks/clear")
def clear_direct_card_tasks():
    return direct_card_service.clear_tasks()

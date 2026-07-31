from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status
from starlette.concurrency import run_in_threadpool

from application.account_tools import AccountToolsService
from services.legacy_engine_bridge import LegacyBridgeError


router = APIRouter(prefix="/account-tools", tags=["account-tools"])
service = AccountToolsService()


def _request_bool(value, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError("as_registered 必须是布尔值")


@router.get("/email-pool")
async def list_email_pool(
    source: str = "all",
    status_filter: str = "available",
    limit: int = 500,
):
    try:
        return await run_in_threadpool(
            service.list_email_pool,
            source=source,
            status=status_filter,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.post("/email-pool/status")
async def update_email_pool_status(request: Request):
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请求正文必须是 JSON 对象") from exc
    if not isinstance(body, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请求正文必须是 JSON 对象")
    try:
        return await run_in_threadpool(service.update_email_pool_status, body)
    except (ValueError, LegacyBridgeError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.post("/email-pool/delete")
async def delete_email_pool_items(request: Request):
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请求正文必须是 JSON 对象") from exc
    if not isinstance(body, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请求正文必须是 JSON 对象")
    try:
        return await run_in_threadpool(service.delete_email_pool_items, body)
    except (ValueError, LegacyBridgeError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.post("/email-import")
async def import_email_materials(request: Request):
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请求正文必须是 JSON 对象") from exc
    if not isinstance(body, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请求正文必须是 JSON 对象")
    try:
        payload = {
            "source": str(body.get("source") or ""),
            "text": str(body.get("text") or ""),
            "as_registered": _request_bool(body.get("as_registered"), default=False),
            "icloud_base_url": str(body.get("icloud_base_url") or ""),
        }
        return await run_in_threadpool(service.import_email_materials, payload)
    except ValueError as exc:
        detail = str(exc)
        if detail.startswith("邮箱素材同步到注册运行时失败"):
            detail = "邮箱素材同步到注册运行时失败"
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail) from exc

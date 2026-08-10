from __future__ import annotations

from html import escape
from json import JSONDecodeError

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from pydantic import ValidationError

from extensions.gopay_link_extractor.models import ExtractionRequest, TaskSnapshot
from extensions.gopay_link_extractor.service import gopay_link_extraction_service


router = APIRouter(prefix="/gopay-link-extractor", tags=["gopay-link-extractor"])
demo_router = APIRouter(tags=["gopay-link-extractor-demo"])
service = gopay_link_extraction_service


@router.post(
    "/tasks",
    response_model=TaskSnapshot,
    status_code=status.HTTP_202_ACCEPTED,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": ExtractionRequest.model_json_schema()}
            },
        }
    },
)
async def create_task(request: Request):
    try:
        payload = await request.json()
    except (JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[{"type": "json_invalid", "loc": ["body"], "msg": "请求体必须是有效 JSON"}],
        ) from exc
    try:
        body = ExtractionRequest.model_validate(payload)
    except ValidationError as exc:
        detail = [
            {
                "type": item["type"],
                "loc": ["body", *item["loc"]],
                "msg": item["msg"],
            }
            for item in exc.errors(include_input=False, include_url=False)
        ]
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=detail,
        ) from exc
    return service.create_task(body)


@router.get("/tasks/{task_id}", response_model=TaskSnapshot)
async def get_task(task_id: str):
    snapshot = service.get_task(task_id)
    if not snapshot:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="提链任务不存在")
    return snapshot


@router.post("/tasks/{task_id}/cancel", status_code=status.HTTP_202_ACCEPTED)
async def cancel_task(task_id: str):
    result = service.cancel_task(task_id)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="提链任务不存在")
    return result


@demo_router.get("/gopay-link-demo/provider/{checkout_id}", response_class=HTMLResponse)
async def fixture_provider(checkout_id: str):
    safe_checkout_id = escape(checkout_id, quote=True)
    return HTMLResponse(
        "<main style='font-family:system-ui;padding:3rem'>"
        "<h1>本地演示链接</h1>"
        f"<p>会话：<code>{safe_checkout_id}</code></p>"
        "<p>金额：0 IDR</p>"
        "</main>"
    )

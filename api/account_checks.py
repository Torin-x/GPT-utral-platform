from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from application.account_checks import AccountChecksService
from application.oai_chain_audits import OaiChainAuditsService
from application.tasks import create_subscription_verify_task
from services.task_runtime import task_runtime

router = APIRouter(prefix="/accounts", tags=["account-checks"])
service = AccountChecksService()


class _RefreshPlanBody(BaseModel):
    """订阅刷新请求体。

    ``ids`` 非空时只跑指定账号；流式接口可通过 ``candidates_only``
    按 ``limit`` 检测 Free 候选账号。
    """

    ids: list[int] = Field(default_factory=list)
    candidates_only: bool = False
    limit: int = Field(default=50, ge=1, le=500)


class _OaiChainAuditBody(BaseModel):
    ids: list[int] = Field(default_factory=list)
    force: bool = False
    billing_country: str = Field(default="DE", min_length=2, max_length=2)


@router.post("/check-all")
def check_all_accounts(platform: str = ""):
    return service.check_all_async(platform)


@router.post("/refresh-plan")
def refresh_plan(
    platform: str = "",
    body: _RefreshPlanBody | None = None,
):
    """**同步**并发批量刷新订阅状态（plus / free / expired）。

    参考 router-for-me/CLIProxyAPI ``/v0/management/api-call`` 思路：
    直接用账号 access_token 调 ``chatgpt.com/backend-api/me`` +
    ``/wham/usage`` 拿 ``plan_type``，20 线程并发，秒级返回。

    Body 里传 ``{"ids": [1, 2, 3]}`` 只刷指定账号；空数组 / 不传 body
    时回退到"该 platform 全部账号"——保持向后兼容。
    """
    ids = body.ids if body else []
    return service.refresh_plan_sync(platform, account_ids=ids or None)


@router.post("/refresh-plan/task", status_code=202)
def refresh_plan_task(
    platform: str = "",
    body: _RefreshPlanBody | None = None,
):
    ids = [int(value) for value in (body.ids if body else []) if int(value or 0) > 0]
    if not ids:
        raise HTTPException(400, "缺少待验证账号")
    if str(platform or "chatgpt").strip().lower() not in {"", "chatgpt"}:
        raise HTTPException(400, "订阅验证任务仅支持 ChatGPT 账号")
    task = create_subscription_verify_task(list(dict.fromkeys(ids)), concurrency=10)
    task_runtime.wake_up()
    return task


@router.post("/refresh-plan/stream")
def refresh_plan_stream(
    platform: str = "",
    body: _RefreshPlanBody | None = None,
):
    ids = body.ids if body else []
    candidates_only = bool(body and body.candidates_only and not ids)

    def events():
        for event in service.refresh_plan_events(
            platform,
            account_ids=None if candidates_only else ids,
            candidate_limit=body.limit if candidates_only and body else None,
        ):
            yield json.dumps(event, ensure_ascii=False) + "\n"

    return StreamingResponse(
        events(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/oai-chain/audit", status_code=202)
def audit_oai_chain_bulk(body: _OaiChainAuditBody):
    ids = list(dict.fromkeys(int(value) for value in body.ids if int(value or 0) > 0))
    if not ids:
        raise HTTPException(400, "缺少待检测账号")
    result = OaiChainAuditsService().queue(
        ids,
        force=body.force,
        billing_country=body.billing_country,
    )
    if result.get("task"):
        task_runtime.wake_up()
    return result


@router.post("/{account_id}/oai-chain/audit", status_code=202)
def audit_oai_chain_one(account_id: int, force: bool = False):
    result = OaiChainAuditsService().queue([account_id], force=force)
    reasons = result.get("skip_reasons") or {}
    if not result.get("task") and reasons.get(str(account_id)) == "missing":
        raise HTTPException(404, "账号不存在")
    if result.get("task"):
        task_runtime.wake_up()
    return result


@router.post("/{account_id}/check")
def check_account(account_id: int):
    result = service.check_one_async(account_id)
    if not result:
        raise HTTPException(404, "账号不存在")
    return result

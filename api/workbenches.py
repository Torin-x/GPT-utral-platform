from __future__ import annotations

import io
import json
from typing import Any

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from application.workbenches import WorkbenchesService


router = APIRouter(prefix="/workbenches", tags=["workbenches"])
service = WorkbenchesService()


class WorkbenchProfileSaveRequest(BaseModel):
    config: dict[str, Any] = Field(default_factory=dict)
    expected_revision: int | None = None


class CredentialParseRequest(BaseModel):
    value: str


class WorkbenchRunCreateRequest(BaseModel):
    entry_mode: str = "auto_register"
    profile_id: int | None = None
    client_request_id: str | None = None
    concurrency: int = 1
    count: int = 1
    account_ids: list[int] = Field(default_factory=list)
    account_batch_target: int | None = None
    account_inventory_target: int | None = None
    account_scan_limit: int | None = None
    smart_account_refill: bool | None = None
    credential_text: str = ""
    inputs: list[dict[str, Any]] = Field(default_factory=list)
    options: dict[str, Any] = Field(default_factory=dict)


class RetryFailedRequest(BaseModel):
    concurrency: int | None = None


class ProxyPoolTestRequest(BaseModel):
    proxy_pool: str
    local_proxy: str = ""
    kind: str = "upi"
    sample_size: int = 10
    full_scan: bool = False
    concurrency: int = 20


class FoargeTestRequest(BaseModel):
    credential: str
    base_url: str = "https://foarge.com/api/publisher/v1"
    local_proxy: str = ""


class FoargeCredentialPoolRequest(BaseModel):
    credentials: list[str] = Field(default_factory=list)
    profile_id: int | None = None
    auth_mode: str = "api_key"


class CodexAccountExportRequest(BaseModel):
    format: str = "cpa"
    ids: list[int] = Field(default_factory=list)
    select_all_filtered: bool = False
    search: str = ""
    plan: str = ""
    validity_status: str = ""
    subscription_status: str = ""
    display_status: str = ""
    codex_status: str = "succeeded"
    codex_export_status: str = ""


class IcloudAccountExportRequest(BaseModel):
    ids: list[int] = Field(default_factory=list)


class CodexAccountStatusRequest(BaseModel):
    ids: list[int] = Field(default_factory=list)


class AccountSessionRefreshBatchRequest(BaseModel):
    ids: list[int] = Field(default_factory=list)


class GcashEligibilityBatchRequest(BaseModel):
    ids: list[int] = Field(default_factory=list)
    force: bool = False


def _raise_validation(exc: ValueError) -> None:
    detail = str(exc)
    if detail == "profile_revision_conflict":
        raise HTTPException(status.HTTP_409_CONFLICT, detail) from exc
    raise HTTPException(status.HTTP_400_BAD_REQUEST, detail) from exc


@router.get("")
def list_workbenches():
    return service.list_workbenches()


@router.post("/credentials/parse")
def parse_workbench_credentials(body: CredentialParseRequest):
    return service.parse_credentials(body.value)


@router.get("/accounts")
def list_workbench_accounts(
    search: str = "",
    page: int = 1,
    page_size: int = 50,
    platform: str = "chatgpt",
    plan: str = "",
    validity_status: str = "",
    subscription_status: str = "",
    oai_chain_status: str = "",
    display_status: str = "",
    workflow_status: str = "",
    codex_status: str = "",
    codex_export_status: str = "",
    sort_by: str = "created_at",
    sort_order: str = "desc",
    activity_module: str = "",
    include_filter_options: bool = False,
):
    try:
        return service.list_accounts(
            search=search,
            page=page,
            page_size=page_size,
            platform=platform,
            plan=plan,
            validity_status=validity_status,
            subscription_status=subscription_status,
            oai_chain_status=oai_chain_status,
            display_status=display_status,
            workflow_status=workflow_status,
            codex_status=codex_status,
            codex_export_status=codex_export_status,
            sort_by=sort_by,
            sort_order=sort_order,
            activity_module=activity_module,
            include_filter_options=include_filter_options,
        )
    except ValueError as exc:
        _raise_validation(exc)


@router.post("/accounts/gcash-eligibility", status_code=status.HTTP_202_ACCEPTED)
def queue_gcash_eligibility_batch(body: GcashEligibilityBatchRequest):
    try:
        return service.queue_gcash_eligibility_batch(body.ids, force=body.force)
    except ValueError as exc:
        _raise_validation(exc)


@router.get("/accounts/gcash-eligibility")
def get_gcash_eligibility_status(ids: list[int] = Query(default=[])):
    try:
        return service.get_gcash_eligibility_status(ids)
    except ValueError as exc:
        _raise_validation(exc)


@router.post("/accounts/codex-export")
def export_codex_accounts(body: CodexAccountExportRequest):
    try:
        artifact = service.export_codex_accounts(body.model_dump())
    except ValueError as exc:
        _raise_validation(exc)
    content = artifact.content
    if isinstance(content, io.BytesIO):
        content.seek(0)
        body_stream = content
    elif isinstance(content, bytes):
        body_stream = iter([content])
    else:
        body_stream = iter([content])
    return StreamingResponse(
        body_stream,
        media_type=artifact.media_type,
        headers={"Content-Disposition": f'attachment; filename="{artifact.filename}"'},
    )


@router.post("/accounts/icloud-export")
def export_icloud_accounts(body: IcloudAccountExportRequest):
    try:
        artifact = service.export_icloud_accounts(body.ids)
    except ValueError as exc:
        _raise_validation(exc)
    return StreamingResponse(
        iter([artifact.content]),
        media_type=artifact.media_type,
        headers={"Content-Disposition": f'attachment; filename="{artifact.filename}"'},
    )


@router.post("/accounts/codex-status")
def get_codex_account_statuses(body: CodexAccountStatusRequest):
    return service.get_codex_account_statuses(body.ids)


@router.post("/accounts/{account_id}/subscription/cancel")
def cancel_account_subscription(account_id: int):
    try:
        return service.cancel_account_subscription(account_id)
    except ValueError as exc:
        _raise_validation(exc)


@router.get("/accounts/{account_id}/activity")
def get_account_activity(
    account_id: int,
    limit: int = Query(1000, ge=1, le=5000),
):
    try:
        return service.get_account_activity(account_id, limit=limit)
    except ValueError as exc:
        _raise_validation(exc)


@router.get("/run-items/{run_item_id}/activity")
def get_run_item_activity(
    run_item_id: int,
    limit: int = Query(1000, ge=1, le=5000),
):
    try:
        return service.get_run_item_activity(run_item_id, limit=limit)
    except ValueError as exc:
        _raise_validation(exc)


@router.post("/accounts/{account_id}/session/refresh", status_code=status.HTTP_202_ACCEPTED)
def refresh_account_session(account_id: int):
    try:
        return service.queue_account_session_refresh(account_id)
    except ValueError as exc:
        _raise_validation(exc)


@router.post("/accounts/session/refresh-batch", status_code=status.HTTP_202_ACCEPTED)
def refresh_account_session_batch(body: AccountSessionRefreshBatchRequest):
    return service.queue_account_session_refresh_batch(body.ids)


@router.get("/accounts/{account_id}/session/refresh/{action_id}")
def get_account_session_refresh_status(account_id: int, action_id: str):
    try:
        return service.get_account_session_refresh_status(account_id, action_id)
    except ValueError as exc:
        _raise_validation(exc)


@router.post("/accounts/{account_id}/subscription/verify")
def verify_account_subscription(account_id: int):
    try:
        return service.verify_account_subscription(account_id)
    except ValueError as exc:
        _raise_validation(exc)


@router.get("/accounts/{account_id}/export-line")
def get_account_export_line(account_id: int):
    try:
        return service.get_account_export_line(account_id)
    except ValueError as exc:
        _raise_validation(exc)


@router.post("/accounts/{account_id}/export-confirmation")
def confirm_account_exported(account_id: int):
    try:
        return service.confirm_account_exported(account_id)
    except ValueError as exc:
        _raise_validation(exc)


@router.post("/upi/proxy-test")
def test_upi_proxy_pool(body: ProxyPoolTestRequest):
    try:
        return service.test_proxy_pool(body.model_dump())
    except ValueError as exc:
        _raise_validation(exc)


@router.post("/upi/proxy-test/stream")
def stream_upi_proxy_pool_test(body: ProxyPoolTestRequest):
    def events():
        for event in service.test_proxy_pool_events(body.model_dump()):
            yield json.dumps(event, ensure_ascii=False) + "\n"

    return StreamingResponse(
        events(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/upi/foarge-test")
def test_upi_foarge(body: FoargeTestRequest):
    try:
        return service.test_foarge(body.model_dump())
    except ValueError as exc:
        _raise_validation(exc)


@router.get("/ideal/payment-api")
def get_ideal_payment_api_status():
    from workbenches.ideal_payment_api import integration_status

    return integration_status()


@router.get("/{module_key}/inventory")
def get_workbench_inventory(
    module_key: str,
    scan_limit: int = Query(200, ge=1, le=1_000_000),
):
    try:
        return service.get_workbench_inventory(module_key, scan_limit=scan_limit)
    except ValueError as exc:
        _raise_validation(exc)


@router.get("/{module_key}/profile")
def get_workbench_profile(module_key: str):
    try:
        return service.get_profile(module_key)
    except ValueError as exc:
        _raise_validation(exc)


@router.get("/{module_key}/recent-successes")
def list_recent_workbench_successes(
    module_key: str,
    limit: int = Query(20, ge=1, le=100),
):
    try:
        return service.list_recent_successes(module_key, limit=limit)
    except ValueError as exc:
        _raise_validation(exc)


@router.get("/{module_key}/results")
def list_module_results(
    module_key: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(200, ge=1, le=1000),
):
    try:
        return service.list_module_results(
            module_key,
            page=page,
            page_size=page_size,
        )
    except ValueError as exc:
        _raise_validation(exc)


@router.get("/gcash/items/{item_id}/qr-image")
def get_gcash_qr_image(item_id: int):
    try:
        target = service.get_gcash_qr_image(item_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return FileResponse(
        target,
        media_type="image/png",
        filename=f"gcash-qr-{int(item_id)}.png",
        content_disposition_type="inline",
    )


@router.post("/gcash/items/{item_id}/qr-image/copied")
def mark_gcash_qr_image_copied(item_id: int):
    try:
        return service.mark_gcash_qr_image_copied(item_id)
    except ValueError as exc:
        _raise_validation(exc)


@router.post("/gcash/items/{item_id}/show-browser")
def show_gcash_browser(item_id: int):
    try:
        return service.show_gcash_browser(item_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


@router.post("/{module_key}/results/clear-failed")
def clear_module_failed_results(module_key: str):
    try:
        return service.clear_module_failed_results(module_key)
    except ValueError as exc:
        _raise_validation(exc)


@router.get("/upi/foarge-credentials")
def list_upi_foarge_credentials(profile_id: int | None = None):
    try:
        return service.list_foarge_credentials(profile_id)
    except (ValueError, RuntimeError) as exc:
        _raise_validation(ValueError(str(exc)))


@router.post("/upi/foarge-credentials")
def add_upi_foarge_credentials(body: FoargeCredentialPoolRequest):
    try:
        return service.add_foarge_credentials(body.model_dump())
    except (ValueError, RuntimeError) as exc:
        _raise_validation(ValueError(str(exc)))


@router.post("/upi/foarge-credentials/{credential_id}/test")
def test_upi_foarge_credential(credential_id: str):
    try:
        return service.test_foarge_credential(credential_id)
    except (ValueError, RuntimeError) as exc:
        _raise_validation(ValueError(str(exc)))


@router.post("/upi/foarge-credentials/{credential_id}/reset")
def reset_upi_foarge_credential(credential_id: str):
    try:
        return service.reset_foarge_credential(credential_id)
    except (ValueError, RuntimeError) as exc:
        _raise_validation(ValueError(str(exc)))


@router.delete("/upi/foarge-credentials/{credential_id}")
def remove_upi_foarge_credential(credential_id: str):
    try:
        return service.remove_foarge_credential(credential_id)
    except (ValueError, RuntimeError) as exc:
        _raise_validation(ValueError(str(exc)))


@router.post("/upi/items/{item_id}/reconcile")
def reconcile_upi_item(item_id: int):
    try:
        return service.reconcile_upi_item(item_id)
    except ValueError as exc:
        _raise_validation(exc)


@router.post("/upi/items/{item_id}/retry", status_code=status.HTTP_202_ACCEPTED)
def retry_upi_item(item_id: int):
    try:
        return service.retry_upi_item(item_id)
    except ValueError as exc:
        _raise_validation(exc)


@router.post("/kakao/items/{item_id}/retry", status_code=status.HTTP_202_ACCEPTED)
def retry_kakao_item(item_id: int):
    try:
        return service.retry_kakao_item(item_id)
    except ValueError as exc:
        _raise_validation(exc)


@router.put("/{module_key}/profile")
def save_workbench_profile(module_key: str, body: WorkbenchProfileSaveRequest):
    try:
        return service.save_profile(
            module_key,
            body.config,
            expected_revision=body.expected_revision,
        )
    except ValueError as exc:
        _raise_validation(exc)


@router.get("/{module_key}/profiles")
def list_workbench_profiles(module_key: str):
    try:
        return service.list_profiles(module_key)
    except ValueError as exc:
        _raise_validation(exc)


@router.post("/{module_key}/profiles")
def create_workbench_profile(module_key: str, body: WorkbenchProfileSaveRequest):
    try:
        return service.save_profile(
            module_key,
            body.config,
            expected_revision=body.expected_revision,
        )
    except ValueError as exc:
        _raise_validation(exc)


@router.patch("/{module_key}/profiles/{profile_id}")
def update_workbench_profile(
    module_key: str,
    profile_id: int,
    body: WorkbenchProfileSaveRequest,
):
    current = service.repository.get_profile_by_id(profile_id)
    if not current or current["module_key"] != str(module_key or "").strip().lower():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "工作台配置不存在")
    expected = body.expected_revision
    if expected is None:
        expected = int(current["revision"])
    try:
        return service.save_profile(module_key, body.config, expected_revision=expected)
    except ValueError as exc:
        _raise_validation(exc)


@router.get("/{module_key}/runs/active")
def get_active_workbench_run(module_key: str):
    try:
        return service.get_active_run(module_key)
    except ValueError as exc:
        _raise_validation(exc)


@router.post("/{module_key}/runs", status_code=status.HTTP_202_ACCEPTED)
def create_workbench_run(module_key: str, body: WorkbenchRunCreateRequest):
    try:
        return service.create_run(module_key, body.model_dump())
    except ValueError as exc:
        _raise_validation(exc)


@router.get("/{module_key}/runs")
def list_workbench_runs(
    module_key: str,
    run_status: str = Query(default="", alias="status"),
    page: int = 1,
    page_size: int = 30,
):
    try:
        return service.list_runs(
            module_key,
            status=run_status,
            page=page,
            page_size=page_size,
        )
    except ValueError as exc:
        _raise_validation(exc)


@router.get("/runs/{run_id}")
def get_workbench_run(run_id: str, include_items: bool = True):
    result = service.get_run(run_id, include_items=include_items)
    if not result:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "工作台运行不存在")
    return result


@router.get("/runs/{run_id}/results")
def list_workbench_results(run_id: str, page: int = 1, page_size: int = 50):
    result = service.list_results(run_id, page=page, page_size=page_size)
    if not result:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "工作台运行不存在")
    return result


@router.post("/runs/{run_id}/cancel")
def cancel_workbench_run(run_id: str):
    result = service.cancel_run(run_id)
    if not result:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "工作台运行不存在")
    return result


@router.post("/runs/{run_id}/retry-failed", status_code=status.HTTP_202_ACCEPTED)
def retry_failed_workbench_items(run_id: str, body: RetryFailedRequest | None = None):
    try:
        result = service.retry_failed(
            run_id,
            concurrency=(body.concurrency if body else None),
        )
    except ValueError as exc:
        _raise_validation(exc)
    if not result:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "工作台运行不存在")
    return result

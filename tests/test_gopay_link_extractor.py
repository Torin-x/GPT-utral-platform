from __future__ import annotations

import asyncio
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import gopay_link_extractor as api_module
from extensions.gopay_link_extractor.extractor import Extractor
from extensions.gopay_link_extractor.models import ExtractionRequest
from extensions.gopay_link_extractor.provider import LocalFixtureProvider
from extensions.gopay_link_extractor.proxy import (
    ProxySpec,
    ProxyValidationError,
    redact_text,
)
from extensions.gopay_link_extractor.service import GoPayLinkExtractionService


def _request(at: str = "fixture-token-1234567890") -> ExtractionRequest:
    return ExtractionRequest(
        at=at,
        indonesia_proxy="http://alice:secret@id.example:8080?country=ID",
        thailand_proxy="http://bob:hidden@th.example:8080?country=TH",
    )


def _run_extraction(at: str, *, max_retries: int = 20):
    async def run():
        events = []
        result = await Extractor(
            LocalFixtureProvider(),
            max_retries=max_retries,
        ).run(_request(at), events.append, asyncio.Event())
        return result, events

    return asyncio.run(run())


def test_proxy_validation_and_redaction():
    proxy = ProxySpec.parse(
        "http://alice:secret@id.example:8080?country=ID",
        "ID",
    )
    assert proxy.redacted_url == "http://***:***@id.example:8080"
    assert redact_text("token via alice:secret", ["token", "alice", "secret"]) == (
        "*** via ***:***"
    )

    try:
        ProxySpec.parse("http://id.example:8080?country=TH", "ID")
    except ProxyValidationError as exc:
        assert exc.code == "PROXY_COUNTRY_MISMATCH"
    else:  # pragma: no cover - documents the expected failure branch
        raise AssertionError("country mismatch must fail")


def test_extractor_success_is_zero_value_and_never_exposes_inputs():
    result, events = _run_extraction("fixture-blocked-2-123456")

    assert result.ok is True
    assert result.zero is True
    assert result.amount == 0
    assert result.currency == "IDR"
    assert result.methods == ["card", "link", "gopay"]
    assert result.retries == 2
    assert result.provider_url.startswith("/gopay-link-demo/provider/cs_test_")
    serialized = " ".join(event.model_dump_json() for event in events)
    assert "fixture-blocked" not in serialized
    assert "alice" not in serialized
    assert "secret" not in serialized


def test_extractor_stops_on_missing_method_nonzero_amount_and_retry_limit():
    missing, _ = _run_extraction("fixture-no-gopay-123456")
    assert missing.error_code == "GOPAY_UNAVAILABLE"

    nonzero, _ = _run_extraction("fixture-nonzero-123456")
    assert nonzero.error_code == "AMOUNT_NOT_ZERO"

    exhausted, _ = _run_extraction("fixture-blocked-25-123456", max_retries=3)
    assert exhausted.error_code == "FINAL_REVIEW_EXHAUSTED"
    assert exhausted.retries == 3


def test_extractor_returns_terminal_cancelled_result():
    async def run():
        cancel = asyncio.Event()
        cancel.set()
        return await Extractor(LocalFixtureProvider()).run(
            _request(),
            lambda _: None,
            cancel,
        )

    result = asyncio.run(run())
    assert result.ok is False
    assert result.error_code == "TASK_CANCELLED"


def _test_app() -> FastAPI:
    api_module.service = GoPayLinkExtractionService()
    app = FastAPI()
    app.include_router(api_module.router, prefix="/api")
    app.include_router(api_module.demo_router)
    return app


def _poll(client: TestClient, task_id: str) -> dict:
    snapshot = {}
    for _ in range(100):
        snapshot = client.get(
            f"/api/gopay-link-extractor/tasks/{task_id}"
        ).json()
        if snapshot.get("status") in {"succeeded", "failed", "cancelled"}:
            return snapshot
        time.sleep(0.01)
    return snapshot


def test_api_creates_and_polls_task_without_persisting_sensitive_inputs():
    payload = {
        "at": "fixture-blocked-2-123456",
        "indonesia_proxy": "http://alice:secret@id.example:8080?country=ID",
        "thailand_proxy": "http://bob:hidden@th.example:8080?country=TH",
    }
    with TestClient(_test_app()) as client:
        created = client.post("/api/gopay-link-extractor/tasks", json=payload)
        assert created.status_code == 202
        task_id = created.json()["id"]

        snapshot = _poll(client, task_id)
        assert snapshot["status"] == "succeeded"
        assert snapshot["result"]["retries"] == 2
        serialized = str(snapshot)
        assert payload["at"] not in serialized
        assert "alice" not in serialized
        assert "secret" not in serialized

        demo = client.get(snapshot["result"]["provider_url"])
        assert demo.status_code == 200
        assert "0 IDR" in demo.text


def test_api_cancels_slow_task_and_reports_missing_tasks():
    payload = {
        "at": "fixture-slow-blocked-5-123456",
        "indonesia_proxy": "http://id.example:8080?country=ID",
        "thailand_proxy": "http://th.example:8080?country=TH",
    }
    with TestClient(_test_app()) as client:
        task_id = client.post(
            "/api/gopay-link-extractor/tasks",
            json=payload,
        ).json()["id"]
        cancelled = client.post(
            f"/api/gopay-link-extractor/tasks/{task_id}/cancel"
        )
        assert cancelled.status_code == 202
        assert _poll(client, task_id)["status"] == "cancelled"

        assert client.get(
            "/api/gopay-link-extractor/tasks/missing"
        ).status_code == 404
        assert client.post(
            "/api/gopay-link-extractor/tasks/missing/cancel"
        ).status_code == 404


def test_api_validation_errors_do_not_echo_sensitive_inputs():
    payload = {
        "at": "fixture-sensitive-token-123456",
        "indonesia_proxy": "ftp://alice:secret@id.example:21?country=ID",
        "thailand_proxy": "http://bob:hidden@th.example:8080?country=TH",
    }
    with TestClient(_test_app()) as client:
        response = client.post("/api/gopay-link-extractor/tasks", json=payload)

    assert response.status_code == 422
    serialized = response.text
    assert payload["at"] not in serialized
    assert payload["indonesia_proxy"] not in serialized
    assert payload["thailand_proxy"] not in serialized
    assert "alice" not in serialized
    assert "secret" not in serialized

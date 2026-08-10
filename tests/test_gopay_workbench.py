from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from sqlmodel import Session, select

from core.db import ExtractedLinkModel, WorkbenchRunItemModel, WorkbenchRunModel, engine
from infrastructure.workbench_proxy_cursors import ProxyPoolReservation
from infrastructure.workbenches_repository import WorkbenchesRepository


class FakeCursorRepository:
    def __init__(self, *, start: int = 0) -> None:
        self.start = start
        self.module_key = ""
        self.requests = []

    def reserve_many(self, _profile_id, requests, *, module_key="upi"):
        self.module_key = module_key
        self.requests = list(requests)
        return {
            request.role: ProxyPoolReservation(
                role=request.role,
                fingerprint=f"fp-{request.role}",
                pool_size=len(str(request.pool).splitlines()),
                reserved=request.reserve_count,
                start=self.start,
                end=self.start + request.reserve_count,
                next_index=self.start + request.reserve_count,
            )
            for request in self.requests
        }


class FakeLogger:
    def __init__(self) -> None:
        self.cancelled = False
        self.success = 0
        self.errors: list[str] = []
        self.events: list[dict] = []
        self.finished = ""

    def set_subtask(self, *_args, **_kwargs):
        pass

    def clear_subtask(self):
        pass

    def log(self, message, *args, **kwargs):
        self.events.append({"message": str(message), **kwargs})

    def is_cancel_requested(self):
        return self.cancelled

    def record_success(self):
        self.success += 1

    def record_error(self, error):
        self.errors.append(str(error))

    def set_progress(self, *_args, **_kwargs):
        pass

    def finish(self, status, *, error=""):
        self.finished = status


def _proxy(country: str, index: int) -> str:
    return f"http://user:pass@{country.lower()}{index}.example:8080?country={country}"


def _seed_run() -> tuple[WorkbenchesRepository, WorkbenchRunModel, dict]:
    repository = WorkbenchesRepository()
    run = WorkbenchRunModel(
        id=f"run_gopay_{time.time_ns()}",
        task_id=f"task_gopay_{time.time_ns()}",
        module_key="gopay",
        entry_mode="manual_token",
        total=1,
        concurrency=1,
    )
    run.set_config_snapshot({})
    item = WorkbenchRunItemModel(
        run_id=run.id,
        sequence=1,
        email="gopay@example.com",
    )
    item.set_credential({"access_token": "fixture-gopay-token"})
    repository.create_run(run, [item])
    return repository, run, repository.list_items(run.id, include_secret=True)[0]


def test_gopay_manifest_uses_the_shared_workbench_contract():
    from workbenches.registry import list_workbenches

    manifest = next(item for item in list_workbenches() if item["key"] == "gopay")

    assert manifest["route"] == "/workbench/gopay"
    assert manifest["entry_modes"] == ["existing_accounts", "manual_token"]
    assert manifest["order"] > next(
        item["order"] for item in list_workbenches() if item["key"] == "kakao"
    )


def test_gopay_config_and_allocator_normalize_and_reserve_id_th_pools():
    from workbenches.gopay_config import canonical_gopay_config
    from workbenches.gopay_proxy_allocator import reserve_gopay_proxy_assignments

    repository = FakeCursorRepository(start=1)
    config = canonical_gopay_config(
        {
            "gopay_indonesia_proxy_pool": "\n".join(
                [_proxy("ID", 0), _proxy("ID", 1), _proxy("ID", 2)]
            ),
            "gopay_thailand_proxy_pool": "\n".join(
                [_proxy("TH", 0), _proxy("TH", 1), _proxy("TH", 2)]
            ),
            "gopay_max_retries": 999,
            "gopay_timeout": 0,
        }
    )

    assignments, usage = reserve_gopay_proxy_assignments(
        7,
        config,
        2,
        repository=repository,
    )

    assert repository.module_key == "gopay"
    assert [request.role for request in repository.requests] == ["channel", "promotion"]
    assert config["gopay_id_proxy_pool"].splitlines()[0] == _proxy("ID", 0)
    assert config["gopay_th_proxy_pool"].splitlines()[0] == _proxy("TH", 0)
    assert "gopay_indonesia_proxy_pool" not in config
    assert "gopay_thailand_proxy_pool" not in config
    assert config["gopay_max_retries"] == 100
    assert config["gopay_timeout"] == 5
    assert assignments[0]["gopay_id_proxy"] == _proxy("ID", 1)
    assert assignments[1]["gopay_id_proxy"] == _proxy("ID", 2)
    assert assignments[0]["gopay_th_proxy"] == _proxy("TH", 1)
    assert assignments[1]["gopay_th_proxy"] == _proxy("TH", 2)
    assert usage["payment"]["reserved"] == 2
    assert usage["promotion"]["reserved"] == 2


def test_gopay_clear_failed_history_retains_a_saved_link():
    repository, run, stored = _seed_run()
    link = "https://provider.example/gopay/retained"
    repository.update_run(run.id, status="failed", stage="completed")
    repository.update_item(
        int(stored["id"]),
        status="failed",
        stage="completed",
        result={"link": link, "provider_url": link},
        error_code="fixture_after_link",
        error_message="fixture failure after link creation",
    )
    repository.save_link(
        module_key="gopay",
        run_id=run.id,
        run_item_id=int(stored["id"]),
        account_id=None,
        url=link,
        details={},
    )

    cleared = repository.clear_module_failed_results("gopay")

    assert cleared == {"deleted_items": 0, "deleted_runs": 0, "retained_items": 1}
    assert repository.list_items(run.id)[0]["result"]["link"] == link


def test_gopay_run_creation_requires_both_proxy_pools(monkeypatch):
    from application.workbenches import WorkbenchesService

    service = WorkbenchesService()
    monkeypatch.setattr(
        service,
        "_resolve_profile",
        lambda *_args, **_kwargs: {"id": 5, "config": {}},
    )
    monkeypatch.setattr(
        service,
        "_prepare_inputs",
        lambda *_args, **_kwargs: [
            {
                "account_id": None,
                "email": "fixture@example.com",
                "credential": {"access_token": "fixture-token"},
            }
        ],
    )
    monkeypatch.setattr(
        service,
        "_create_prepared_run",
        lambda **kwargs: {"prepared": kwargs},
    )

    with pytest.raises(ValueError, match="Indonesia ID proxy pool is required"):
        service.create_run(
            "gopay",
            {
                "entry_mode": "manual_token",
                "options": {"gopay_th_proxy_pool": _proxy("TH", 0)},
            },
        )

    with pytest.raises(ValueError, match="Thailand TH proxy pool is required"):
        service.create_run(
            "gopay",
            {
                "entry_mode": "manual_token",
                "options": {"gopay_id_proxy_pool": _proxy("ID", 0)},
            },
        )


def test_gopay_adapter_maps_core_progress_and_redacts_sensitive_values():
    from extensions.gopay_link_extractor.models import ExtractionResult, ProgressEvent
    from workbenches.gopay_link_adapter import run_gopay_link_extraction

    access_token = "fixture-sensitive-access-token"
    indonesia_proxy = _proxy("ID", 0)
    thailand_proxy = _proxy("TH", 0)
    captured: dict[str, object] = {}
    events: list[dict] = []

    class FakeExtractor:
        async def run(self, request, progress, cancel_event):
            captured["request"] = request
            captured["cancel_event"] = cancel_event
            await progress(
                ProgressEvent(
                    step="proxy",
                    message=f"using {access_token} via {indonesia_proxy}",
                    details={"promotion": thailand_proxy},
                )
            )
            return ExtractionResult(
                ok=True,
                protocol="stripe",
                methods=["card", "link", "gopay"],
                zero=True,
                amount=0,
                currency="IDR",
                provider_url="https://provider.example/gopay/fixture",
                retries=2,
                payment_proxy="http://***:***@id0.example:8080",
                promo_proxy="http://***:***@th0.example:8080",
            )

    result = run_gopay_link_extraction(
        access_token=access_token,
        indonesia_proxy=indonesia_proxy,
        thailand_proxy=thailand_proxy,
        max_retries=20,
        timeout=30,
        on_event=events.append,
        should_cancel=lambda: False,
        extractor=FakeExtractor(),
    )

    request = captured["request"]
    assert request.at == access_token
    assert request.indonesia_proxy == indonesia_proxy
    assert request.thailand_proxy == thailand_proxy
    assert result["link"] == "https://provider.example/gopay/fixture"
    assert result["provider_url"] == result["link"]
    assert result["amount"] == 0
    assert result["currency"] == "IDR"
    assert result["retries"] == 2
    assert events[0]["stage"] == "gopay_proxy"
    serialized = json.dumps({"events": events, "result": result}, ensure_ascii=False)
    assert access_token not in serialized
    assert indonesia_proxy not in serialized
    assert thailand_proxy not in serialized


def test_gopay_pipeline_calls_adapter_and_persists_the_link(monkeypatch):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import workbench_backup
    from workbenches import gopay_link_adapter, gopay_proxy_allocator

    repository, run, stored = _seed_run()
    captured: dict[str, object] = {}

    def fake_reserve(*_args, **_kwargs):
        return (
            [
                {
                    "gopay_id_proxy": _proxy("ID", 0),
                    "gopay_th_proxy": _proxy("TH", 0),
                    "gopay_max_retries": 20,
                    "gopay_timeout": 30,
                }
            ],
            {"payment": {"reserved": 1}, "promotion": {"reserved": 1}},
        )

    def fake_extract(**kwargs):
        captured.update(kwargs)
        kwargs["on_event"](
            {
                "stage": "gopay_checkout",
                "message": "结账会话已创建",
                "state": "done",
                "detail": {"protocol": "stripe"},
            }
        )
        return {
            "ok": True,
            "link": "https://provider.example/gopay/persisted",
            "provider_url": "https://provider.example/gopay/persisted",
            "protocol": "stripe",
            "methods": ["card", "link", "gopay"],
            "zero": True,
            "amount": 0,
            "currency": "IDR",
            "retries": 1,
            "payment_proxy": "http://***:***@id0.example:8080",
            "promo_proxy": "http://***:***@th0.example:8080",
        }

    monkeypatch.setattr(
        gopay_proxy_allocator,
        "reserve_gopay_proxy_assignments",
        fake_reserve,
    )
    monkeypatch.setattr(
        gopay_link_adapter,
        "run_gopay_link_extraction",
        fake_extract,
    )
    monkeypatch.setattr(
        workbench_backup.workbench_backup,
        "request_snapshot",
        lambda *_args, **_kwargs: None,
    )

    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "gopay",
            "entry_mode": "manual_token",
            "concurrency": 1,
            "profile_id": 1,
            "config_snapshot": {
                "gopay_id_proxy_pool": _proxy("ID", 0),
                "gopay_th_proxy_pool": _proxy("TH", 0),
            },
            "items": [
                {
                    "run_item_id": stored["id"],
                    "sequence": stored["sequence"],
                    "email": stored["email"],
                    "access_token": stored["credential"]["access_token"],
                }
            ],
        },
        logger,
    )

    assert captured["access_token"] == "fixture-gopay-token"
    assert captured["indonesia_proxy"] == _proxy("ID", 0)
    assert captured["thailand_proxy"] == _proxy("TH", 0)
    assert logger.success == 1
    assert logger.finished == "succeeded"
    result_item = repository.list_items(run.id)[0]
    assert result_item["status"] == "succeeded"
    assert result_item["result"]["provider_url"] == (
        "https://provider.example/gopay/persisted"
    )
    with Session(engine) as session:
        saved_link = session.exec(
            select(ExtractedLinkModel).where(ExtractedLinkModel.run_item_id == stored["id"])
        ).one()
    assert saved_link.url == "https://provider.example/gopay/persisted"


def test_frontend_places_gopay_in_workbenches_and_redirects_the_legacy_route():
    root = Path(__file__).resolve().parent.parent
    manifests = (root / "frontend" / "src" / "lib" / "workbenches.ts").read_text(
        encoding="utf-8"
    )
    app = (root / "frontend" / "src" / "App.tsx").read_text(encoding="utf-8")

    assert "'gopay'" in manifests
    assert "route: '/workbench/gopay'" in manifests
    assert 'path="/workbench/gopay"' in app
    assert 'moduleKey="gopay"' in app
    assert (
        'path="/gopay-link-extractor"'
        in app
        and 'to="/workbench/gopay"' in app
    )
    nav_block = app.split("const NAV_ITEMS", 1)[1].split("];", 1)[0]
    assert 'path: "/gopay-link-extractor"' not in nav_block

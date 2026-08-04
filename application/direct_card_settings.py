from __future__ import annotations

from typing import Any

from infrastructure.workbenches_repository import WorkbenchesRepository


DIRECT_CARD_PROFILE_KEY = "direct_card"
DIRECT_CARD_MODES = {"full", "bind_only", "link_pay", "link_only"}
DEFAULT_DIRECT_CARD_CONFIG: dict[str, Any] = {
    "bind_proxy_pool": "",
    "promo_proxy_pool": "",
    "flow_mode": "full",
    "concurrency": 5,
}


def canonical_direct_card_config(config: dict[str, Any] | None) -> dict[str, Any]:
    data = dict(config or {})
    mode = str(data.get("flow_mode") or "full").strip().lower()
    try:
        concurrency = int(data.get("concurrency") or 5)
    except (TypeError, ValueError):
        concurrency = 5
    return {
        "bind_proxy_pool": str(data.get("bind_proxy_pool") or ""),
        "promo_proxy_pool": str(data.get("promo_proxy_pool") or ""),
        "flow_mode": mode if mode in DIRECT_CARD_MODES else "full",
        "concurrency": max(1, min(50, concurrency)),
    }


class DirectCardSettingsService:
    def __init__(self, repository: WorkbenchesRepository | None = None) -> None:
        self.repository = repository or WorkbenchesRepository()

    def get_profile(self) -> dict[str, Any]:
        profile = self.repository.get_profile(DIRECT_CARD_PROFILE_KEY)
        if not profile:
            return {"profile": None, "config": dict(DEFAULT_DIRECT_CARD_CONFIG)}
        result = dict(profile)
        result["config"] = canonical_direct_card_config(
            dict(profile.get("config") or {})
        )
        return {"profile": result, "config": result["config"]}

    def save_profile(
        self,
        config: dict[str, Any],
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        normalized = canonical_direct_card_config(config)
        try:
            profile = self.repository.save_profile(
                DIRECT_CARD_PROFILE_KEY,
                normalized,
                expected_revision=expected_revision,
            )
        except RuntimeError as exc:
            if str(exc) == "profile_revision_conflict":
                raise ValueError("profile_revision_conflict") from exc
            raise

        from services.workbench_backup import workbench_backup

        workbench_backup.request_snapshot("direct_card_profile_saved")
        return {"ok": True, "profile": profile, "config": normalized}


direct_card_settings_service = DirectCardSettingsService()

from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True, slots=True)
class WorkbenchManifest:
    key: str
    title: str
    route: str
    description: str
    order: int
    entry_modes: tuple[str, ...] = (
        "auto_register",
        "existing_accounts",
        "manual_token",
    )

    def serialize(self) -> dict:
        data = asdict(self)
        data["entry_modes"] = list(self.entry_modes)
        return data


_MANIFESTS = (
    WorkbenchManifest(
        key="register",
        title="注册",
        route="/workbench/register",
        description="省流无头或 Roxy 指纹注册与 AT/Session 导入",
        order=10,
        entry_modes=("auto_register", "manual_token"),
    ),
    WorkbenchManifest(
        key="pix",
        title="PIX 提链",
        route="/workbench/pix",
        description="自动注册、已有账号或多 AT 批量提取 PIX 链接",
        order=20,
    ),
    WorkbenchManifest(
        key="upi",
        title="UPI 提链",
        route="/workbench/upi",
        description="印度通道池 + 中间促销池的批量 UPI 提链",
        order=30,
        entry_modes=("existing_accounts", "manual_token"),
    ),
    WorkbenchManifest(
        key="kakao",
        title="韩国提链",
        route="/workbench/kakao",
        description="韩国 KR Checkout/Provider + VN Promotion 的 Kakao/Nicepay 批量提链",
        order=40,
        entry_modes=("existing_accounts", "manual_token"),
    ),
    WorkbenchManifest(
        key="gopay",
        title="GoPay 提链",
        route="/workbench/gopay",
        description="印尼 ID Checkout/Provider + 泰国 TH Promotion 的 GoPay 0 IDR 批量提链",
        order=45,
        entry_modes=("existing_accounts", "manual_token"),
    ),
    WorkbenchManifest(
        key="ideal",
        title="iDEAL 提链",
        route="/workbench/ideal",
        description="荷兰 NL Checkout/Provider + VN Promotion 的 iDEAL 批量提链",
        order=50,
        entry_modes=("existing_accounts", "manual_token"),
    ),
    WorkbenchManifest(
        key="gcash",
        title="菲律宾 GCash 提链",
        route="/workbench/gcash",
        description="菲律宾 PH/PHP Checkout + Promotion + GCash/Adyen 批量提链",
        order=70,
        entry_modes=("existing_accounts", "manual_token"),
    ),
    WorkbenchManifest(
        key="paypal",
        title="PayPal 提链",
        route="/workbench/paypal",
        description="21 国账单轮转，主代理贯穿完整链路、跨区代理仅用于 Promotion，输出 PayPal BA 或 Stripe PM redirect",
        order=60,
        entry_modes=("existing_accounts", "manual_token"),
    ),
)


def list_workbenches() -> list[dict]:
    return [item.serialize() for item in sorted(_MANIFESTS, key=lambda item: item.order)]


def get_workbench(key: str) -> WorkbenchManifest:
    normalized = str(key or "").strip().lower()
    for item in _MANIFESTS:
        if item.key == normalized:
            return item
    raise KeyError(normalized)

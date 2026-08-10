from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator


class ExtractionRequest(BaseModel):
    at: str = Field(min_length=8, max_length=16_384)
    indonesia_proxy: str = Field(min_length=8, max_length=2_048)
    thailand_proxy: str = Field(min_length=8, max_length=2_048)

    @field_validator("at", "indonesia_proxy", "thailand_proxy")
    @classmethod
    def strip_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("输入为空")
        return value

    @field_validator("indonesia_proxy", "thailand_proxy")
    @classmethod
    def validate_proxy_url(cls, value: str) -> str:
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("代理端口格式有误") from exc
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or port is None:
            raise ValueError("代理格式应为 http(s)://[user:pass@]host:port")
        return value


class ProgressEvent(BaseModel):
    step: str
    message: str
    state: Literal["running", "done", "warning", "error"] = "running"
    details: dict[str, Any] = Field(default_factory=dict)


class ExtractionResult(BaseModel):
    ok: bool
    protocol: str | None = None
    methods: list[str] = Field(default_factory=list)
    zero: bool = False
    amount: int | None = None
    currency: str | None = None
    provider_url: str | None = None
    retries: int = 0
    payment_proxy: str | None = None
    promo_proxy: str | None = None
    error_code: str | None = None
    error_message: str | None = None


class TaskSnapshot(BaseModel):
    id: str
    status: Literal["queued", "running", "succeeded", "failed", "cancelled"]
    progress: list[ProgressEvent] = Field(default_factory=list)
    result: ExtractionResult | None = None


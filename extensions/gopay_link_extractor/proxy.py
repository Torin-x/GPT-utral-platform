from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit


class ProxyValidationError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(slots=True)
class ProxySpec:
    scheme: str
    host: str
    port: int
    username: str | None
    password: str | None
    country_code: str

    @classmethod
    def parse(cls, value: str, expected_country: str) -> "ProxySpec":
        try:
            parsed = urlsplit(value.strip())
            port = parsed.port
        except ValueError as exc:
            raise ProxyValidationError("PROXY_FORMAT_INVALID", "代理端口格式有误") from exc

        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"} or not parsed.hostname or port is None:
            raise ProxyValidationError(
                "PROXY_FORMAT_INVALID",
                "代理格式应为 http(s)://[user:pass@]host:port",
            )

        expected = expected_country.upper()
        hints = parse_qs(parsed.query).get("country", [])
        country = hints[0].upper() if hints else expected
        if country != expected:
            raise ProxyValidationError(
                "PROXY_COUNTRY_MISMATCH",
                f"出口国家标记为 {country}，期望 {expected}",
            )

        return cls(
            scheme=scheme,
            host=parsed.hostname,
            port=port,
            username=unquote(parsed.username) if parsed.username else None,
            password=unquote(parsed.password) if parsed.password else None,
            country_code=country,
        )

    @property
    def redacted_url(self) -> str:
        auth = "***:***@" if self.username is not None or self.password is not None else ""
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{auth}{host}:{self.port}"


def redact_text(text: str, secrets: list[str | None]) -> str:
    result = text
    values = {item for item in secrets if item}
    for secret in sorted(values, key=len, reverse=True):
        result = result.replace(secret, "***")
    return result


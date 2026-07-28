from __future__ import annotations

from vendor.turb_gpt_free_register.core.foarge_client import FoargeClient


class _Response:
    status_code = 200
    headers: dict[str, str] = {}

    @staticmethod
    def json() -> dict[str, object]:
        return {"ok": True, "publisher": {"id": "publisher-1"}}


class _Session:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    def request(self, method: str, url: str, **kwargs: object) -> _Response:
        self.calls.append((method, url, kwargs))
        return _Response()


def test_foarge_client_routes_http_and_https_through_local_proxy():
    session = _Session()
    client = FoargeClient(
        "publisher-token",
        session=session,
        local_proxy="127.0.0.1:7897",
        max_retries=0,
    )

    client.get_me()

    assert len(session.calls) == 1
    _method, _url, kwargs = session.calls[0]
    assert kwargs["proxies"] == {
        "http": "http://127.0.0.1:7897",
        "https": "http://127.0.0.1:7897",
    }

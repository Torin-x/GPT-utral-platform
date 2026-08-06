from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable


_STATUS_RE = re.compile(r"\b(?:failed|http)\s+(\d{3})\b", re.IGNORECASE)


def _load_kakao_extract():
    from vendor.turb_gpt_free_register.core import kakao_extract

    return kakao_extract


def _unique_proxy_lines(raw_pool: str, kakao_extract) -> list[tuple[int, str, str]]:
    items: list[tuple[int, str, str]] = []
    seen: set[str] = set()
    for source_index, raw in enumerate(str(raw_pool or "").splitlines()):
        original = raw.strip()
        if not original or original.startswith("#"):
            continue
        normalized = kakao_extract.normalize_proxy_url(original)
        key = kakao_extract.proxy_chain_key(normalized)
        if not normalized or not key or key in seen:
            continue
        seen.add(key)
        items.append((source_index, original, normalized))
    return items


def preflight_kakao_proxy_pool(
    proxy_pool: str,
    *,
    role: str,
    access_token: str = "",
    access_tokens: list[tuple[str, str]] | None = None,
    outer_proxy: str = "",
    concurrency: int = 32,
    sample_size: int | None = None,
    expected_country: str = "",
    allow_any_country: bool = False,
    kakao_extract=None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    module = kakao_extract or _load_kakao_extract()
    normalized_role = str(role or "").strip().lower()
    if normalized_role not in {"checkout", "promotion"}:
        raise ValueError("韩国代理预检角色必须是 checkout 或 promotion")
    token_candidates: list[tuple[str, str]] = []
    seen_tokens: set[str] = set()
    for raw_token, raw_account in access_tokens or []:
        candidate = str(raw_token or "").strip()
        if not candidate or candidate in seen_tokens:
            continue
        seen_tokens.add(candidate)
        token_candidates.append((candidate, str(raw_account or "").strip()))
    fallback_token = str(access_token or "").strip()
    if fallback_token and fallback_token not in seen_tokens:
        token_candidates.insert(0, (fallback_token, ""))
    if normalized_role == "checkout" and not token_candidates:
        raise ValueError("KR /me 预检需要一个可用的 ChatGPT Access Token")

    all_items = _unique_proxy_lines(proxy_pool, module)
    if not all_items:
        raise ValueError("代理池中没有可用节点")
    selected = all_items
    if sample_size is not None:
        size = max(1, min(int(sample_size or 1), len(all_items)))
        if size < len(all_items):
            indexes = (
                [0]
                if size == 1
                else [
                    round(position * (len(all_items) - 1) / (size - 1))
                    for position in range(size)
                ]
            )
            selected = [all_items[index] for index in indexes]

    workers = max(1, min(int(concurrency or 1), 20, len(selected)))
    normalized_expected_country = str(expected_country or "").strip().upper()
    if allow_any_country:
        normalized_expected_country = ""
    elif not re.fullmatch(r"[A-Z]{2}", normalized_expected_country):
        normalized_expected_country = "KR" if normalized_role == "checkout" else "VN"
    started_at = time.monotonic()
    token_lock = threading.Lock()
    invalid_token_indexes: set[int] = set()

    def probe(probe_index: int, item: tuple[int, str, str]) -> dict[str, Any]:
        source_index, _original, normalized = item
        started = time.monotonic()
        token_account = ""
        tokens_tried = 0
        if normalized_role == "checkout":
            with token_lock:
                available_indexes = [
                    index
                    for index in range(len(token_candidates))
                    if index not in invalid_token_indexes
                ]
            if not available_indexes:
                available_indexes = list(range(len(token_candidates)))
            token_offset = probe_index % len(available_indexes)
            token_order = available_indexes[token_offset:] + available_indexes[:token_offset]
            ok = False
            detail = ""
            for token_index in token_order:
                token, account = token_candidates[token_index]
                tokens_tried += 1
                checkout_kwargs = {"outer_proxy": str(outer_proxy or "")}
                if normalized_expected_country != "KR":
                    checkout_kwargs["expected_country"] = normalized_expected_country
                ok, detail = module.preflight_checkout_access(token, normalized, **checkout_kwargs)
                rendered_attempt = str(detail or "").strip()
                status_match = _STATUS_RE.search(rendered_attempt)
                status_code = int(status_match.group(1)) if status_match else None
                if status_code != 401:
                    token_account = account
                    break
                with token_lock:
                    invalid_token_indexes.add(token_index)
        else:
            promotion_kwargs = {"outer_proxy": str(outer_proxy or "")}
            if normalized_expected_country != "VN":
                promotion_kwargs["expected_country"] = normalized_expected_country
            ok, detail = module.preflight_proxy(normalized, "promotion", **promotion_kwargs)
        rendered = str(detail or "").strip()
        status_match = _STATUS_RE.search(rendered)
        geo_verified = normalized_role == "checkout" and rendered.lower().startswith(
            "chatgpt /me failed"
        )
        if status_match and int(status_match.group(1)) == 403 and "<html" in rendered.lower():
            rendered = "ChatGPT /me failed 403: ChatGPT edge access denied (HTML)"
        return {
            "source_index": source_index,
            "index": source_index + 1,
            "host": module.proxy_label(normalized),
            "ok": bool(ok),
            "country": (
                rendered.upper()
                if ok and re.fullmatch(r"[A-Za-z]{2}", rendered)
                else normalized_expected_country if ok or geo_verified else ""
            ),
            "status_code": int(status_match.group(1)) if status_match else None,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "error": "" if ok else rendered[:500],
            "token_account": token_account,
            "tokens_tried": tokens_tried,
        }

    results: list[dict[str, Any]] = []

    def report_progress() -> None:
        if on_progress is None:
            return
        completed = len(results)
        success_count = sum(1 for item in results if item.get("ok") is True)
        on_progress(
            {
                "completed": completed,
                "total": len(selected),
                "success_count": success_count,
                "failure_count": completed - success_count,
                "concurrency": workers,
                "elapsed_ms": int((time.monotonic() - started_at) * 1000),
            }
        )

    report_progress()
    with ThreadPoolExecutor(
        max_workers=workers,
        thread_name_prefix="kakao-pool-preflight",
    ) as pool:
        futures = {
            pool.submit(probe, probe_index, item): item
            for probe_index, item in enumerate(selected)
        }
        for future in as_completed(futures):
            item = futures[future]
            try:
                results.append(future.result())
            except Exception as exc:
                source_index, _original, normalized = item
                results.append(
                    {
                        "source_index": source_index,
                        "index": source_index + 1,
                        "host": module.proxy_label(normalized),
                        "ok": False,
                        "country": "",
                        "status_code": None,
                        "latency_ms": 0,
                        "error": f"{type(exc).__name__}: {exc}"[:500],
                        "_exception_type": type(exc).__name__,
                    }
                )
            report_progress()
    results.sort(key=lambda item: int(item["source_index"]))
    exception_results = [item for item in results if item.get("_exception_type")]
    import_errors = [
        item
        for item in exception_results
        if item.get("_exception_type") in {"ImportError", "ModuleNotFoundError"}
    ]
    if import_errors:
        raise RuntimeError(f"代理预检程序错误，代理池未修改：{import_errors[0]['error']}")
    if exception_results and len(exception_results) == len(results):
        signatures = {
            (str(item.get("_exception_type")), str(item.get("error")))
            for item in exception_results
        }
        if len(signatures) == 1:
            raise RuntimeError(
                "代理预检全部因同一本地异常失败，代理池未修改："
                f"{exception_results[0]['error']}"
            )
    if normalized_role == "checkout" and results and all(
        item.get("status_code") == 401 for item in results
    ):
        raise ValueError("KR /me 预检全部返回 401，请先更新账号库 Access Token；代理池未修改")
    passed_indexes = {
        int(item["source_index"])
        for item in results
        if item.get("ok") is True
    }
    selected_indexes = {item[0] for item in selected}
    cleaned = [
        original
        for source_index, original, _normalized in all_items
        if source_index not in selected_indexes or source_index in passed_indexes
    ]
    success_count = len(passed_indexes)
    successful_token_accounts = list(
        dict.fromkeys(
            str(item.get("token_account") or "")
            for item in results
            if item.get("ok") and item.get("token_account")
        )
    )
    for item in results:
        item.pop("_exception_type", None)
    return {
        "ok": success_count == len(selected),
        "role": normalized_role,
        "expected_country": normalized_expected_country,
        "total_pool": len(all_items),
        "total": len(selected),
        "success_count": success_count,
        "failure_count": len(selected) - success_count,
        "removed_count": len(selected) - success_count,
        "concurrency": workers,
        "elapsed_ms": int((time.monotonic() - started_at) * 1000),
        "token_account": successful_token_accounts[0]
        if successful_token_accounts
        else "",
        "token_accounts": successful_token_accounts,
        "token_candidate_count": len(token_candidates),
        "cleaned_proxy_pool": "\n".join(cleaned),
        "results": results,
    }

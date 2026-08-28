from __future__ import annotations

import json

from tools.inspect_har_stripe_confirm import (
    _task_evidence,
    audit,
    combine_evidence,
    compare,
)


def _entry(url: str, body: str, *, status: int = 200, response=None):
    return {
        "request": {
            "method": "POST",
            "url": url,
            "headers": [
                {"name": "Origin", "value": "https://chatgpt.com"},
                {"name": "Cookie", "value": "session=must-not-leak"},
            ],
            "postData": {
                "mimeType": "application/x-www-form-urlencoded",
                "text": body,
            },
        },
        "response": {
            "status": status,
            "headers": [{"name": "request-id", "value": "req_fixture"}],
            "content": {"text": json.dumps(response or {})},
        },
    }


def test_audit_reports_field_names_without_secret_values(tmp_path):
    secret = "seti_fixture_secret_do_not_print"
    captcha = "captcha_do_not_print"
    har = {
        "log": {
            "entries": [
                _entry(
                    "https://api.stripe.com/v1/setup_intents/seti_fixture/confirm",
                    f"client_secret={secret}&radar_options%5Bhcaptcha_token%5D={captcha}&use_stripe_sdk=true",
                    status=402,
                    response={
                        "error": {
                            "type": "card_error",
                            "code": "card_declined",
                            "decline_code": "generic_decline",
                            "message": "Declined",
                        }
                    },
                ),
                _entry(
                    "https://api.stripe.com/v1/confirmation_tokens",
                    "payment_method=pm_fixture",
                ),
            ]
        }
    }
    path = tmp_path / "fixture.har"
    path.write_text(json.dumps(har), encoding="utf-8")

    report = audit(path)
    rendered = json.dumps(report)

    assert report["evidence"]["setup_intent_confirm"] is True
    assert report["evidence"]["confirmation_token"] is True
    assert report["entries"][0]["request_id"] == "req_fixture"
    assert report["entries"][0]["error"]["decline_code"] == "generic_decline"
    assert secret not in rendered
    assert captcha not in rendered
    assert "must-not-leak" not in rendered


def test_compare_highlights_missing_protocol_stage(tmp_path):
    left_path = tmp_path / "left.har"
    right_path = tmp_path / "right.har"
    left_path.write_text(
        json.dumps({"log": {"entries": [_entry("https://api.stripe.com/v1/confirmation_tokens", "a=1")]}}),
        encoding="utf-8",
    )
    right_path.write_text(json.dumps({"log": {"entries": []}}), encoding="utf-8")

    result = compare(audit(left_path), audit(right_path))

    assert result["only_left_kinds"] == ["confirmation_token"]


def test_protocol_verdict_requires_confirm_and_active_subscription(tmp_path):
    har = {
        "log": {
            "entries": [
                _entry(
                    "https://chatgpt.com/backend-api/payments/checkout/confirm",
                    "{}",
                ),
                _entry(
                    "https://api.stripe.com/v1/setup_intents/seti_fixture/confirm",
                    "use_stripe_sdk=true",
                ),
                _entry(
                    "https://chatgpt.com/backend-api/subscriptions",
                    "",
                    response={"plan_type": "plus", "status": "active"},
                ),
            ]
        }
    }
    path = tmp_path / "complete.har"
    path.write_text(json.dumps(har), encoding="utf-8")

    report = audit(path)

    assert report["protocol"]["verdict"] == "complete"
    assert report["protocol"]["hsw"] == "not_observed_in_har_inconclusive"


def test_protocol_verdict_reports_failed_confirm_without_leaking_ids(tmp_path):
    secret_id = "seti_super_sensitive_fixture"
    har = {
        "log": {
            "entries": [
                _entry(
                    f"https://api.stripe.com/v1/setup_intents/{secret_id}/confirm",
                    "use_stripe_sdk=true",
                    status=402,
                    response={
                        "error": {
                            "code": "card_declined",
                            "message": f"Intent {secret_id} declined",
                        }
                    },
                )
            ]
        }
    }
    path = tmp_path / "failed.har"
    path.write_text(json.dumps(har), encoding="utf-8")

    report = audit(path)

    assert report["protocol"]["verdict"] == "failed"
    assert report["protocol"]["failure_entries"] == [0]
    assert secret_id not in json.dumps(report)


def test_overall_completion_combines_browser_and_server_evidence(tmp_path):
    browser = {
        "protocol": {"verdict": "complete"},
    }
    task_path = tmp_path / "task.json"
    task_path.write_text(
        json.dumps(
            {
                "task": {
                    "status": "done",
                    "result": {
                        "setup_status": "succeeded",
                        "verify_status": 200,
                        "subscription_status": 200,
                        "subscription_plan": "plus",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    task = _task_evidence(task_path)
    overall = combine_evidence(browser, task)

    assert task["verdict"] == "complete"
    assert overall["verdict"] == "complete"
    assert overall["missing_evidence"] == []


def test_browser_har_alone_cannot_claim_end_to_end_completion():
    overall = combine_evidence({"protocol": {"verdict": "complete"}}, None)

    assert overall["verdict"] == "incomplete"
    assert overall["missing_evidence"] == ["verified_server_task_result"]

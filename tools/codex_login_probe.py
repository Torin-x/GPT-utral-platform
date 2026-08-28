from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from application.ctf_plus import CtfPlusAccountsService
from application.workbench_pipeline import _resolve_local_proxy


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--account-id", type=int, required=True)
    parser.add_argument("--kind", choices=("2fa", "email_otp"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    os.environ["CODEX_AUTH_URL_SOURCE"] = "local"
    os.environ["CODEX_STOP_BEFORE_PHONE"] = "true"
    os.environ["CODEX_LOW_TRAFFIC"] = "true"
    os.environ["CODEX_STATIC_CACHE"] = "true"
    os.environ["CODEX_TRAFFIC_CAPTURE"] = "true"
    os.environ["CODEX_TRAFFIC_OUTPUT"] = str(
        args.output.with_suffix(".traffic.json").resolve()
    )

    logs: list[str] = []

    def log(message) -> None:
        value = str(message or "")
        logs.append(value)
        print(value, flush=True)

    outcome = {
        "account_id": args.account_id,
        "kind": args.kind,
        "ok": False,
        "checkpoint_reached": False,
    }
    try:
        CtfPlusAccountsService().run_codex_oauth_browser(
            account_id=args.account_id,
            browser_mode="legacy_cloak",
            cloak_headed=True,
            local_proxy=_resolve_local_proxy({}),
            log_fn=log,
        )
        outcome["ok"] = True
    except Exception as exc:
        outcome["checkpoint_reached"] = "CODEX_PHONE_CHECKPOINT_REACHED" in str(exc)
        outcome["error_type"] = type(exc).__name__
        outcome["error"] = str(exc)[:500]
    finally:
        evidence_terms = (
            "省流",
            "流量",
            "密码",
            "身份验证器",
            "邮箱验证码",
            "邮箱 OTP",
            "后续授权步骤",
            "检查点",
            "CODEX_PHONE_CHECKPOINT",
        )
        outcome["evidence"] = [
            line for line in logs if any(term in line for term in evidence_terms)
        ]
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(outcome, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print("PROBE_RESULT=" + json.dumps(outcome, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

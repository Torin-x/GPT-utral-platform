from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable


PROJECT_ROOT = Path(__file__).resolve().parent.parent
VENDOR_ROOT = PROJECT_ROOT / "vendor" / "turb_gpt_free_register"
BRIDGE_RUNNER = VENDOR_ROOT / "bridge_runner.py"
MAX_PROTOCOL_LINE = 16 * 1024 * 1024


class LegacyBridgeError(RuntimeError):
    pass


def _terminate_tree(process: subprocess.Popen, *, graceful_seconds: float = 0.0) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        if graceful_seconds > 0 and hasattr(signal, "CTRL_BREAK_EVENT"):
            try:
                process.send_signal(signal.CTRL_BREAK_EVENT)
                process.wait(timeout=max(0.1, float(graceful_seconds)))
                return
            except Exception:
                pass
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            return
        except Exception:
            pass
    try:
        process.terminate()
        process.wait(timeout=5)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass


class LegacyEngineBridge:
    @staticmethod
    def _command() -> list[str]:
        if getattr(sys, "frozen", False):
            return [sys.executable, "--legacy-worker"]
        return [sys.executable, "-u", str(BRIDGE_RUNNER)]

    @staticmethod
    def _artifact(run_item_id: int) -> Path:
        data_root = Path(
            os.getenv("APP_DATA_DIR")
            or (PROJECT_ROOT / "data")
        ).expanduser().resolve()
        return data_root / "runtime-artifacts" / str(int(run_item_id)) / "bridge-result.json"

    def run(
        self,
        operation: str,
        *,
        run_item_id: int,
        input_data: dict,
        config: dict,
        on_event: Callable[[dict], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
        timeout: float = 3600,
    ) -> dict[str, Any]:
        if not BRIDGE_RUNNER.is_file():
            raise LegacyBridgeError(f"Legacy Bridge 不存在: {BRIDGE_RUNNER}")
        request_id = uuid.uuid4().hex
        request = {
            "protocol_version": 1,
            "request_id": request_id,
            "operation": operation,
            "run_item_id": int(run_item_id),
            "input": dict(input_data or {}),
            "config": dict(config or {}),
        }
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        creationflags = (
            int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
            if os.name == "nt"
            else 0
        )
        process = subprocess.Popen(
            self._command(),
            cwd=str(VENDOR_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            creationflags=creationflags,
        )
        stderr_lines: list[str] = []

        def drain_stderr() -> None:
            if process.stderr is None:
                return
            for line in process.stderr:
                if len(stderr_lines) < 100:
                    stderr_lines.append(line.rstrip())

        threading.Thread(target=drain_stderr, daemon=True).start()
        assert process.stdin is not None
        process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
        process.stdin.flush()
        process.stdin.close()
        started = time.monotonic()
        result: dict[str, Any] | None = None
        last_error = ""
        assert process.stdout is not None
        stdout_queue: "queue.Queue[str | None]" = queue.Queue()

        def drain_stdout() -> None:
            assert process.stdout is not None
            for output_line in process.stdout:
                stdout_queue.put(output_line)
            stdout_queue.put(None)

        threading.Thread(target=drain_stdout, daemon=True).start()
        try:
            while True:
                if should_cancel and should_cancel():
                    payment = config.get("api_payment") if isinstance(config.get("api_payment"), dict) else {}
                    cancel_grace = min(
                        30.0,
                        max(5.0, float(payment.get("poll_interval") or 10.0) + 5.0),
                    )
                    _terminate_tree(process, graceful_seconds=cancel_grace)
                    raise LegacyBridgeError("任务已取消")
                if time.monotonic() - started > max(1.0, float(timeout)):
                    _terminate_tree(process)
                    raise LegacyBridgeError(f"Legacy Worker 超时: {operation}")
                try:
                    line = stdout_queue.get(timeout=0.2)
                except queue.Empty:
                    line = ""
                if line is None:
                    break
                if line:
                    if len(line) > MAX_PROTOCOL_LINE:
                        _terminate_tree(process)
                        raise LegacyBridgeError("Legacy Worker 协议帧过大")
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        if on_event:
                            on_event({"type": "log", "level": "info", "stage": "legacy", "message": line.rstrip()})
                        continue
                    event_request_id = str(event.get("request_id") or "")
                    if event_request_id and event_request_id != request_id:
                        continue
                    if on_event:
                        on_event(event)
                    event_type = str(event.get("type") or "")
                    if event_type == "result":
                        result = dict(event.get("result") or {})
                    elif event_type == "error":
                        last_error = str(event.get("message") or event.get("error") or "")
                elif process.poll() is not None:
                    break
            code = process.wait(timeout=5)
        finally:
            if process.poll() is None:
                _terminate_tree(process)
        if result is not None and code == 0:
            return result
        artifact = self._artifact(run_item_id)
        if artifact.is_file():
            try:
                recovered = json.loads(artifact.read_text(encoding="utf-8"))
                if (
                    str(recovered.get("request_id") or "") == request_id
                    and recovered.get("status") == "succeeded"
                    and isinstance(recovered.get("result"), dict)
                ):
                    if on_event:
                        on_event(
                            {
                                "type": "recovered",
                                "stage": "artifact_recovery",
                                "message": "已从 Bridge 原子结果文件补录终态",
                            }
                        )
                    return dict(recovered["result"])
            except Exception:
                pass
        detail = last_error or "\n".join(stderr_lines[-10:]) or f"exit={code}"
        raise LegacyBridgeError(detail)


legacy_engine_bridge = LegacyEngineBridge()

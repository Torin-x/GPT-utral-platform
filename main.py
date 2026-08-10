import os
import sys
from contextlib import asynccontextmanager
from datetime import datetime

# 把 stdout/stderr 强制成 utf-8（Windows 中文版默认是 gbk，碰到 ✗ ✓ 等
# 非 GBK 字符会抛 UnicodeEncodeError 让进程崩溃）。errors="replace" 双保险，
# 任何编码失败的字符替换成 ? 而不是抛错。
# 同时设置 PYTHONUTF8 环境变量，确保子进程也使用 UTF-8。
os.environ.setdefault("PYTHONUTF8", "1")
for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
# 兜底：如果 reconfigure 不可用（PyInstaller 某些版本），用 wrapper 包一层
if sys.stdout is not None and getattr(sys.stdout, "encoding", "").lower() not in ("utf-8", "utf8"):
    try:
        import io
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass
if sys.stderr is not None and getattr(sys.stderr, "encoding", "").lower() not in ("utf-8", "utf8"):
    try:
        import io
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

# PyInstaller worker entry must run before importing the main application's
# ``core`` package. The vendored project also owns a package named ``core``;
# importing the target package first would bind the wrong modules in
# ``sys.modules`` and break the isolated Bridge contract.
if len(sys.argv) > 1 and sys.argv[1] == "--legacy-worker":
    import runpy
    from pathlib import Path

    bundle_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    legacy_root = bundle_root / "vendor" / "turb_gpt_free_register"
    sys.path.insert(0, str(legacy_root))
    runpy.run_path(str(legacy_root / "bridge_runner.py"), run_name="__main__")
    raise SystemExit(0)

from core.server_guard import guard_duplicate_start

guard_duplicate_start()

from fastapi import FastAPI
from fastapi.encoders import ENCODERS_BY_TYPE
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from core.datetime_utils import serialize_datetime


# SQLite drops timezone metadata from UTC datetimes. FastAPI's default encoder
# would serialize those values without an offset, causing browsers to treat UTC
# as local time. Keep one API-wide contract: every datetime is emitted as UTC Z.
ENCODERS_BY_TYPE[datetime] = serialize_datetime

# PyInstaller 静态分析钩子 — 让 modulefinder 跟踪到 Solver 子进程依赖（quart 等）
# 不会在运行时执行，只是给 PyInstaller 看
if False:  # pragma: no cover
    import services.turnstile_solver.api_solver  # noqa: F401
    import quart  # noqa: F401
    import patchright  # noqa: F401
    import rich  # noqa: F401

from api.account_checks import router as account_checks_router
from api.account_tools import router as account_tools_router
from api.accounts import router as accounts_router
from api.actions import router as actions_router
from api.auth import router as auth_router
from api.bitbrowser_profiles import router as bitbrowser_profiles_router
from api.config import router as config_router
from api.direct_card import router as direct_card_router
from api.gopay_link_extractor import (
    demo_router as gopay_link_extractor_demo_router,
    router as gopay_link_extractor_router,
)
from core.auth import AuthMiddleware
from api.health import router as health_router
from api.lifecycle import router as lifecycle_router
from api.platform_capabilities import router as platform_capabilities_router
from api.platforms import router as platforms_router
from api.provider_definitions import router as provider_definitions_router
from api.provider_settings import router as provider_settings_router
from api.proxies import router as proxies_router
from api.sms import router as sms_router
from api.sms_pool import router as sms_pool_router
from api.stats import router as stats_router
from api.system import router as system_router
from api.task_commands import router as task_commands_router
from api.task_logs import router as task_logs_router
from api.workbenches import router as workbenches_router
from api.tasks import router as tasks_router
from core.db import init_db
from core.registry import load_all
from providers.registry import load_all as load_providers


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    from services.workbench_backup import workbench_backup
    workbench_backup.start()
    load_all()
    load_providers()
    print("[OK] 数据库初始化完成")
    from core.registry import list_platforms
    print(f"[OK] 已加载平台: {[p['name'] for p in list_platforms()]}")
    from core.scheduler import scheduler
    scheduler.start()
    from services.task_runtime import task_runtime
    task_runtime.start()
    from services.solver_manager import start_async
    start_async()
    from core.lifecycle import lifecycle_manager
    lifecycle_manager.start()
    yield
    from core.lifecycle import lifecycle_manager as _lifecycle_manager
    _lifecycle_manager.stop()
    from core.scheduler import scheduler as _scheduler
    _scheduler.stop()
    from services.task_runtime import task_runtime as _task_runtime
    _task_runtime.stop()
    from services.solver_manager import stop
    stop()
    workbench_backup.stop()


app = FastAPI(title="Account Manager", version="2.0.0", lifespan=lifespan)

app.add_middleware(AuthMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(accounts_router, prefix="/api")
app.include_router(account_checks_router, prefix="/api")
app.include_router(account_tools_router, prefix="/api")
app.include_router(actions_router, prefix="/api")
app.include_router(auth_router, prefix="/api")
app.include_router(bitbrowser_profiles_router, prefix="/api")
app.include_router(config_router, prefix="/api")
app.include_router(direct_card_router, prefix="/api")
app.include_router(gopay_link_extractor_router, prefix="/api")
app.include_router(gopay_link_extractor_demo_router)
app.include_router(health_router, prefix="/api")
app.include_router(lifecycle_router, prefix="/api")
app.include_router(platforms_router, prefix="/api")
app.include_router(platform_capabilities_router, prefix="/api")
app.include_router(provider_definitions_router, prefix="/api")
app.include_router(provider_settings_router, prefix="/api")
app.include_router(proxies_router, prefix="/api")
app.include_router(sms_router, prefix="/api")
app.include_router(sms_pool_router, prefix="/api")
app.include_router(stats_router, prefix="/api")
app.include_router(tasks_router, prefix="/api")
app.include_router(task_commands_router, prefix="/api")
app.include_router(task_logs_router, prefix="/api")
app.include_router(workbenches_router, prefix="/api")
app.include_router(system_router, prefix="/api")


_static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(_static_dir):
    app.mount("/assets", StaticFiles(directory=os.path.join(_static_dir, "assets")), name="assets")

    @app.api_route(
        "/api/{full_path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        include_in_schema=False,
    )
    def missing_api_route(full_path: str):
        # Never let a missing/stale API route fall through to index.html.  The
        # frontend expects JSON and otherwise reports the misleading
        # ``Unexpected token '<'`` parser error.
        return JSONResponse(
            status_code=404,
            content={
                "detail": f"API route not found: /api/{full_path}",
                "code": "api_route_not_found",
            },
        )

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str):
        return FileResponse(os.path.join(_static_dir, "index.html"))


if __name__ == "__main__":
    import sys
    import uvicorn

    # 当 backend 被自己以 --solver 参数 spawn 时（PyInstaller 打包模式），
    # 不启动 FastAPI 主服务，而是作为 Turnstile Solver 子进程运行
    if len(sys.argv) > 1 and sys.argv[1] == "--solver":
        sys.argv = [sys.argv[0]] + sys.argv[2:]  # 把 --solver 摘掉，让 argparse 看到剩余参数
        from services.turnstile_solver.start import main as solver_main
        solver_main()
        sys.exit(0)

    guard_duplicate_start(["main:app", "--port", "8000"], require_main_app_target=False)
    uvicorn.run(app, host="0.0.0.0", port=8000)

"""FastAPI application entry point."""
from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import audit, runtime
from .algo import algo, engines
from .algo2.engine import group as algo2_group
from .accounts import ACCOUNT_IDS, account_scope
from .algo_store import store as algo_store
from .config import get_settings
from .dhan_client import DhanAPIError, close_dhan_client
from .logsetup import daily_cleanup_loop, setup_logging
from .optionchain import engine
from .orb_study import study as orb_study
from .telegram_notify import notifier
from .routers import (
    account,
    algo as algo_router,
    algo2 as algo2_router,
    audit as audit_router,
    auth,
    intel,
    market,
    orders,
    settings as settings_router,
    trading_accounts,
)

# Configure file logging FIRST so startup is captured. Falls back to console-only
# if the log directory can't be created (e.g. read-only disk).
try:
    setup_logging()
except Exception as _exc:  # pragma: no cover - defensive
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("dhan.app").warning("File logging disabled: %s", _exc)

logger = logging.getLogger("dhan.app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    notifier.start()
    try:
        async with trading_lifespan(app):
            yield
    finally:
        # The worker performs outbound I/O; do not block the event loop while joining.
        import asyncio

        await asyncio.to_thread(notifier.stop)


@asynccontextmanager
async def trading_lifespan(app: FastAPI):
    s = get_settings()
    if not s.is_configured():
        logger.error(
            "DHAN_CLIENT_ID / DHAN_ACCESS_TOKEN are not set. "
            "Create backend/.env (see backend/env.example.txt). "
            "Auth and order endpoints will fail until configured."
        )
    for account_id in ACCOUNT_IDS:
        with account_scope(account_id):
            audit.init_db()
    pruned = audit.prune_old_logs()
    if pruned:
        logger.info("Pruned %d audit row(s) older than %d days", pruned, s.log_retention_days)

    # Algo journal retention: keep the last 7 days of ORB journalling.
    algo_store.prune_journals()

    # Background thread: delete log files older than the retention window daily.
    threading.Thread(target=daily_cleanup_loop, daemon=True, name="log-cleanup").start()
    from .token_watch import token_watch_loop
    token_stop = threading.Event()
    threading.Thread(target=token_watch_loop, args=(token_stop,), daemon=True, name="token-watch").start()
    import asyncio
    from .archive import archive_loop
    archive_task = asyncio.create_task(archive_loop(), name="s3-archive")

    logger.info(
        "SAFETY: dryRun=%s (true=simulate, false=REAL orders) | fastOrders=%s "
        "(true=no PIN, 1-click)",
        runtime.is_dry_run(),
        runtime.is_fast_orders(),
    )
    if s.is_configured():
        if s.app_paper_only:
            for account in ACCOUNT_IDS:
                peers = (engines.items[account], *algo2_group.slots[account])
                for trader in peers:
                    trader.paper_balance_engines = peers
        await engine.start()
        logger.info("Option chain poller started for: %s", s.oc_polled_indices)
        await engines.start()
        logger.info("ORB algo engine ready (arm it from the Algo tab)")
        from .routers.trading_accounts import apply_startup_defaults
        await apply_startup_defaults()
        await algo2_group.start()
        logger.info("Algo 2 engine ready (paper-only=%s)", s.app_paper_only)
    from .morning_check import morning_check_loop
    morning_task = asyncio.create_task(morning_check_loop(), name="morning-check") if s.is_configured() else None
    try:
        yield
    finally:
        token_stop.set()
        archive_task.cancel()
        if morning_task:
            morning_task.cancel()
        await algo2_group.stop()
        await engines.stop()
        await engine.stop()
        await close_dhan_client()
        logger.info("Shutdown complete")


app = FastAPI(title="Dhan Options Dashboard", version="1.0.0", lifespan=lifespan)

settings = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.app_allowed_origins,  # explicit only, never "*"
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-CSRF-Token", "X-Trading-Account"],
)


@app.exception_handler(DhanAPIError)
async def dhan_error_handler(_request, exc: DhanAPIError):
    return JSONResponse(status_code=502, content={"ok": False, "error": exc.to_dict()})


@app.get("/api/health")
async def health():
    return {
        "ok": True,
        **runtime.state(),
        "algo": {"enabled": algo.enabled, "phase": algo.phase},
        "study": orb_study.progress.status,
    }


app.include_router(auth.router)
app.include_router(market.router)
app.include_router(orders.router)
app.include_router(account.router)
app.include_router(audit_router.router)
app.include_router(intel.router)
app.include_router(settings_router.router)
app.include_router(algo_router.router)
app.include_router(algo2_router.router)
app.include_router(trading_accounts.router)


@app.middleware("http")
async def trading_account_context(request, call_next):
    account = request.headers.get("X-Trading-Account", "master")
    if account not in ACCOUNT_IDS:
        return JSONResponse(status_code=400, content={"detail": "Unknown trading account"})
    with account_scope(account):
        return await call_next(request)


@app.middleware("http")
async def access_log(request, call_next):
    """Log every API call to access-*.log (method, path, status, duration)."""
    import time as _t

    start = _t.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logging.getLogger("dhan.access").exception(
            "account=%s %s %s -> unhandled error",
            request.headers.get("X-Trading-Account", "master"),
            request.method, request.url.path,
        )
        raise
    dur_ms = (_t.perf_counter() - start) * 1000
    if request.url.path.startswith("/api"):
        logging.getLogger("dhan.access").info(
            "%s %s -> %d (%.1fms)",
            request.method,
            request.url.path,
            response.status_code,
            dur_ms,
            extra={"telegram_event": "api_error"} if response.status_code >= 500 else {},
        )
    return response


def run() -> None:
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=False,
    )


if __name__ == "__main__":
    run()

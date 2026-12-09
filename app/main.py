import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from app.api.v1.router import api_router
from app.core.config import settings
from app.core.database import init_db
from app.services import scrip_master
from app.services import session_manager as sm
from app.services.mofsl_client import close_http, init_identity

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler(timezone="Asia/Kolkata")


def _bg(coro, name: str) -> None:
    async def runner():
        try:
            await coro
        except Exception:  # noqa: BLE001
            logger.exception("background task %s failed", name)
    asyncio.get_running_loop().create_task(runner())


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await init_identity()
    sm.start_background()
    # Network-heavy work runs in the background so the health check passes fast.
    _bg(sm.restore_sessions(), "restore_sessions")
    _bg(scrip_master.refresh_all(), "scrip_master")

    scheduler.add_job(sm.daily_relogin, "cron", hour=6, minute=10, id="daily_relogin", replace_existing=True)
    scheduler.add_job(scrip_master.refresh_all, "cron", hour=7, minute=30, id="scrip_master", replace_existing=True)
    scheduler.start()
    logger.info("WOI AutoTrader started — live push enabled")
    yield
    scheduler.shutdown(wait=False)
    await sm.stop_background()
    await close_http()


app = FastAPI(
    title="WOI AutoTrader API",
    version="2.0.0",
    description="Multi-account MOFSL trading platform with live push updates",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.get_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1024)

app.include_router(api_router)


@app.get("/health", tags=["health"])
async def health():
    return {
        "status": "ok",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "sessions": len(sm.all_sessions()),
        "feed": sm.feed.status,
    }

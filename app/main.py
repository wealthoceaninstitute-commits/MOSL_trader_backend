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
from app.core.database import AsyncSessionLocal, init_db
from app.models.user import User
from app.services import scrip_master
from app.services import session_manager as sm
from app.services.mofsl_client import close_http, init_identity
from app.services.gtt import engine as gtt_engine
from app.services.hub import hub
from sqlalchemy import func, select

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


async def ensure_admin() -> None:
    """Promote ADMIN_EMAILS to super admin. If the database has users but no
    admin at all (upgrading from v1), the earliest user becomes admin."""
    async with AsyncSessionLocal() as db:
        for email in settings.admin_emails:
            u = (await db.execute(select(User).where(func.lower(User.email) == email))).scalar_one_or_none()
            if u and not u.is_admin:
                u.is_admin = True
                logger.info("promoted %s to admin (ADMIN_EMAILS)", email)
        await db.flush()
        has_admin = (await db.execute(select(func.count()).select_from(User).where(User.is_admin == True))).scalar_one()  # noqa: E712
        if not has_admin:
            first = (await db.execute(select(User).order_by(User.id).limit(1))).scalar_one_or_none()
            if first:
                first.is_admin = True
                logger.warning("no admin found: promoted earliest user %s to admin. Set ADMIN_EMAILS to control this.",
                               first.email)
        await db.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await ensure_admin()
    await init_identity()
    sm.start_background()
    hub.tick_listeners.append(gtt_engine.on_tick)
    await gtt_engine.expire_old()
    await gtt_engine.reload()
    # Network-heavy work runs in the background so the health check passes fast.
    _bg(sm.restore_sessions(), "restore_sessions")
    _bg(scrip_master.refresh_all(), "scrip_master")

    scheduler.add_job(sm.daily_relogin, "cron", hour=6, minute=10, id="daily_relogin", replace_existing=True)
    scheduler.add_job(gtt_engine.expire_old, "cron", hour=0, minute=1, id="gtt_expire", replace_existing=True)
    scheduler.add_job(gtt_engine.reload, "cron", minute=35, id="gtt_reload", replace_existing=True)
    scheduler.add_job(sm.enforce_subscriptions, "cron", minute=5, id="subscriptions", replace_existing=True)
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
        "gtt_active": sum(len(v) for v in gtt_engine.by_key.values()),
        "gtt_scrips": len(gtt_engine.by_key),
    }

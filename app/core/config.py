import json
from typing import List, Union

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    SECRET_KEY: str = "changeme-very-long-random-string"
    DATABASE_URL: str = "sqlite+aiosqlite:////app/data/woi_autotrader.db"
    CORS_ORIGINS: Union[str, List[str]] = '["http://localhost:3000"]'
    ACCESS_TOKEN_EXPIRE_DAYS: int = 7
    ALLOW_REGISTRATION: bool = True

    # ── MOFSL endpoints ──────────────────────────────────────────────
    MOFSL_BASE_URL: str = "https://openapi.motilaloswal.com"
    MOFSL_TRADE_WS_URL: str = "wss://openapi.motilaloswal.com/ws"
    MOFSL_FEED_URL: str = "wss://ws1feed.motilaloswal.com/jwebsocket/jwebsocket"
    MOFSL_SCRIP_MASTER_URL: str = "https://openapi.motilaloswal.com/getscripmastercsv"
    MOFSL_PRODUCT_NAME: str = "WOIAutoTrader"
    MOFSL_PRODUCT_VERSION: str = "2.0.0"
    MOFSL_SOURCE_ID: str = "Desktop"

    # ── Identity headers MOFSL expects. STATIC_IP must be the IP that
    #    is whitelisted with MOFSL (SEBI static-IP rule). If empty we
    #    detect the public IP once at startup (not per request).
    STATIC_IP: str = ""
    LOCAL_IP: str = ""
    MAC_ADDRESS: str = ""

    # ── Live data tuning ────────────────────────────────────────────
    TICK_PUSH_INTERVAL_MS: int = 250      # batch market ticks to the browser
    RECONCILE_SECONDS: int = 60            # safety resync of books while a UI is connected
    FEED_MAX_SCRIPS: int = 200             # MOFSL default broadcast limit
    SCRIP_EXCHANGES: str = "NSE,BSE,NSEFO,BSEFO,MCX,NSECD"

    class Config:
        env_file = ".env"
        extra = "ignore"

    def get_cors_origins(self) -> List[str]:
        origins = self.CORS_ORIGINS
        if isinstance(origins, list):
            return origins
        try:
            parsed = json.loads(origins)
            if isinstance(parsed, list):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
        return [o.strip() for o in origins.split(",") if o.strip()]

    @property
    def scrip_exchanges(self) -> List[str]:
        return [x.strip().upper() for x in self.SCRIP_EXCHANGES.split(",") if x.strip()]


settings = Settings()

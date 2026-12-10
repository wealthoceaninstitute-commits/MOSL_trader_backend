from fastapi import APIRouter

from app.api.v1.endpoints import admin, auth, clients, copy_trading, gtt, market, orders, portfolio, ws

api_router = APIRouter(prefix="/api/v1")

api_router.include_router(auth.router)
api_router.include_router(clients.router)
api_router.include_router(orders.router)
api_router.include_router(portfolio.router)
api_router.include_router(market.router)
api_router.include_router(copy_trading.router)
api_router.include_router(ws.router)
api_router.include_router(admin.router)
api_router.include_router(gtt.router)

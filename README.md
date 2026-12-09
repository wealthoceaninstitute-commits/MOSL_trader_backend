# WOI AutoTrader API (v2)

FastAPI backend for multi-account trading on Motilal Oswal OpenAPI, with live push: the MOFSL market-data feed and order-status WebSocket feed an in-memory hub, which pushes to the browser over `/api/v1/ws`.

## Run

    pip install -r requirements.txt
    uvicorn app.main:app --port 8000

Create the first desk login with `python scripts/create_admin.py`, or register from the web app.

## Environment variables

| Variable | Default | Notes |
|---|---|---|
| `STATIC_IP` | auto-detected once | **Set this to your MOFSL-whitelisted static IP.** It is sent as `clientpublicip`. |
| `MOFSL_FEED_URL` | `wss://ws1feed.motilaloswal.com/jwebsocket/jwebsocket` | Market-data push |
| `MOFSL_TRADE_WS_URL` | `wss://openapi.motilaloswal.com/ws` | Order/trade push |
| `SCRIP_EXCHANGES` | `NSE,BSE,NSEFO,BSEFO,MCX,NSECD` | Scrip master, refreshed daily at 07:30 IST |
| `TICK_PUSH_INTERVAL_MS` | `250` | How often price batches go to the browser |
| `RECONCILE_SECONDS` | `60` | Safety resync while the UI is open (3× longer when push is healthy) |
| `ALLOW_REGISTRATION` | `true` | Set to `false` once your logins exist |


## Deploy notes

- Run the backend with **one worker** (the Railway start command already does). Live state is held in memory.
- The database needs no migration. New tables are created at startup and existing tables are untouched.
- Sessions survive restarts. Today's tokens are reused from the database, so no new login or TOTP is needed.

## Test offline

    cd MOSL_trader_backend
    uvicorn devtools.mock_mofsl:app --port 9100     # MOFSL simulator
    # In another shell, set the env vars listed at the top of devtools/mock_mofsl.py, then:
    uvicorn app.main:app --port 8000
    python devtools/e2e_test.py                     # 18 end-to-end checks

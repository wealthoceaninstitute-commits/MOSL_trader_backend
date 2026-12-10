# WOI AutoTrader API (v2)

FastAPI backend for multi-account trading on Motilal Oswal OpenAPI, with live push. The MOFSL market-data feed and order-status WebSocket feed an in-memory hub, which pushes to the browser over `/api/v1/ws`.

## Run

    pip install -r requirements.txt
    uvicorn app.main:app --port 8000

Run with **one worker**, because live state is held in memory. New tables and columns are added automatically at startup, so no manual migration is needed.

## Static IP proxy (per account)

Motilal Oswal only accepts API orders from the static IP registered for each client. In **Accounts**, click the globe icon on a row:

1. Paste the row from your static-IP provider's email; host, port, username and password fill in by themselves. You can also type them.
2. Press **Test**. It shows the exit IP. Register that IP for the client code with Motilal Oswal.
3. Press **Save proxy**. If the account is logged in, it re-logs in through the proxy at once.

With the proxy on, everything for that account goes through it: login, orders, books, the order-status socket and the market feed. The tested IP is also sent as MOFSL's `clientpublicip` header. Proxy passwords are stored on the server and never sent back to the browser. Supported schemes are `https` (TLS to the proxy, as staticip.in uses on port 443) and `http`. Accounts without a proxy connect directly, using `STATIC_IP` for the header.

`PROXY_IP_CHECK_URL` (default `https://api.ipify.org?format=json`) is the IPv4-only service used by **Test**.

## Super admin and SaaS control

- **Who is admin:** anyone listed in `ADMIN_EMAILS` is made admin at startup. If no admin exists at all (for example, upgrading from v1), the earliest-created login becomes admin. On an empty database, the first person to register becomes admin. `python scripts/create_admin.py` also creates an admin.
- **Users screen:** admins get a **Users** screen. From it they can add users (with a generated temporary password), turn access off or on, set the paid-until date, set the plan and account limit, reset passwords, and sign a user out on all devices.
- **Turning a user off:** the user's open tabs close, their API calls are rejected, their MOFSL accounts are logged out, and their copy trading stops. Their 06:10 auto re-login is skipped.
- **Paid-until dates:** when a paid-until date passes, the same block applies automatically within the hour. Admins never expire.
- **Self sign-ups:** these get `TRIAL_DAYS` of access. Set `ALLOW_REGISTRATION=false` to make admins the only way to create users.

| Variable | Default | Notes |
|---|---|---|
| `ADMIN_EMAILS` | empty | Comma-separated emails promoted to admin at startup |
| `TRIAL_DAYS` | `7` | Access for self-registered users (0 = no end date) |
| `SUPPORT_CONTACT` | empty | Shown to blocked or expired users, e.g. `WhatsApp 97413 08822` |
| `ALLOW_REGISTRATION` | `true` | `false` hides "Create a login" |

## Password reset

- Every user can change their password from the sidebar.
- Admins can reset any user's password. The user signs in with the temporary password and must choose a new one.
- Self-service "Forgot password" emails a 30-minute, single-use link. It only works once SMTP is configured. Without SMTP, the login screen tells users to ask the admin.

| Variable | Example | Notes |
|---|---|---|
| `APP_URL` | `https://mosl-trader.vercel.app` | Frontend URL used in reset links |
| `SMTP_HOST` / `SMTP_PORT` | `smtp.gmail.com` / `587` | |
| `SMTP_USER` / `SMTP_PASSWORD` | your Gmail and a Google **app password** | |
| `SMTP_FROM` | `WOI AutoTrader <you@gmail.com>` | Optional |
| `SMTP_SSL` | `false` | `true` for port 465 |

## Trading settings

| Variable | Default | Notes |
|---|---|---|
| `STATIC_IP` | auto-detected once | IP sent as `clientpublicip` for accounts **without** a proxy |
| `MOFSL_FEED_URL` | `wss://ws1feed.motilaloswal.com/jwebsocket/jwebsocket` | Market-data push |
| `MOFSL_TRADE_WS_URL` | `wss://openapi.motilaloswal.com/ws` | Order/trade push |
| `SCRIP_EXCHANGES` | `NSE,BSE,NSEFO,BSEFO,MCX,NSECD` | Scrip master, refreshed daily at 07:30 IST |
| `TICK_PUSH_INTERVAL_MS` | `250` | How often price batches go to the browser |
| `RECONCILE_SECONDS` | `60` | Safety resync while the UI is open (3× longer when push is healthy) |

## Test offline

    uvicorn devtools.mock_mofsl:app --port 9100   # MOFSL simulator; env vars are listed at the top of the file
    uvicorn app.main:app --port 8000
    python devtools/e2e_test.py                   # trading, push, copy trading
    python devtools/admin_test.py                 # admin, subscriptions, passwords (see file header)
    python devtools/proxy_test.py                 # static IP proxy (needs a local auth proxy, see file header)

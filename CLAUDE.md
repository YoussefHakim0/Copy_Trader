# Trade Copier: project memory for Claude

## What this is
A personal trade copier: I place one trade in a dashboard, and it is copied to all my
own The5ers prop-firm accounts, with each account's rules enforced before any order is
sent. Single user (me). Security comes first: this code controls real money.

## Me
Beginner, on Windows 11, PowerShell, VS Code. Explain what and why in plain words,
give complete file contents, exact paths and exact commands, and the expected output.

## Stack and layout
- Backend: Python 3.12, FastAPI, SQLAlchemy 2, Alembic, PostgreSQL 16, Redis (Docker)
- Frontend (later): React + Vite + TypeScript
- backend/app/core: config, crypto (envelope AES-256-GCM), logging_setup (redaction),
  audit, passwords (Argon2id), totp (2FA codes), sessions, rate_limit, db, redis_client
- backend/app/models: users, accounts, account_secrets, audit_log (append-only),
  master_orders (the trade), child_orders (its copy on one account, with its current volume, SL, TP),
  master_actions (modify / partial close / close), child_actions (that action on one account)
- backend/app/api: routes (auth, health, orders), middleware (headers, size limits, errors) and deps (use CurrentUserDep on every route that needs login)
- backend/app/connectors: base (BrokerConnector interface, Decimal only, SL required), simulated
  (pretend broker for tests), mt5 (READ-ONLY so far, one terminal per process), safety
  (ensure_trading_allowed: demo only unless ALLOW_LIVE_TRADING=true; call it before every order).
  A new connector must pass BrokerContract in tests/test_connectors.py
- Tests marked mt5 read from my open MT5 DEMO terminal and only run with MT5_INTEGRATION=1.
  I start them myself
- backend/app/copier: sizing (lots per account; pure maths, always rounds down), risk (rules as
  small functions in DEFAULT_CHECKS, kill switch in Redis), quotes, dispatch (trade -> queued child
  orders), worker (one per account; "sent" is saved BEFORE sending, never resend a "sent" order), status
  (allowed status steps), steps (the database work), recovery (settles "unknown" orders: ask the broker
  by client_order_id first; resend only if it surely never got the order, always with the same id)
- Actions on open trades: actions (one click -> queued child actions, same queue as orders),
  action_steps (the plan is saved BEFORE sending; after a lost answer compare it with the real
  position, never close twice). The kill switch never blocks closing or moving the SL. A close
  waits for an order that is still on its way; a modify skips it ("not filled yet")
- find_by_client_order_id in a connector may return None only if the broker is sure, otherwise raise
- alembic check doesn't see changed CHECK rules (e.g. a new enum value): write those migrations by hand
- Run the workers: python -m app.cli.run_workers (simulated broker only, refuses APP_ENV=prod)
- backend/app/services, backend/app/cli, backend/migrations, backend/tests
- deploy/docker-compose.dev.yml: local Postgres + Redis on 127.0.0.1 only

## Where commands run
- From trade-copier/backend with .venv active: pytest, ruff, alembic, uvicorn, python -m ...
- From trade-copier: git, docker compose
- Start DB: docker compose -f deploy/docker-compose.dev.yml --env-file backend/.env up -d

## Rules
- Never read, print, edit or commit backend/.env, keys or passwords. Never put secrets in code or logs.
- I type all passwords myself (e.g. python -m app.cli.create_user). Never ask me for one in chat.
- Every step: write code + tests, run ruff check . and pytest (all must pass, run pytest normally,
  not in parallel), run alembic check if models changed, then commit and push with a clear message.
- Safe defaults: accounts start disabled; risk checks block, never warn-only.
- Respect The5ers rules: SL on every order, no hedging across accounts, no Bootcamp-to-
  Bootcamp copying, news blackout for High Stakes, $500K copy cap. Never copy other people.
- Sensitive routes (credentials, risk limits, enabling accounts, kill switch off, password change)
  must use require_recent_2fa.
- Ask before deleting anything, changing the database schema, or touching git history.

## Plan (49 steps), progress
Phase 1 complete (steps 1-15), see SECURITY.md for the checklist.
Done: 1-15 (setup, config, Docker, encryption, log redaction, models, migrations,
audit log, Argon2id passwords + single-user CLI, TOTP 2FA + setup CLI,
login API with Redis sessions, lockout, IP rate limit, CSRF header,
2FA re-confirm + password change, security suite + GitHub CI),
16 (MT5 chosen, connection check), 17 (connector interface + simulated broker),
18 (read-only MT5 connector), 24 (sizing), 25 (order models),
26 (fan-out, queue, workers), 27 (duplicate-safe retries),
28 (modify, partial close and close on every account). 619 tests passing.
Sizing rule: each account uses its own setting; one on the master order replaces it for that trade.
Broker connector: MT5, demo first. Step 19 (orders on demo) comes next there, then 20-22.
Next: rest of 23 and 29-34 copier + risk engine + kill switch, 35-42 dashboard + alerts,
43-49 deployment and careful go-live.

## Platform
MT5. Official MetaTrader5 Python package, Windows only, one terminal + one worker
process per account. Development uses a MetaQuotes-Demo account only (account
currency EUR). Never use a funded/live account until step 49.
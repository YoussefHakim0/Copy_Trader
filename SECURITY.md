# Security checklist

Personal project, one user. This code will control real money, so security comes first.

## Protected now (Phase 1)

**Login**
- [x] Password (Argon2id) and 2FA code are both required, and each code works only once
- [x] Same answer for every failed login; 5 failures lock the user for 15 minutes
- [x] Limit of 10 attempts per 15 minutes for each IP address
- [x] Sensitive actions need a 2FA code from the last 5 minutes
- [x] Sessions live in Redis, end after 30 minutes idle or 12 hours, and end on password change
- [x] Session cookie: HttpOnly, SameSite=Strict, Secure

**Web**
- [x] Every route needs a session, except the health checks and the login (tested automatically)
- [x] Every changing request needs the `X-Requested-With: copier` header
- [x] Security headers on every answer; no access for other websites (no CORS)
- [x] Size limits: 64 KB per request, 2,048 characters per address
- [x] Errors never show internal details

**Data**
- [x] Broker and 2FA secrets are encrypted (AES-256-GCM); the master key is never in the database
- [x] Passwords, codes, tokens and cookies are masked in logs
- [x] The audit log can't be changed or deleted through the app
- [x] `backend/.env` is never committed

**Automatic checks**
- [x] Ruff, all tests and pip-audit run on GitHub for every push

## Still to do (Phase 5, before real money)

- [ ] HTTPS with Caddy, `APP_ENV=prod`, only port 443 open
- [ ] uvicorn: set `--forwarded-allow-ips` to Caddy's address only. Too narrow and all visitors
      share one IP limit; too wide and anyone can fake their IP address
- [ ] Separate database roles: the app must not own its tables, because an owner can switch off
      the audit log protection
- [ ] Master key in Vault or a cloud KMS instead of `.env`, and a tested key rotation
- [ ] Encrypted backups, with a tested restore. Keep the master key separate from them
- [ ] A recovery plan for a lost phone (2FA)
- [ ] Install the exact versions from `requirements.lock` on the server
- [ ] Alerts for lockouts and failed logins

## In an emergency

- Locked out by someone else's attempts: on the server, run `python -m app.cli.unlock_user`
- A secret may have leaked: change it at the source first (broker, database), then in `.env`.
  Changing `SESSION_SECRET` logs out every session. Do not just replace `MASTER_KEY`: the stored
  secrets could no longer be decrypted

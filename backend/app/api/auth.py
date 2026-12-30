"""Login, logout and "who am I"."""

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, SecretStr

from app.api.deps import (
    SESSION_COOKIE,
    ClientIpDep,
    CurrentUserDep,
    DbDep,
    KeyRingDep,
    RedisDep,
    SessionFactoryDep,
    SettingsDep,
)
from app.core.audit import record, record_independent
from app.core.rate_limit import count_attempt
from app.core.sessions import create_session, delete_session
from app.models import AuditResult
from app.services.auth import LoginDenied, log_in

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    # No length rules here: a badly formed value must get the same 401 as a wrong one
    email: str
    password: SecretStr
    totp_code: SecretStr


class UserResponse(BaseModel):
    email: str


@router.post("/login")
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: DbDep,
    session_factory: SessionFactoryDep,
    redis: RedisDep,
    ring: KeyRingDep,
    settings: SettingsDep,
    ip: ClientIpDep,
) -> UserResponse:
    def audit_denied(reason: str, user_id: int | None = None) -> None:
        # The typed email is left out: people sometimes type their password there
        record_independent(
            session_factory,
            actor="anonymous",
            action="auth.login",
            result=AuditResult.DENIED,
            target=None if user_id is None else f"user:{user_id}",
            ip=ip,
            details={"reason": reason},
        )

    limit = count_attempt(
        redis,
        f"login-attempts:{ip or 'unknown'}",
        settings.login_ip_max_attempts,
        settings.login_ip_window_minutes * 60,
    )
    if limit.exceeded:
        if limit.just_exceeded:  # once per window, so an attacker can't flood the audit log
            audit_denied("rate_limited")
        raise HTTPException(
            status_code=429,
            detail="too many login attempts, try again later",
            headers={"Retry-After": str(limit.retry_after)},
        )

    try:
        user = log_in(
            db,
            email=body.email,
            password=body.password.get_secret_value(),
            code=body.totp_code.get_secret_value(),
            ip=ip,
            ring=ring,
            settings=settings,
        )
    except LoginDenied as denied:
        audit_denied(denied.reason, denied.user_id)
        raise HTTPException(status_code=401, detail="invalid login") from None

    if old_token := request.cookies.get(SESSION_COOKIE):
        delete_session(redis, old_token)  # this browser gets a new session instead
    response.set_cookie(
        SESSION_COOKIE,
        create_session(redis, user.id, settings.session_idle_minutes * 60),
        httponly=True,  # JavaScript can't read it
        secure=settings.cookie_secure,  # only sent over HTTPS
        samesite="strict",  # not sent when another website makes the request
        path="/",
    )
    return UserResponse(email=user.email)


@router.post("/logout", status_code=204)
def logout(
    request: Request,
    response: Response,
    db: DbDep,
    redis: RedisDep,
    settings: SettingsDep,
    ip: ClientIpDep,
) -> None:
    token = request.cookies.get(SESSION_COOKIE)
    user_id = delete_session(redis, token) if token else None
    if user_id is not None:
        name = f"user:{user_id}"
        record(db, actor=name, action="auth.logout", target=name, ip=ip)
        db.commit()
    response.delete_cookie(
        SESSION_COOKIE, path="/", secure=settings.cookie_secure, httponly=True, samesite="strict"
    )


@router.get("/me")
def me(user: CurrentUserDep) -> UserResponse:
    return UserResponse(email=user.email)

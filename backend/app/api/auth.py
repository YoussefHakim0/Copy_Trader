"""Login, logout, "who am I", 2FA confirmation and password change."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, SecretStr

from app.api.deps import (
    SESSION_COOKIE,
    AttemptGuardDep,
    ClientIpDep,
    CurrentLogin,
    CurrentLoginDep,
    CurrentUserDep,
    DbDep,
    KeyRingDep,
    RedisDep,
    SettingsDep,
    require_recent_2fa,
)
from app.core.audit import record
from app.core.config import Settings
from app.core.passwords import WeakPasswordError
from app.core.sessions import (
    create_session,
    credential_tag,
    delete_session,
    mark_2fa_confirmed,
    renew_session,
)
from app.services.auth import LoginDenied, change_password, confirm_2fa, log_in

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    # No length rules here: a badly formed value must get the same 401 as a wrong one
    email: str
    password: SecretStr
    totp_code: SecretStr


class UserResponse(BaseModel):
    email: str


class ConfirmRequest(BaseModel):
    totp_code: SecretStr


class ChangePasswordRequest(BaseModel):
    current_password: SecretStr
    new_password: SecretStr


def _set_session_cookie(response: Response, token: str, settings: Settings) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,  # JavaScript can't read it
        secure=settings.cookie_secure,  # only sent over HTTPS
        samesite="strict",  # not sent when another website makes the request
        path="/",
    )


@router.post("/login")
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: DbDep,
    redis: RedisDep,
    ring: KeyRingDep,
    settings: SettingsDep,
    ip: ClientIpDep,
    guard: AttemptGuardDep,
) -> UserResponse:
    guard.count("auth.login", actor="anonymous")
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
        # The typed email is not logged: people sometimes type their password there
        guard.denied("auth.login", denied.reason, actor="anonymous", user_id=denied.user_id)
        raise HTTPException(status_code=401, detail="invalid login") from None

    if old_token := request.cookies.get(SESSION_COOKIE):
        delete_session(redis, old_token)  # this browser gets a new session instead
    token = create_session(
        redis, user.id, credential_tag(user.password_hash), settings.session_idle_minutes * 60
    )
    _set_session_cookie(response, token, settings)
    return UserResponse(email=user.email)


@router.post("/confirm-2fa", status_code=204)
def confirm_2fa_code(
    body: ConfirmRequest,
    login: CurrentLoginDep,
    db: DbDep,
    redis: RedisDep,
    ring: KeyRingDep,
    settings: SettingsDep,
    ip: ClientIpDep,
    guard: AttemptGuardDep,
) -> None:
    """Type a fresh 2FA code to unlock sensitive actions for a few minutes."""
    user_id = login.session.user_id
    actor = f"user:{user_id}"
    guard.count("auth.2fa_confirm", actor=actor)
    try:
        confirm_2fa(
            db,
            user_id,
            code=body.totp_code.get_secret_value(),
            ip=ip,
            ring=ring,
            settings=settings,
        )
    except LoginDenied as denied:
        guard.denied("auth.2fa_confirm", denied.reason, actor=actor, user_id=user_id)
        # Not 401: the dashboard would think the session is over
        raise HTTPException(status_code=400, detail="invalid code") from None
    guard.uncount()
    mark_2fa_confirmed(redis, login.token, login.session)


@router.post("/change-password", status_code=204)
def change_own_password(
    body: ChangePasswordRequest,
    login: Annotated[CurrentLogin, Depends(require_recent_2fa())],
    response: Response,
    db: DbDep,
    redis: RedisDep,
    settings: SettingsDep,
    ip: ClientIpDep,
    guard: AttemptGuardDep,
) -> None:
    """Change the password. All other sessions end; this browser gets a new token."""
    user_id = login.session.user_id
    actor = f"user:{user_id}"
    guard.count("auth.password_change", actor=actor)
    try:
        user = change_password(
            db,
            user_id,
            current=body.current_password.get_secret_value(),
            new=body.new_password.get_secret_value(),
            ip=ip,
            settings=settings,
        )
    except LoginDenied as denied:
        guard.denied("auth.password_change", denied.reason, actor=actor, user_id=user_id)
        raise HTTPException(status_code=400, detail="wrong current password") from None
    except WeakPasswordError as weak:
        guard.uncount()  # the current password was correct
        guard.denied("auth.password_change", "weak_password", actor=actor, user_id=user_id)
        raise HTTPException(status_code=400, detail=str(weak)) from None
    guard.uncount()
    token = renew_session(
        redis,
        login.token,
        login.session,
        credential_tag(user.password_hash),
        settings.session_idle_minutes * 60,
    )
    _set_session_cookie(response, token, settings)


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

"""Phase 1 security suite: rules that every current and future route must follow."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api.deps import SESSION_COOKIE
from app.api.middleware import MAX_BODY_BYTES
from app.core import db as core_db
from app.main import CHANGING_METHODS, app, create_app
from app.models import AuditLog
from tests.helpers import (
    CSRF,
    GOOD,
    NEW,
    change,
    confirm,
    forget_used_codes,
    good_code,
    login,
    make_settings,
    wrong_code,
)

REPO = Path(__file__).resolve().parents[2]
PUBLIC = {("GET", "/health"), ("GET", "/health/ready"), ("POST", "/auth/login")}
PROD_APP = create_app(make_settings(app_env="prod", cookie_secure=True))


CONTEXTS = list(iter_route_contexts(PROD_APP.routes))


def all_routes() -> list[tuple[str, str]]:
    """Every method and path of the production app, found automatically."""
    return sorted(
        (method, re.sub(r"{[^}]*}", "1", route.path))
        for route in CONTEXTS
        for method in route.methods or ()
    )


ROUTES = all_routes()


@pytest.fixture
def prod(client, settings):
    """A browser talking to the production version of the app, with the test database."""
    PROD_APP.dependency_overrides = dict(app.dependency_overrides)
    yield TestClient(PROD_APP, headers=CSRF, client=("203.0.113.7", 50000))
    PROD_APP.dependency_overrides = {}


# --- every route ---


def test_routes_are_really_found():
    """If this fails, the two tests below might be checking nothing."""
    assert PUBLIC | {("GET", "/auth/me"), ("POST", "/auth/change-password")} <= set(ROUTES)
    # A route without methods (e.g. a WebSocket) needs its own security tests first
    assert [r.path for r in CONTEXTS if not r.methods] == []


@pytest.mark.parametrize(("method", "path"), [r for r in ROUTES if r not in PUBLIC])
def test_route_needs_a_session(prod, method, path):
    assert prod.request(method, path).status_code == 401


@pytest.mark.parametrize(("method", "path"), [r for r in ROUTES if r[0] in CHANGING_METHODS])
def test_changing_route_needs_the_csrf_header(prod, method, path):
    del prod.headers["X-Requested-With"]
    response = prod.request(method, path)
    assert response.status_code == 403
    assert response.json() == {"detail": "missing X-Requested-With header"}


# --- headers ---


def assert_security_headers(response):
    headers = response.headers
    assert "default-src 'self'" in headers["content-security-policy"]
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "no-referrer"
    for feature in ("camera=()", "microphone=()", "geolocation=()"):
        assert feature in headers["permissions-policy"]


def test_security_headers_on_every_kind_of_answer(client):
    answers = {
        200: client.get("/health"),
        401: client.get("/auth/me"),
        403: client.post("/auth/login", headers={"X-Requested-With": "no"}),
        404: client.get("/does-not-exist"),
        413: client.post("/auth/login", content=b"x" * (MAX_BODY_BYTES + 1)),
        414: client.get("/" + "a" * 3000),
        422: client.post("/auth/login", json={}),
    }
    for status, response in answers.items():
        assert response.status_code == status
        assert_security_headers(response)


def test_hsts_only_in_prod(client, prod):
    assert "strict-transport-security" not in client.get("/health").headers
    assert "max-age=31536000" in prod.get("/health").headers["strict-transport-security"]


def test_auth_answers_are_never_cached(client, secret):
    assert client.get("/auth/me").headers["cache-control"] == "no-store"
    assert login(client, good_code(secret)).headers["cache-control"] == "no-store"
    assert "cache-control" not in client.get("/health").headers


def test_other_websites_get_no_cors_access(client):
    origin = {"Origin": "https://evil.example"}
    preflight = origin | {"Access-Control-Request-Method": "POST"}
    for response in (
        client.get("/health", headers=origin),
        client.options("/auth/login", headers=preflight),
    ):
        assert not [h for h in response.headers if h.startswith("access-control-")]


# --- size limits ---


def test_large_body_is_refused(client):
    response = client.post("/auth/login", content=b"x" * (MAX_BODY_BYTES + 1))
    assert (response.status_code, response.json()) == (413, {"detail": "request too large"})


def test_large_body_without_announced_size_is_refused(client):
    def chunks():
        for _ in range(70):
            yield b"x" * 1024

    response = client.post("/auth/login", content=chunks())
    assert "content-length" not in response.request.headers
    assert response.status_code == 413


def test_body_of_exactly_the_limit_is_read(client):
    assert client.post("/auth/login", content=b"x" * MAX_BODY_BYTES).status_code == 422


# --- errors ---


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_errors_reveal_nothing_but_are_logged(env, caplog):
    broken = create_app(make_settings(app_env=env, cookie_secure=True))

    @broken.get("/broken")
    def fail():
        raise RuntimeError("internal detail 12345")

    response = TestClient(broken).get("/broken")
    assert (response.status_code, response.json()) == (500, {"detail": "internal error"})
    assert_security_headers(response)
    assert "Traceback" in caplog.text
    assert "internal detail 12345" in caplog.text


def test_api_docs_are_off_in_prod(prod):
    assert prod.get("/docs").status_code == 404
    assert prod.get("/openapi.json").status_code == 404


def test_database_errors_hide_stored_values(monkeypatch):
    monkeypatch.setattr(core_db, "get_settings", make_settings)
    engine = core_db.get_engine.__wrapped__()
    assert engine.hide_parameters
    engine.dispose()


# --- nothing secret in logs or audit log ---


def test_full_flow_leaks_no_secrets(client, db, secret, settings, caplog):
    caplog.set_level("DEBUG")
    codes, tokens = [wrong_code(secret)], []

    login(client, codes[0])
    codes.append(good_code(secret))
    assert login(client, codes[-1]).status_code == 200
    tokens.append(client.cookies[SESSION_COOKIE])

    forget_used_codes(db)
    codes.append(good_code(secret))
    assert confirm(client, codes[-1]).status_code == 204
    assert change(client).status_code == 204
    tokens.append(client.cookies[SESSION_COOKIE])
    assert client.post("/auth/logout").status_code == 204

    entries = db.scalars(select(AuditLog)).all()
    assert {"auth.login", "auth.2fa_confirm", "auth.password_change"} <= {
        e.action for e in entries
    }
    text = caplog.text + " ".join(f"{e.actor} {e.target} {e.details}" for e in entries)
    master_key = settings.master_key.get_secret_value()
    session_secret = settings.session_secret.get_secret_value()
    for value in (GOOD, NEW, secret, master_key, session_secret, *codes, *tokens):
        assert value not in text


# --- .env stays out of git ---


def git(*args):
    executable = shutil.which("git")
    if executable is None or not (REPO / ".git").exists():
        pytest.skip("not a git checkout")
    result = subprocess.run(  # noqa: S603
        [executable, *args], cwd=REPO, capture_output=True, text=True, check=True
    )
    return result.stdout.splitlines()


def test_env_file_is_not_tracked_by_git():
    tracked = git("ls-files")
    assert "backend/app/main.py" in tracked  # git really answered
    names = [Path(f).name for f in tracked]
    assert [n for n in names if n.endswith(".env") or n.startswith(".env.")] == [".env.example"]


def test_gitignore_contains_env():
    assert ".env" in (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()

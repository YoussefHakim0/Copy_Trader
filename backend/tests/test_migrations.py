"""Tests against the real PostgreSQL from Docker. Skipped if it isn't running."""

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError


def _engine_or_none():
    try:
        from app.core.config import get_settings

        engine = create_engine(
            get_settings().database_url.get_secret_value(),
            connect_args={"connect_timeout": 2},
        )
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return engine
    except Exception:
        return None


ENGINE = _engine_or_none()
pytestmark = pytest.mark.skipif(ENGINE is None, reason="PostgreSQL is not running")


def test_all_tables_exist():
    tables = set(inspect(ENGINE).get_table_names())
    assert {"users", "accounts", "account_secrets", "audit_log", "alembic_version"} <= tables


def test_models_and_database_match():
    from alembic import command
    from alembic.config import Config

    command.check(Config("alembic.ini"))  # raises if a migration is missing


def test_database_itself_rejects_negative_account_size():
    with ENGINE.connect() as conn:
        trans = conn.begin()
        with pytest.raises(IntegrityError):
            conn.execute(
                text(
                    "INSERT INTO accounts (label, platform, program, size_usd, broker_login, "
                    "sizing_mode, sizing_value, daily_loss_limit_pct, max_loss_limit_pct) "
                    "VALUES ('test', 'mt5', 'bootcamp', -5, '1', 'fixed', 1, 5, 10)"
                )
            )
        trans.rollback()


def test_database_itself_rejects_unknown_platform():
    with ENGINE.connect() as conn:
        trans = conn.begin()
        with pytest.raises(IntegrityError):
            conn.execute(
                text(
                    "INSERT INTO accounts (label, platform, program, size_usd, broker_login, "
                    "sizing_mode, sizing_value, daily_loss_limit_pct, max_loss_limit_pct) "
                    "VALUES ('test', 'mt4', 'bootcamp', 1000, '1', 'fixed', 1, 5, 10)"
                )
            )
        trans.rollback()

@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE audit_log SET actor = 'attacker'",
        "DELETE FROM audit_log",
        "TRUNCATE audit_log",
    ],
)
def test_database_blocks_changes_to_audit_log(sql):
    from sqlalchemy.exc import DBAPIError

    with ENGINE.connect() as conn:
        trans = conn.begin()
        conn.execute(
            text(
                "INSERT INTO audit_log (actor, action, result, details) "
                "VALUES ('test', 'test.write', 'ok', '{}')"
            )
        )
        with pytest.raises(DBAPIError) as err:
            conn.execute(text(sql))
        assert "append-only" in str(err.value)
        trans.rollback()


def _check_rules(engine) -> dict[tuple[str, str], str]:
    query = text(
        "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint"
        " WHERE contype = 'c' AND connamespace = current_schema()::regnamespace"
    )
    with engine.connect() as conn:
        return {(table, name): rule for table, name, rule in conn.execute(query)}


def test_check_rules_match_the_models(pg_engine):
    """alembic check doesn't compare these, e.g. the list of allowed statuses."""
    expected = _check_rules(pg_engine)  # freshly made from the models
    assert len(expected) > 20
    assert _check_rules(ENGINE) == expected

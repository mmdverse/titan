import pytest
from pydantic import ValidationError

from titan.core.config import Settings


def test_signal_only_invariant_cannot_be_disabled() -> None:
    with pytest.raises(ValidationError, match="signal-only"):
        Settings(environment="test", trading_enabled=True)


def test_production_requires_postgres_and_nondefault_admin_key(monkeypatch) -> None:
    monkeypatch.delenv("TITAN_DATABASE_URL", raising=False)
    monkeypatch.delenv("TITAN_ADMIN_API_KEY", raising=False)
    with pytest.raises(ValidationError, match="PostgreSQL"):
        Settings(environment="production", admin_api_key="a-secure-production-key")
    with pytest.raises(ValidationError, match="ADMIN_API_KEY"):
        Settings(
            environment="production",
            database_url="postgresql+asyncpg://u:p@localhost/titan",
            admin_api_key="change-me-for-any-shared-environment",
        )


def test_telegram_ids_accept_comma_separated_values() -> None:
    settings = Settings(environment="test", telegram_chat_ids="123, 456")
    assert settings.telegram_chat_ids == [123, 456]

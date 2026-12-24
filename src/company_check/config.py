"""Application settings, read from environment variables and `.env`."""

from typing import Annotated

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from company_check.logs import LogFormat


class LogSettings(BaseSettings):
    """What is needed first, to log that the other settings are wrong."""

    # Errors must not echo input: the values are still unmasked strings when validation fails.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    log_format: LogFormat = "text"


class Settings(LogSettings):
    telegram_bot_token: SecretStr

    # No profile means the default AWS credential chain, such as a server role.
    aws_profile: str | None = None
    aws_region: str = "eu-central-1"
    claude_model: str = "eu.anthropic.claude-sonnet-5-5"

    postgres_host: str = "127.0.0.1"
    postgres_port: int = 5434
    postgres_user: str = "company_check"
    postgres_db: str = "company_check"
    postgres_password: SecretStr

    # The Telegram users who may use the bot, comma-separated in the environment. Empty means nobody.
    allowed_user_ids: Annotated[frozenset[int], NoDecode] = frozenset()

    daily_reports_total: int = 200
    cache_hours: int = 24

    @field_validator("allowed_user_ids", mode="before")
    @classmethod
    def _split_ids(cls, value: object) -> object:
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

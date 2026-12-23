"""Application settings, read from environment variables and `.env`."""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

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

    langsmith_tracing: bool = False

    daily_reports_per_user: int = 10
    daily_reports_total: int = 200
    watches_per_user: int = 5
    cache_hours: int = 24

import re
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from company_check.config import Settings


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    """Keep the developer's shell variables out of these tests."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def build(**values):
    # _env_file=None: tests never read the real .env.
    return Settings(
        _env_file=None, **{"telegram_bot_token": "test-token", "postgres_password": "test-password"} | values
    )


def test_defaults():
    settings = build()

    assert settings.aws_profile is None
    assert settings.aws_region == "eu-central-1"
    assert settings.claude_model == "eu.anthropic.claude-sonnet-5-5"
    assert (settings.postgres_host, settings.postgres_port) == ("127.0.0.1", 5434)
    assert (settings.postgres_user, settings.postgres_db) == ("company_check", "company_check")
    assert settings.allowed_user_ids == frozenset()
    assert settings.daily_reports_total == 200
    assert settings.cache_hours == 24
    assert settings.log_format == "text"


def test_the_example_file_lists_every_setting():
    example = (Path(__file__).parents[1] / ".env.example").read_text()

    names = set(re.findall(r"^(?:# )?([A-Z_]+)=", example, re.MULTILINE))

    assert names == {name.upper() for name in Settings.model_fields}


def test_secrets_are_masked():
    settings = build()

    assert isinstance(settings.telegram_bot_token, SecretStr)
    assert isinstance(settings.postgres_password, SecretStr)
    assert "test-token" not in repr(settings)
    assert "test-password" not in repr(settings)


def test_reads_variables_from_an_env_file(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TELEGRAM_BOT_TOKEN=file-token\nPOSTGRES_PASSWORD=file-password\nPOSTGRES_PORT=6000\n"
        "AWS_PROFILE=someone\nALLOWED_USER_IDS=11,22\nUNRELATED=ignored\n"
    )

    settings = Settings(_env_file=env_file)

    assert settings.telegram_bot_token.get_secret_value() == "file-token"
    assert settings.postgres_port == 6000
    assert settings.aws_profile == "someone"
    assert settings.allowed_user_ids == {11, 22}


@pytest.mark.parametrize(("text", "ids"), [("", set()), ("11", {11}), (" 11, 22,\n", {11, 22})])
def test_allowed_user_ids_are_read_from_a_comma_separated_list(monkeypatch, text, ids):
    monkeypatch.setenv("ALLOWED_USER_IDS", text)

    assert build().allowed_user_ids == ids


@pytest.mark.parametrize("text", ["11;22", "@someone", "11,x"])
def test_allowed_user_ids_that_are_not_numbers_are_refused(monkeypatch, text):
    monkeypatch.setenv("ALLOWED_USER_IDS", text)

    with pytest.raises(ValidationError):
        build()


def test_secrets_are_required():
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_validation_errors_do_not_show_env_file_values(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("POSTGRES_PASSWORD=fake-password\nOTHER_KEY=fake-other\n")

    with pytest.raises(ValidationError) as error:
        Settings(_env_file=env_file)

    assert "telegram_bot_token" in str(error.value)
    assert "fake-password" not in str(error.value)
    assert "fake-other" not in str(error.value)


def test_a_leftover_langsmith_setting_is_ignored(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("TELEGRAM_BOT_TOKEN=t\nPOSTGRES_PASSWORD=p\nLANGSMITH_TRACING=true\n")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")

    assert not hasattr(Settings(_env_file=env_file), "langsmith_tracing")

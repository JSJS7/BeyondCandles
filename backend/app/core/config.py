from pathlib import Path

from pydantic import ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[3]
ENV_FILE = PROJECT_ROOT / ".env"


class MissingSettingsError(ValueError):
    """Required settings are absent, as in a fresh clone without .env (N182).

    A ValueError, so the data pipeline reports it as one line instead of a stack trace.
    """


class Settings(BaseSettings):
    postgres_db: str
    postgres_user: str
    postgres_password: str
    postgres_host: str = "127.0.0.1"
    postgres_port: int = 5432
    sec_user_agent: str | None = None

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )


def load_settings(env_file=ENV_FILE):
    """The settings from the environment and .env, or one readable error naming what is missing."""
    try:
        # Required values are supplied by BaseSettings from the environment and .env.
        return Settings(_env_file=env_file)  # pyright: ignore[reportCallIssue]
    except ValidationError as error:
        missing = []
        for problem in error.errors():
            missing.append(str(problem["loc"][0]).upper())
        raise MissingSettingsError(
            f"Missing settings: {', '.join(missing)}. Copy .env.example to .env and set them "
            "(README, Run locally)."
        ) from None


settings = load_settings()

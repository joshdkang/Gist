import re
from pathlib import Path
from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    database_url: str
    anthropic_api_key: SecretStr
    # The Supabase project URL, such as https://abcdefgh.supabase.co. If it isn't set, it is taken
    # from a direct database URL (db.<project>.supabase.co). Set it when DATABASE_URL points at the
    # connection pooler, whose host doesn't contain the project.
    supabase_url: str | None = None
    # Only create_user.py needs these, to create test users and sign in as them. The service role key
    # bypasses all security, so keep it in .env only: never in the frontend, never committed.
    supabase_service_role_key: SecretStr | None = None
    supabase_anon_key: SecretStr | None = None

    # Voyage AI, for review embeddings (embeddings.py). Without the key, meaning search and the
    # embed step are off; everything else works. The model's vectors must have EMBEDDING_DIMENSIONS.
    voyage_api_key: SecretStr | None = None
    embedding_model: str = "voyage-4-lite"

    # Browser origins allowed to call the API (the Next.js frontend). In .env, a JSON list:
    # CORS_ORIGINS=["https://gist.example.com"]
    cors_origins: list[str] = ["http://localhost:3000"]

    # Limits that keep each user's analysis cost bounded (see "Cost controls" in CLAUDE.md).
    max_upload_bytes: int = 5 * 1024 * 1024
    max_upload_rows: int = 5000
    max_entities_per_user: int = 20
    max_runs_per_user_per_day: int = 20
    # Reviews of one entity waiting for analysis (no tags yet). Uploads made while a run waits all
    # join that run without counting against the daily limit, so without this one run could take
    # any number of reviews. An upload that would go over it is refused before anything is
    # inserted, and the worker classifies at most this many in a run as a safety net.
    max_reviews_waiting: int = 5000

    # The chat assistant (chat.py). Chat about the public samples costs money too, so besides each
    # user's daily questions there is a ceiling on the day's spend across everyone (UTC days).
    chat_model: str = "claude-sonnet-5-5"
    chat_questions_per_user_per_day: int = 10
    chat_daily_spend_ceiling_usd: float = 5.0
    # The answer check (verify_answer.py, answer_checks.py): the draft is held, checked against its
    # sources and corrected before it is shown. Off, the answer streams as it is written.
    chat_verify: bool = True
    chat_verify_model: str = "claude-haiku-5-5"
    chat_verify_timeout_seconds: float = 30.0

    model_config = SettingsConfigDict(
        env_file=Path(__file__).parent / "../.env",
        env_file_encoding="utf-8",
    )

    @model_validator(mode="after")
    def fill_supabase_url(self):
        if self.supabase_url is None:
            match = re.search(r"@db\.([a-z0-9]+)\.supabase\.co", self.database_url)
            if match:
                self.supabase_url = f"https://{match.group(1)}.supabase.co"
        return self

settings = Settings()

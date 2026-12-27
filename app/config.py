"""Environment-backed settings. One place, no hidden defaults in business code."""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    env: str = "development"
    database_url: str = "sqlite:///./raseed.db"
    public_base_url: str = "http://127.0.0.1:8000"

    tms_base_url: str = "https://d2fx6o52qv8n2b.cloudfront.net"
    tms_api_key: str = ""
    tms_rate_limit_rpm: int = 27
    tms_timeout_seconds: float = 15.0
    tms_max_retries: int = 3

    eval_enabled: bool = False
    include_eval_in_console: bool = True

    session_secret: str = "dev-session-secret-not-for-production"
    encryption_key: str = "dev-encryption-secret-not-for-production"
    ops_username: str = "desk"
    ops_password: str = "raseed-demo"
    demo_username: str = "judge"
    demo_password: str = "raseed-readonly"
    cron_secret: str = "dev-cron-secret"
    cookie_secure: bool = False

    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    llm_input_usd_per_m: float = 0.30
    llm_output_usd_per_m: float = 2.50
    usd_inr: float = 90.0

    reminder_after_minutes: int = 30
    handoff_after_minutes: int = 60
    rto_cost_inr: float = 175.0
    ops_cost_per_contact_inr: float = 1.0
    pilot_baseline_rto_rate: float = 0.31
    pilot_target_rto_rate: float = 0.24
    pilot_holdout_rate: float = 0.25
    poll_max_new: int = 8
    poll_since: str = ""  # go-live time: the schedule opens failures after this, the desk keeps the backlog
    enable_break_switch: bool = True
    enable_sandbox_tools: bool = True

    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""

    def check_production(self) -> None:
        """Refuse to start in production with the example secrets from this public repo."""
        if not self.is_production:
            return
        weak = [
            name
            for name in ("session_secret", "encryption_key", "ops_password", "cron_secret")
            if len(getattr(self, name)) < 12 or getattr(self, name).startswith(("dev-", "change-me", "raseed-demo"))
        ]
        if weak:
            raise RuntimeError("Set strong values before running in production: " + ", ".join(w.upper() for w in weak))

    @property
    def is_production(self) -> bool:
        return self.env.lower() in {"production", "prod"}

    @property
    def sqlalchemy_url(self) -> str:
        """Neon and Vercel hand out postgres:// URLs. Name the driver so SQLAlchemy never has to guess."""
        for prefix in ("postgres://", "postgresql://"):
            if self.database_url.startswith(prefix):
                return "postgresql+psycopg2://" + self.database_url[len(prefix):]
        return self.database_url

    @property
    def database_backend(self) -> str:
        return "postgresql" if self.database_url.startswith("postgres") else "sqlite"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()

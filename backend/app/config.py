from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Runtime assignment (tests, monkeypatch) is coerced and checked too,
        # so a plain string still becomes a SecretStr and a bad enum fails.
        validate_assignment=True,
    )

    # Secrets are SecretStr so they never appear in a repr, log line or
    # traceback. Read them with .get_secret_value() at the point of use.
    razorpay_key_id: str = ""
    razorpay_key_secret: SecretStr = SecretStr("")
    nim_api_key: SecretStr = SecretStr("")
    nim_base_url: str = "https://integrate.api.nvidia.com/v1"
    nim_model: str = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"
    database_url: str = "sqlite:///./recovery.db"
    # Paise. Must stay at or below ₹15,000: RBI's E-mandate Framework 2026,
    # clause 8(a), and NPCI's UPI Consolidated Circular, clause 14.13, allow
    # recurring debits without additional authentication only up to that.
    # An unattended charge above it would need the customer present.
    auto_recovery_amount_limit: int = Field(default=500000, gt=0, le=1_500_000)
    # A typo such as "razorpay-test" fails at startup instead of silently
    # falling back to the mock executor.
    executor_mode: Literal["mock", "razorpay_test"] = "mock"
    # Set in the Razorpay dashboard when creating the webhook. This is NOT
    # razorpay_key_secret — a different value signs webhook bodies. Empty
    # means the webhook endpoint refuses every request rather than trusting
    # unsigned input.
    razorpay_webhook_secret: SecretStr = SecretStr("")
    # How sure the advisor must be before its action choice is taken over the
    # policy default. The A/B showed an ungated advisor losing ground, so the
    # bar exists to make it earn the override rather than merely have an
    # opinion. Raising this toward 1.0 approaches pure deterministic policy.
    model_action_choice_min_confidence: float = 0.7
    # Retries for a transient NIM failure (429/5xx/timeout). Measured against
    # the live endpoint, roughly a third of calls at concurrency 5 were shed
    # with a 503. Set to 0 in tests so simulated failures do not sleep.
    nim_max_retries: int = 2
    # Fail-safe default: a deployment that forgets ENVIRONMENT gets production
    # behaviour (demo controls off, startup checks on), not development.
    environment: Literal["development", "test", "production"] = "production"
    # Public demo key: the frontend bundles it as VITE_API_KEY.
    api_secret_key: SecretStr = SecretStr("")
    # Server-only key for operator routes (reset, scheduler, export, live
    # /process). Never put it in a VITE_ variable.
    operator_api_key: SecretStr = SecretStr("")
    # Keys the audit hash chain (HMAC-SHA256). Without it the chain is plain
    # SHA-256, which anyone with the database file can recompute. Required in
    # production. Changing it makes earlier records fail verification.
    audit_hmac_key: SecretStr = SecretStr("")
    # Per-client request limits on the routes that do work.
    rate_limit_enabled: bool = True
    # How often the in-process worker runs due scheduled retries. 0 turns it
    # off, leaving only the operator's /run-scheduled.
    scheduler_interval_seconds: float = 60.0
    # Explicit local-development opt-in; ignored outside development.
    allow_unauthenticated_development: bool = False
    # Comma-separated list of browser origins allowed to call the API.
    # Wildcards are intentionally avoided: a specific allow-list is required
    # for credentialed CORS requests to work at all.
    # 4173 is the port playwright.config.ts serves the e2e run on. Without it
    # every API call from that suite is blocked, so data-dependent UI never
    # renders and the contrast checks silently skip it.
    cors_allow_origins: str = (
        "http://localhost:5173,http://localhost:3000,http://localhost:4173"
    )

    def production_config_errors(self) -> list[str]:
        """What a production deployment is missing. Checked at startup."""
        if self.environment != "production":
            return []
        missing = []
        if not self.api_secret_key.get_secret_value():
            missing.append("API_SECRET_KEY")
        if not self.razorpay_webhook_secret.get_secret_value():
            missing.append("RAZORPAY_WEBHOOK_SECRET")
        if not self.audit_hmac_key.get_secret_value():
            missing.append("AUDIT_HMAC_KEY")
        return missing

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.cors_allow_origins.split(",") if o.strip()]


settings = Settings()

"""
core/config.py
---------------
Centralised application settings loaded from environment variables / .env file.
"""
from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_FORBIDDEN_ADMIN_PREFIXES: tuple[str, ...] = (
    "/admin",
    "/administrator",
    "/console",
    "/admin-console",
    "/portal/admin",
    "/sqladmin",
    "/dev",
    "/developer",
    "/ops",
    "/sre",
)


class Settings(BaseSettings):
    PROJECT_NAME: str = "Payment Chassis"
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/payments_db"
    REDIS_URL: str = "redis://localhost:6379/0"
    KAFKA_BOOTSTRAP_SERVERS: str = "localhost:9092"
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "console"
    WEBHOOK_SECRET: str = "test_webhook_secret_key"

    ADMIN_SECRET_PATH: str = Field(
        default="/_ops_ctrl_7f3a9c2e8b14",
        validation_alias=AliasChoices("ADMIN_SECRET_PATH", "ADMIN_CONSOLE_PATH"),
    )
    ADMIN_PASSKEY: str = Field(
        default="dppe-root-vault-94k",
        validation_alias=AliasChoices("ADMIN_PASSKEY", "ADMIN_PASSWORD"),
    )
    ADMIN_USERNAME: str = "ops_admin"
    SESSION_SECRET: str = "dppe-dev-session-signing-key-change-in-prod"
    DATA_ENCRYPTION_KEY: str = ""
    LOCAL_DB_PATH: str = ".data/dppe_local.db"
    GATEWAY_MODE: str = "auto"
    CORS_ALLOWED_ORIGINS: list[str] = Field(
        default_factory=lambda: [
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ]
    )

    @field_validator("CORS_ALLOWED_ORIGINS", mode="before")
    @classmethod
    def _validate_cors_origins(cls, value: object) -> list[str]:
        if isinstance(value, str):
            origins = [item.strip() for item in value.split(",") if item.strip()]
        elif isinstance(value, (list, tuple)):
            origins = [str(item).strip() for item in value if str(item).strip()]
        else:
            raise ValueError("CORS_ALLOWED_ORIGINS must be a list of origin URLs.")
        if "*" in origins:
            raise ValueError("Wildcard '*' is not allowed in CORS_ALLOWED_ORIGINS when credentials are enabled.")
        return origins

    @field_validator("ADMIN_SECRET_PATH")
    @classmethod
    def _validate_admin_secret_path(cls, value: str) -> str:
        path = (value or "").strip()
        if not path:
            raise ValueError("ADMIN_SECRET_PATH must not be empty.")
        if not path.startswith("/"):
            path = f"/{path}"
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        lowered = path.lower()
        for prefix in _FORBIDDEN_ADMIN_PREFIXES:
            if lowered == prefix or lowered.startswith(f"{prefix}/") or lowered.startswith(prefix):
                raise ValueError(
                    f"ADMIN_SECRET_PATH '{path}' must not start with forbidden prefix '{prefix}'."
                )
        return path

    @field_validator("GATEWAY_MODE")
    @classmethod
    def _validate_gateway_mode(cls, value: str) -> str:
        mode = (value or "auto").strip().lower()
        if mode not in {"auto", "simulated", "remote"}:
            raise ValueError(
                f"GATEWAY_MODE must be one of 'auto', 'simulated', 'remote'; got '{value}'."
            )
        return mode

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        populate_by_name=True,
    )


settings = Settings()

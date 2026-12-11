from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str
    scheduler_enabled: bool = True
    scheduler_max_workers: int = 10
    secret_key: str
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 7
    max_monitors_per_user: int = 100
    check_retention_days: int = 90
    security_record_retention_days: int = 30
    webhook_event_retention_days: int = 30
    cleanup_batch_size: int = 5000
    cleanup_max_batches: int = 100
    scheduler_lease_seconds: int = 600

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
    )

    def validate_on_init(self) -> None:
        """Validate settings on initialization"""
        if len(self.secret_key) < 32:
            raise ValueError("SECRET_KEY must be at least 32 characters long for security")
        insecure_secrets = {
            "your-secret-key-change-this-in-production-min-32-chars-long",
            "sua-chave-secreta-com-pelo-menos-32-caracteres",
        }
        if self.secret_key.lower() in insecure_secrets:
            raise ValueError("SECRET_KEY must not use the example placeholder")
        if self.algorithm != "HS256":
            raise ValueError("ALGORITHM must be HS256")
        positive_values = {
            "SCHEDULER_MAX_WORKERS": self.scheduler_max_workers,
            "ACCESS_TOKEN_EXPIRE_MINUTES": self.access_token_expire_minutes,
            "REFRESH_TOKEN_EXPIRE_DAYS": self.refresh_token_expire_days,
            "MAX_MONITORS_PER_USER": self.max_monitors_per_user,
            "CHECK_RETENTION_DAYS": self.check_retention_days,
            "SECURITY_RECORD_RETENTION_DAYS": self.security_record_retention_days,
            "WEBHOOK_EVENT_RETENTION_DAYS": self.webhook_event_retention_days,
            "CLEANUP_BATCH_SIZE": self.cleanup_batch_size,
            "CLEANUP_MAX_BATCHES": self.cleanup_max_batches,
            "SCHEDULER_LEASE_SECONDS": self.scheduler_lease_seconds,
        }
        for name, value in positive_values.items():
            if value < 1:
                raise ValueError(f"{name} must be at least 1")
        if self.scheduler_lease_seconds < 60:
            raise ValueError("SCHEDULER_LEASE_SECONDS must be at least 60")


settings = Settings()
# Trigger validation
settings.validate_on_init()

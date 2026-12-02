import json
from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]
DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT"]


class Settings(BaseSettings):
    telegram_bot_token: str = ""
    telegram_admin_chat_id: int = 0
    healthcheck_url: str | None = None
    symbols: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(DEFAULT_SYMBOLS)
    )
    timeframe: str = "15m"
    initial_equity: float = Field(default=1000.0, gt=0)
    shadow_paper_mode: bool = True
    database_path: Path = BASE_DIR / "data_cache" / "apexquant.db"
    report_path: Path = BASE_DIR / "data_cache" / "latest_backtest_report.md"
    binance_base_url: str = "https://fapi.binance.com"
    binance_ws_url: str = "wss://fstream.binance.com/stream"
    telegram_api_base: str = "https://api.telegram.org"
    request_timeout_seconds: float = Field(default=30.0, gt=0)
    healthcheck_interval_seconds: int = Field(default=300, ge=5)
    poll_interval_seconds: float = Field(default=1.0, gt=0)
    history_bars: int = Field(default=1200, ge=120)

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    @field_validator("symbols", mode="before")
    @classmethod
    def parse_symbols(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return list(DEFAULT_SYMBOLS)
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    raise ValueError("SYMBOLS must be a JSON array or comma-separated list")
                return parsed
            return [item.strip().upper() for item in stripped.split(",") if item.strip()]
        return value

    @field_validator("symbols")
    @classmethod
    def normalize_symbols(cls, value: list[str]) -> list[str]:
        symbols = [str(symbol).strip().upper() for symbol in value if str(symbol).strip()]
        if not symbols:
            raise ValueError("at least one symbol is required")
        return symbols

    @field_validator("shadow_paper_mode")
    @classmethod
    def lock_shadow_mode(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("SHADOW_PAPER_MODE is hard-locked to True")
        return True

    @field_validator("database_path", "report_path")
    @classmethod
    def ensure_absolute_path(cls, value: Path) -> Path:
        return value if value.is_absolute() else BASE_DIR / value


def load_settings() -> Settings:
    return Settings()

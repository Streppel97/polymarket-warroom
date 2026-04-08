"""Application configuration loaded from environment variables."""

from enum import Enum
from pydantic_settings import BaseSettings


class TradingMode(str, Enum):
    PAPER = "paper"
    LIVE = "live"
    HALTED = "halted"


class Settings(BaseSettings):
    # Trading
    trading_mode: TradingMode = TradingMode.PAPER
    initial_balance: float = 1000.0

    # Polymarket
    polymarket_api_key: str = ""
    polymarket_wallet_private_key: str = ""

    # Risk Management
    max_position_pct: float = 0.05
    max_exposure_pct: float = 0.40
    daily_loss_limit_pct: float = 0.05
    min_ev_threshold: float = 0.005

    # Scanner
    scan_interval_seconds: int = 60
    min_liquidity: float = 5000.0
    min_volume_24h: float = 1000.0
    max_spread: float = 0.05
    # How many top-scoring markets to keep per scan cycle
    scanner_signal_limit: int = 100

    # Server
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    database_url: str = "sqlite+aiosqlite:///./warroom.db"

    # Derived filter settings
    min_price: float = 0.05
    max_price: float = 0.95
    min_time_to_resolution_hours: int = 2

    # Deadline scalper
    deadline_scalp_min_minutes: int = 5
    deadline_scalp_max_minutes: int = 90

    # Claude AI
    anthropic_api_key: str = ""

    # LLM strategy
    llm_strategy_enabled: bool = False
    llm_calibration_offset: float = 0.1
    llm_predictor_backend: str = "claude"  # "claude" or "ollama"
    # Model to use for probability estimation.
    # claude-3-5-haiku-20241022  → cheap, ~$0.001/call  (default)
    # claude-sonnet-4-20250514   → accurate, ~$0.004/call
    llm_model: str = "claude-haiku-4-5-20251001"
    # How many LLM calls to ensemble per market (trimmed mean). 1 = cheapest, 3 = most accurate.
    llm_ensemble_runs: int = 1
    # How long (seconds) to cache LLM predictions per market. 1800 = 30 min.
    llm_cache_ttl: int = 1800
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen3:8b"

    # Telegram
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # Calibration controls
    # Set to False to use flat position sizing (recommended until LLM calibration is live)
    use_confidence_sizing: bool = False
    # Flat dollar amount per trade when use_confidence_sizing=False
    base_position_size: float = 10.0
    # Hard cap on any trade's entry price (YES or NO side) — never buy shares above this
    max_entry_price: float = 0.75
    # Max confidence score allowed — clamp all strategies to this ceiling
    max_confidence_cap: float = 0.70

    model_config = {
        "env_file": str(__import__("pathlib").Path(__file__).parent.parent / ".env"),
        "env_file_encoding": "utf-8",
        "env_ignore_empty": True,
    }


settings = Settings()

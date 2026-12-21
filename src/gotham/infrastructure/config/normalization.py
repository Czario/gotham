"""
Configuration management for the normalization service.
"""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from gotham.infrastructure.config.settings import sec_user_agent  # noqa: F401  (re-export)

try:
    from dotenv import load_dotenv

    DOTENV_AVAILABLE = True
except ImportError:
    DOTENV_AVAILABLE = False


def revision_llm_verify_enabled() -> bool:
    """``REVISION_LLM_VERIFY`` (default on): may revision evidence ask
    the LLM to confirm a line-item change? Read on each call (C12b, D-68)."""
    # RESTATEMENT_LLM_VERIFY is the former name, still read.
    old = os.getenv("RESTATEMENT_LLM_VERIFY", "1")
    val = os.getenv("REVISION_LLM_VERIFY", old).strip().lower()
    return val not in ("0", "false", "no", "off")


def load_env_file(env_path: Optional[Path] = None) -> None:
    """Load environment variables from .env file."""
    if env_path is None:
        env_path = Path(__file__).parent / ".env"

    if DOTENV_AVAILABLE:
        # Use python-dotenv if available
        load_dotenv(env_path)
    elif env_path.exists():
        # Fallback to manual parsing
        with open(env_path, "r") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    os.environ[key.strip()] = value.strip()


@dataclass
class DatabaseConfig:
    """Database configuration."""

    mongodb_uri: str
    database_name: str


@dataclass
class AppConfig:
    """Application configuration."""

    database: DatabaseConfig
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "AppConfig":
        """Create configuration from environment variables."""
        # Load .env file first
        load_env_file()

        # Get configuration from environment variables
        mongodb_uri = os.getenv("MONGODB_URI")
        if not mongodb_uri:
            raise RuntimeError(
                "MONGODB_URI environment variable is required. Set it in your .env file."
            )
        database_name = os.getenv("DATABASE_NAME")
        if not database_name:
            raise RuntimeError(
                "DATABASE_NAME environment variable is required. Set it in your .env file."
            )

        return cls(
            database=DatabaseConfig(
                mongodb_uri=mongodb_uri,
                database_name=database_name,
            )
        )


def member_llm_match_enabled() -> bool:
    """``MEMBER_LLM_MATCH`` (default on): may the LLM say a renamed breakdown
    member is a stored row of the same line item (D-212)? Read on each call."""
    val = os.getenv("MEMBER_LLM_MATCH", "1").strip().lower()
    return val not in ("0", "false", "no", "off")


def metric_llm_suggest_enabled() -> bool:
    """``METRIC_LLM_SUGGEST`` (default off): may the LLM suggest which line a metric is
    when the rules cannot tell (D-245)? Read on each call."""
    val = os.getenv("METRIC_LLM_SUGGEST", "0").strip().lower()
    return val in ("1", "true", "yes", "on")

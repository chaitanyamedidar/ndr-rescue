"""All configuration in one place, read from the environment (and a local .env if present)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _flag(name: str, default: str = "0") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    tms_base_url: str
    tms_api_key: str            # our own key, used by the poller and the demo; graders send theirs
    eval_hooks: bool
    console_token: str
    db_path: str
    log_path: str
    reminder_seconds: int
    ops_contact: str
    rate_per_min: float         # steady pace per TMS key after a burst of 5; live 429 was seen at request 25
    turn_deadline_s: float      # one deadline for a whole turn, rate-limit wait included
    poll_enabled: bool
    poll_seconds: int
    poll_max_new: int           # cap on conversations opened per poll cycle
    phone_salt: str
    anthropic_api_key: str
    llm_model: str
    llm_timeout_s: float


def load_settings() -> Settings:
    _load_dotenv(ROOT / ".env")
    env = os.environ.get
    return Settings(
        tms_base_url=env("TMS_BASE_URL", "https://d2fx6o52qv8n2b.cloudfront.net").rstrip("/"),
        tms_api_key=env("TMS_API_KEY", ""),
        eval_hooks=_flag("EVAL_HOOKS"),
        console_token=env("CONSOLE_TOKEN", "dev-console-token"),
        db_path=env("DB_PATH", str(ROOT / "ndr.db")),
        log_path=env("LOG_PATH", str(ROOT / "logs" / "app.jsonl")),
        reminder_seconds=int(env("REMINDER_SECONDS", "1800")),
        ops_contact=env("OPS_CONTACT", "Dellivery support: 1800-000-0000"),
        rate_per_min=float(env("TMS_RATE_PER_MIN", "17")),
        turn_deadline_s=float(env("TURN_DEADLINE_S", "45")),
        poll_enabled=_flag("POLL_ENABLED"),
        poll_seconds=int(env("POLL_SECONDS", "20")),
        poll_max_new=int(env("POLL_MAX_NEW", "10")),
        phone_salt=env("PHONE_SALT", "dev-salt"),
        anthropic_api_key=env("ANTHROPIC_API_KEY", ""),
        llm_model=env("LLM_MODEL", "claude-haiku-5-5"),
        llm_timeout_s=float(env("LLM_TIMEOUT_S", "5")),
    )

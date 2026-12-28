"""Configuration management for Divar Hamedan Watcher v3."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path("config.json")


@dataclass
class AppConfig:
    city_slug: str = "hamedan"
    city_id: str = "14"
    category_slug: str = "rent-store"
    api_category: str = "shop-rent"
    custom_url: str = "https://divar.ir/s/hamedan/rent-store"
    max_area: float = 15.0
    strict_less_than: bool = True  # True => < max_area, False => <= max_area
    interval_seconds: int = 180
    # v3 default: send ALL matching ads found on the very first run to Telegram
    first_run_send_all: bool = True
    sound_alert: bool = True
    windows_notification: bool = True
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # VLESS on-demand proxy (strictly for Telegram ONLY — Divar always connects directly)
    vless_enabled: bool = False
    vless_uri: str = ""
    xray_path: str = ""
    # Fallback proxy for Telegram when VLESS is disabled (ignored by Divar fetcher)
    use_system_proxy: bool = False
    proxy_url: str = ""
    max_detail_fetches: int = 15
    timeout_seconds: int = 20

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppConfig":
        valid_fields = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        filtered = {k: v for k, v in data.items() if k in valid_fields}
        return cls(**filtered)


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> AppConfig:
    if not path.exists():
        return AppConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return AppConfig.from_dict(raw)
    except Exception:
        pass
    return AppConfig()


def save_config(cfg: AppConfig, path: Path = DEFAULT_CONFIG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

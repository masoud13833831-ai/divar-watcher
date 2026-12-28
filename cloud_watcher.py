"""Headless Divar Hamedan (< 15 m2) store-rental watcher for GitHub Actions.

- Runs directly on GitHub's servers (no VLESS / no xray.exe needed).
- Sends alerts directly to Telegram Bot API using environment variables.
- Persists seen tokens in seen_ads.json so GitHub Actions commits updates back to the repo.
"""

from __future__ import annotations

import html
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from watcher.config import AppConfig
from watcher.divar_client import DivarFetcher
from watcher.parser import AdListing, format_area, matches_area_filter

SEEN_PATH = Path("seen_ads.json")


def log(msg: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{stamp}] {msg}", flush=True)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip().replace(",", "."))
    except ValueError:
        log(f"WARN: Invalid {name}={raw!r}; using default {default}.")
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        log(f"WARN: Invalid {name}={raw!r}; using default {default}.")
        return default


def load_seen_tokens(path: Path = SEEN_PATH) -> set[str]:
    """Load seen listing tokens from {"tokens": [...]} (or dict format)."""
    if not path.exists():
        return set()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            tokens = raw.get("tokens", [])
            if isinstance(tokens, list):
                return {str(t).strip() for t in tokens if str(t).strip()}
            if isinstance(tokens, dict):
                return {str(k).strip() for k in tokens.keys() if str(k).strip()}
        elif isinstance(raw, list):
            return {str(t).strip() for t in raw if str(t).strip()}
    except Exception as exc:
        log(f"WARN: Failed to parse {path}: {exc}. Starting with empty set.")
    return set()


def save_seen_tokens(tokens: set[str], path: Path = SEEN_PATH) -> None:
    """Save seen tokens deterministically as sorted JSON {"tokens": [...]}."""
    payload: dict[str, Any] = {"tokens": sorted(tokens)}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def format_telegram_message(ad: AdListing) -> str:
    title = html.escape(ad.title or "آگهی مغازه جدید")
    area_str = html.escape(format_area(ad.area))
    price_str = html.escape(ad.price_summary)
    time_str = html.escape(ad.time_text or ad.found_at)
    district = f"\nمحله: {html.escape(ad.district)}" if ad.district else ""
    url = html.escape(ad.url)
    return (
        f"<b>آگهی جدید مغازه در همدان</b>\n\n"
        f"عنوان: {title}\n"
        f"متراژ: {area_str} متر مربع\n"
        f"{price_str}{district}\n"
        f"زمان: {time_str}\n\n"
        f"<a href=\"{url}\">مشاهده در دیوار</a>"
    )


def send_telegram_direct(bot_token: str, chat_id: str, text: str, timeout: int = 20) -> tuple[bool, str]:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    try:
        resp = requests.post(url, json=payload, timeout=timeout)
        if resp.status_code == 200:
            data = resp.json()
            if data.get("ok"):
                return True, "OK"
            return False, f"Telegram API error: {data.get('description', 'unknown')}"
        return False, f"Telegram HTTP {resp.status_code}"
    except Exception as exc:
        return False, f"Telegram request error: {exc}"


def run_check(dry_run: bool = False) -> int:
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    max_area = _env_float("MAX_AREA", 15.0)
    strict_lt = _env_bool("STRICT_LT", True)
    send_on_first_run = _env_bool("SEND_ON_FIRST_RUN", True)
    max_detail_fetches = _env_int("MAX_DETAIL_FETCHES", 15)

    if not dry_run and (not bot_token or not chat_id):
        log("ERROR: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID environment variables are required.")
        return 1

    cfg = AppConfig(
        city_slug="hamedan",
        city_id="14",
        category_slug="rent-store",
        api_category="shop-rent",
        custom_url="https://divar.ir/s/hamedan/rent-store",
        max_area=max_area,
        strict_less_than=strict_lt,
        max_detail_fetches=max_detail_fetches,
    )

    seen_tokens = load_seen_tokens(SEEN_PATH)
    is_first_run = len(seen_tokens) == 0
    op = "<" if strict_lt else "<="
    log(
        f"Starting Divar check (Hamedan city_id=14, shop-rent, area {op} {format_area(max_area)} m2, "
        f"seen={len(seen_tokens)}, first_run={is_first_run}, send_on_first_run={send_on_first_run})."
    )

    fetcher = DivarFetcher(cfg, log_fn=log)
    listings = fetcher.fetch_listings()
    if not listings:
        log(
            "NOTICE: No listings returned from Divar. "
            "If this keeps happening on GitHub Actions, Divar may be blocking this datacenter/foreign IP "
            "(check HTTP 403 / timeout lines above)."
        )
        return 0

    unseen = [ad for ad in listings if ad.token and ad.token not in seen_tokens]
    log(f"Fetched: {len(listings)} | Unseen: {len(unseen)}")
    if not unseen:
        log("No new unseen listings.")
        return 0

    detail_count = 0
    matched: list[AdListing] = []
    for ad in unseen:
        if ad.area is None and detail_count < max_detail_fetches:
            detail_count += 1
            fetcher.enrich_area_from_detail(ad)
            time.sleep(0.25)

        if matches_area_filter(ad.area, max_area=max_area, strict_less_than=strict_lt):
            matched.append(ad)

    if detail_count > 0:
        log(f"Enriched area from detail API for {detail_count} listing(s).")

    log(f"Matched listings ({op} {format_area(max_area)} m2): {len(matched)}")

    should_send = bool(matched) and (not is_first_run or send_on_first_run)
    if should_send and not dry_run:
        sent_ok = 0
        for idx, ad in enumerate(matched):
            ok, info = send_telegram_direct(bot_token, chat_id, format_telegram_message(ad))
            if ok:
                sent_ok += 1
            else:
                log(f"WARN: Failed to send Telegram message for token={ad.token}: {info}")
            if idx < len(matched) - 1:
                time.sleep(0.4)
        log(f"Telegram alerts sent: {sent_ok}/{len(matched)}")
    elif matched and is_first_run and not send_on_first_run:
        log("First-run silent mode active: recording tokens without sending alerts.")
    elif matched and dry_run:
        log("Dry-run mode: skipping Telegram send.")

    # Save ALL unseen tokens so we don't re-process/re-alert old ads on the next scheduled run
    new_tokens = seen_tokens | {ad.token for ad in unseen if ad.token}
    if new_tokens != seen_tokens:
        save_seen_tokens(new_tokens, SEEN_PATH)
        log(f"Updated {SEEN_PATH} with {len(new_tokens) - len(seen_tokens)} new token(s) (total: {len(new_tokens)}).")
    return 0


def main() -> None:
    dry = "--dry-run" in sys.argv[1:]
    sys.exit(run_check(dry_run=dry))


if __name__ == "__main__":
    main()

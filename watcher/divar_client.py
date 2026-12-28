"""Resilient Divar fetcher with JSON API primary + legacy API + HTML fallback."""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import requests

from watcher.config import AppConfig
from watcher.parser import (
    AdListing,
    extract_area_from_post_detail,
    extract_area_from_text,
    normalize_text,
)

LogCallback = Callable[[str], None]

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "fa-IR,fa;q=0.9,en-US;q=0.8,en;q=0.7",
    "Origin": "https://divar.ir",
    "Referer": "https://divar.ir/",
}

HTML_HEADERS = {
    "User-Agent": DEFAULT_HEADERS["User-Agent"],
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fa-IR,fa;q=0.9,en-US;q=0.8,en;q=0.7",
}

KNOWN_CITY_IDS = {
    "tehran": "1",
    "karaj": "2",
    "mashhad": "3",
    "isfahan": "4",
    "tabriz": "5",
    "shiraz": "6",
    "ahvaz": "7",
    "qom": "8",
    "kermanshah": "9",
    "urmia": "10",
    "zahedan": "11",
    "rasht": "12",
    "kerman": "13",
    "hamedan": "14",
    "arak": "15",
    "yazd": "16",
    "ardabil": "17",
    "bandar-abbas": "18",
    "qazvin": "19",
    "zanjan": "20",
}


def parse_divar_url(url: str, fallback_city: str = "hamedan", fallback_cat: str = "rent-store") -> tuple[str, str]:
    """Extract (city_slug, category_slug) from a divar.ir/s/{city}/{category} URL."""
    raw = (url or "").strip()
    if not raw:
        return fallback_city, fallback_cat
    if not raw.startswith("http"):
        # User may have just entered a city slug like "hamedan"
        return raw.strip("/").lower(), fallback_cat
    try:
        parsed = urlparse(raw)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 3 and parts[0] == "s":
            return parts[1].lower(), parts[2].lower()
        if len(parts) == 2 and parts[0] == "s":
            return parts[1].lower(), fallback_cat
    except Exception:
        pass
    return fallback_city, fallback_cat


def _parse_price_fields(top_desc: str, middle_desc: str) -> tuple[str, str]:
    """Split Divar card description texts into (deposit, rent)."""
    deposit = ""
    rent = ""
    for raw in (top_desc, middle_desc):
        t = normalize_text(raw)
        if not t:
            continue
        if "ودیعه" in t and not deposit:
            deposit = re.sub(r"^ودیعه\s*[:：]?\s*", "", raw.strip())
        elif "رهن" in t and not deposit:
            deposit = re.sub(r"^رهن\s*[:：]?\s*", "", raw.strip())
        elif "اجاره" in t and not rent:
            rent = re.sub(r"^اجاره\s*[:：]?\s*", "", raw.strip())
    return deposit.strip(), rent.strip()


def _parse_widget_card(widget: dict[str, Any], source: str) -> Optional[AdListing]:
    """Parse a single Divar POST_ROW widget into an AdListing."""
    if not isinstance(widget, dict):
        return None
    wtype = widget.get("widget_type", "")
    if wtype and wtype not in ("POST_ROW",):
        return None
    data = widget.get("data") or {}
    if not isinstance(data, dict):
        return None

    token = str(data.get("token") or "").strip()
    if not token:
        action = data.get("action") or {}
        payload = action.get("payload") or {}
        token = str(payload.get("token") or "").strip()
    if not token:
        return None

    title = str(data.get("title") or "").strip()
    top_desc = str(data.get("top_description_text") or "").strip()
    middle_desc = str(data.get("middle_description_text") or "").strip()
    bottom_desc = str(data.get("bottom_description_text") or "").strip()

    deposit, rent = _parse_price_fields(top_desc, middle_desc)

    time_text = bottom_desc
    district = ""
    if " در " in bottom_desc:
        parts = bottom_desc.split(" در ", 1)
        time_text = parts[0].strip()
        district = parts[1].strip()

    # Try extracting area directly from summary card title/descriptions
    area = extract_area_from_text(" ".join([title, top_desc, middle_desc]))

    return AdListing(
        token=token,
        title=title or "آگهی مغازه",
        area=area,
        deposit=deposit,
        rent=rent,
        district=district,
        time_text=time_text,
        url=f"https://divar.ir/v/{token}",
        source=source,
    )


def _format_request_error(exc: Exception) -> str:
    if isinstance(exc, requests.exceptions.Timeout):
        return "تایم‌اوت در اتصال (اگر VPN روشن است، یک بار خاموش/روشن کنید یا پراکسی را بررسی کنید)."
    if isinstance(exc, requests.exceptions.ProxyError):
        return "خطای پراکسی (تنظیمات VPN/پراکسی سیستم یا فیلد پراکسی برنامه را بررسی کنید)."
    if isinstance(exc, requests.exceptions.SSLError):
        return "خطای SSL در اتصال به دیوار (احتمالاً تداخل VPN یا آنتی‌ویروس)."
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "عدم توانایی در برقراری اتصال به دیوار (اتصال اینترنت یا وضعیت VPN را بررسی کنید)."
    return f"خطای شبکه: {exc}"


class DivarFetcher:
    """Fetches Divar rent-store listings using resilient multi-tier fallback."""

    def __init__(self, cfg: AppConfig, log_fn: Optional[LogCallback] = None) -> None:
        self.cfg = cfg
        self.log = log_fn or (lambda msg: None)
        self.session = requests.Session()
        self.configure_network()

    def configure_network(self) -> None:
        # Strict traffic separation: Divar MUST always connect directly (bypass system proxy/VPN/VLESS).
        self.session.trust_env = False
        self.session.proxies = {"http": None, "https": None}

    def _resolve_city_and_category(self) -> tuple[str, str, str]:
        city_slug, cat_slug = parse_divar_url(
            self.cfg.custom_url,
            fallback_city=self.cfg.city_slug or "hamedan",
            fallback_cat=self.cfg.category_slug or "rent-store",
        )
        city_id = KNOWN_CITY_IDS.get(city_slug, self.cfg.city_id or "14")
        api_cat = self.cfg.api_category or "shop-rent"
        if cat_slug == "rent-store":
            api_cat = "shop-rent"
        return city_slug, city_id, api_cat

    def fetch_listings(self) -> list[AdListing]:
        """Try primary postlist API -> legacy web-search API -> HTML fallback."""
        self.configure_network()
        city_slug, city_id, api_cat = self._resolve_city_and_category()
        cat_slug = self.cfg.category_slug or "rent-store"

        # Tier 1: Primary modern Divar API (POST /v8/postlist/w/search)
        ads = self._fetch_postlist_api(city_id, api_cat)
        if ads:
            return ads

        # Tier 2: Legacy web-search API (POST /v8/web-search/{city_slug}/{cat_slug})
        self.log("در حال تلاش با روش جایگزین (web-search API)...")
        ads = self._fetch_websearch_api(city_slug, city_id, cat_slug)
        if ads:
            return ads

        # Tier 3: HTML page fallback (__NEXT_DATA__ / embedded JSON / HTML cards)
        self.log("در حال تلاش با روش جایگزین (پارس HTML صفحه دیوار)...")
        ads = self._fetch_html_fallback(city_slug, cat_slug)
        return ads

    def _fetch_postlist_api(self, city_id: str, api_cat: str) -> list[AdListing]:
        url = "https://api.divar.ir/v8/postlist/w/search"
        max_size = int(self.cfg.max_area) if self.cfg.strict_less_than else int(self.cfg.max_area)
        if self.cfg.max_area > max_size:
            max_size += 1

        # Try with server-side size filter first, then without if empty/rejected
        payloads = [
            {
                "city_ids": [str(city_id)],
                "source_view": "FILTER",
                "disable_recommendation": True,
                "map_state": {"camera_info": {"bbox": {}}},
                "search_data": {
                    "form_data": {
                        "data": {
                            "category": {"str": {"value": api_cat}},
                            "size": {"number_range": {"maximum": max_size}},
                        }
                    },
                    "server_payload": {
                        "@type": "type.googleapis.com/widgets.SearchData.ServerPayload",
                        "additional_form_data": {
                            "data": {
                                "sort": {"str": {"value": "sort_date"}}
                            }
                        },
                    },
                },
            },
            {
                "city_ids": [str(city_id)],
                "source_view": "FILTER",
                "disable_recommendation": True,
                "map_state": {"camera_info": {"bbox": {}}},
                "search_data": {
                    "form_data": {
                        "data": {
                            "category": {"str": {"value": api_cat}},
                        }
                    }
                },
            },
        ]

        for idx, payload in enumerate(payloads):
            for attempt in range(2):
                try:
                    resp = self.session.post(
                        url,
                        json=payload,
                        headers=DEFAULT_HEADERS,
                        timeout=self.cfg.timeout_seconds,
                    )
                    if resp.status_code != 200:
                        self.log(f"API اصلی (حالت {idx + 1}) پاسخ HTTP {resp.status_code} داد.")
                        break
                    data = resp.json()
                    widgets = data.get("list_widgets") or []
                    ads: list[AdListing] = []
                    for w in widgets:
                        ad = _parse_widget_card(w, source="postlist_api")
                        if ad:
                            ads.append(ad)
                    if ads:
                        self.log(f"دریافت موفق {len(ads)} آگهی از API اصلی دیوار.")
                        return ads
                    break
                except Exception as exc:
                    if attempt == 0:
                        time.sleep(1.0)
                        continue
                    self.log(f"خطا در API اصلی دیوار: {_format_request_error(exc)}")
                    return []
        return []

    def _fetch_websearch_api(self, city_slug: str, city_id: str, cat_slug: str) -> list[AdListing]:
        max_size = int(self.cfg.max_area) if float(self.cfg.max_area).is_integer() else int(self.cfg.max_area) + 1
        urls = [
            f"https://api.divar.ir/v8/web-search/{city_slug}/{cat_slug}?size=0-{max_size}",
            f"https://api.divar.ir/v8/web-search/{city_id}/{cat_slug}",
        ]
        for u in urls:
            try:
                resp = self.session.post(
                    u,
                    json={"json_schema": {"category": {"value": cat_slug}, "cities": [str(city_id)]}},
                    headers=DEFAULT_HEADERS,
                    timeout=self.cfg.timeout_seconds,
                )
                if resp.status_code != 200:
                    continue
                data = resp.json()
                post_list = (data.get("web_widgets") or {}).get("post_list") or []
                ads: list[AdListing] = []
                for w in post_list:
                    ad = _parse_widget_card(w, source="websearch_api")
                    if ad:
                        ads.append(ad)
                if ads:
                    self.log(f"دریافت موفق {len(ads)} آگهی از web-search API.")
                    return ads
            except Exception as exc:
                self.log(f"خطا در web-search API: {_format_request_error(exc)}")
                break
        return []

    def _fetch_html_fallback(self, city_slug: str, cat_slug: str) -> list[AdListing]:
        max_size = int(self.cfg.max_area) if float(self.cfg.max_area).is_integer() else int(self.cfg.max_area) + 1
        page_url = f"https://divar.ir/s/{city_slug}/{cat_slug}?size=0-{max_size}"
        try:
            resp = self.session.get(
                page_url,
                headers=HTML_HEADERS,
                timeout=self.cfg.timeout_seconds,
            )
            if resp.status_code != 200:
                self.log(f"صفحه HTML دیوار پاسخ HTTP {resp.status_code} داد.")
                return []
            html_text = resp.text
        except Exception as exc:
            self.log(f"خطا در دریافت صفحه HTML دیوار: {_format_request_error(exc)}")
            return []

        ads = self.parse_html_listings(html_text)
        if ads:
            self.log(f"استخراج موفق {len(ads)} آگهی از HTML صفحه دیوار.")
        else:
            self.log("هیچ آگهی‌ای از HTML صفحه دیوار استخراج نشد (احتمالاً ساختار صفحه تغییر کرده یا محدودیت IP).")
        return ads

    @staticmethod
    def parse_html_listings(html_text: str) -> list[AdListing]:
        """Extract listings from __NEXT_DATA__ JSON or kt-post-card HTML elements."""
        ads: list[AdListing] = []
        seen: set[str] = set()

        # 1. Try __NEXT_DATA__ script JSON
        m = re.search(
            r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>',
            html_text,
            re.DOTALL | re.IGNORECASE,
        )
        if m:
            try:
                data = json.loads(m.group(1))
                found_widgets = _find_post_widgets_recursive(data)
                for w in found_widgets:
                    ad = _parse_widget_card(w, source="html_next_data")
                    if ad and ad.token not in seen:
                        seen.add(ad.token)
                        ads.append(ad)
            except Exception:
                pass
        if ads:
            return ads

        # 2. Try parsing /v/{token} links directly from HTML (BeautifulSoup if available)
        try:
            from bs4 import BeautifulSoup  # type: ignore

            soup = BeautifulSoup(html_text, "html.parser")
            for a_tag in soup.find_all("a", href=re.compile(r"/v/[^/?#]+")):
                href = str(a_tag.get("href", ""))
                tm = re.search(r"/v/([^/?#]+)", href)
                if not tm:
                    continue
                token = tm.group(1).strip()
                if not token or token in seen:
                    continue
                text_parts = [s.strip() for s in a_tag.stripped_strings if s.strip()]
                if not text_parts:
                    continue
                title = text_parts[0]
                joined = " ".join(text_parts)
                deposit, rent = _parse_price_fields(
                    text_parts[1] if len(text_parts) > 1 else "",
                    text_parts[2] if len(text_parts) > 2 else "",
                )
                time_text = text_parts[-1] if len(text_parts) > 1 else ""
                seen.add(token)
                ads.append(
                    AdListing(
                        token=token,
                        title=title,
                        area=extract_area_from_text(joined),
                        deposit=deposit,
                        rent=rent,
                        time_text=time_text,
                        url=f"https://divar.ir/v/{token}",
                        source="html_cards",
                    )
                )
        except Exception:
            # Regex fallback without BeautifulSoup
            for tm in re.finditer(r'href="(?:https://divar\.ir)?/v/([A-Za-z0-9_-]{6,16})"', html_text):
                token = tm.group(1)
                if token in seen:
                    continue
                seen.add(token)
                ads.append(
                    AdListing(
                        token=token,
                        title=f"آگهی {token}",
                        url=f"https://divar.ir/v/{token}",
                        source="html_regex",
                    )
                )
        return ads

    def enrich_area_from_detail(self, ad: AdListing) -> Optional[float]:
        """Fetch GET /v8/posts-v2/web/{token} to extract exact area ('متراژ')."""
        url = f"https://api.divar.ir/v8/posts-v2/web/{ad.token}"
        try:
            resp = self.session.get(
                url,
                headers=DEFAULT_HEADERS,
                timeout=self.cfg.timeout_seconds,
            )
            if resp.status_code != 200:
                return ad.area
            data = resp.json()
            area = extract_area_from_post_detail(data)
            if area is not None:
                ad.area = area
            return ad.area
        except Exception:
            return ad.area


def _find_post_widgets_recursive(obj: Any, depth: int = 0) -> list[dict[str, Any]]:
    """Walk nested JSON from __NEXT_DATA__ to find POST_ROW widget dicts."""
    if depth > 12:
        return []
    found: list[dict[str, Any]] = []
    if isinstance(obj, dict):
        if obj.get("widget_type") == "POST_ROW" and isinstance(obj.get("data"), dict):
            found.append(obj)
        else:
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    found.extend(_find_post_widgets_recursive(v, depth + 1))
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                found.extend(_find_post_widgets_recursive(item, depth + 1))
    return found

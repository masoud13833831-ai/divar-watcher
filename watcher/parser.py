"""Persian/English text normalization, area extraction, filtering, and deduplication."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

# Translation table for Persian (۰-۹) and Arabic-Indic (٠-٩) digits -> ASCII (0-9)
_DIGIT_TRANS = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫٬،",
    "01234567890123456789.,,",
)

# Normalize Arabic Yeh/Kaf and ZWNJ variations for cleaner regex matching
_CHAR_TRANS = str.maketrans({
    "ي": "ی",
    "ك": "ک",
    "ة": "ه",
    "ؤ": "و",
    "إ": "ا",
    "أ": "ا",
    "\u200c": " ",  # zero-width non-joiner -> space
    "\u200f": "",
    "\u200e": "",
    "\xa0": " ",
})

# Reasonable commercial shop area bounds (filters out bogus values or phone/price leaks)
MIN_VALID_AREA = 1.0
MAX_VALID_AREA = 5000.0

# Patterns in priority order:
# 1. Explicit label like "متراژ: ۱۰", "متراژ 12.5", "مساحت: ۱۴ متر"
_LABEL_AREA_RE = re.compile(
    r"(?:متراژ|مساحت|زیربنا|area|size)\s*[:=\-]?\s*(\d{1,4}(?:[./]\d{1,2})?)\s*(?:متر\s*مربع|متر|متری|m2|m²|sqm)?",
    re.IGNORECASE,
)

# 2. Number followed by area unit: "۱۲ متر", "14.5 متر مربع", "۱۰ متری", "13 m²"
#    Uses negative lookbehind to avoid "خیابان ۲۰ متری" / "کوچه ۱۰ متری" / "بر ۱۰ متری"
#    when matching street names, handled further in scoring.
_UNIT_AREA_RE = re.compile(
    r"(?<!\d)(\d{1,4}(?:[./]\d{1,2})?)\s*(?:متر\s*مربع|مترمربع|متری|متر|m²|m2|sqm)(?!\w)",
    re.IGNORECASE,
)

# Street/alley words that often precede "ده متری" / "20 متری" (street width, not shop area)
_STREET_CONTEXT_RE = re.compile(
    r"(?:خیابان|کوچه|بلوار|پاساژ|نبش|معبر|فاصله|ده|هشت|پانزده|بیست|چهار|شش|دوازده|چهارده)\s*$"
)


def normalize_digits(text: str) -> str:
    """Convert Persian and Arabic-Indic digits to ASCII digits."""
    if not text:
        return ""
    return text.translate(_DIGIT_TRANS)


def normalize_text(text: str) -> str:
    """Normalize digits, Arabic letter variants, and whitespace."""
    if not text:
        return ""
    cleaned = text.translate(_CHAR_TRANS).translate(_DIGIT_TRANS)
    # Collapse multiple spaces
    return re.sub(r"\s+", " ", cleaned).strip()


def _to_float(num_str: str) -> Optional[float]:
    if not num_str:
        return None
    s = num_str.replace("/", ".").replace(",", ".")
    try:
        val = float(s)
    except ValueError:
        return None
    if MIN_VALID_AREA <= val <= MAX_VALID_AREA:
        return val
    return None


def _is_phone_or_price_number(text: str, start: int, end: int) -> bool:
    """Return True if the surrounding context looks like a price, deposit, rent, or phone."""
    after = text[end:end + 18]
    before = text[max(0, start - 18):start]
    if re.search(r"^\s*(?:تومان|تومن|ریال|میلیون|میلیارد|هزار|تومان|تلفن|تماس|شماره)", after):
        return True
    if re.search(r"(?:09\d*|تلفن|تماس|موبایل)\s*$", before):
        return True
    return False


def extract_area_from_text(text: str) -> Optional[float]:
    """Extract shop area in square meters from free-form Persian/English text.

    Prioritizes explicit labels ('متراژ: ۱۰') over unit patterns ('۱۲ متر'),
    and avoids false matches from prices ('۵۰ میلیون ودیعه'), phone numbers,
    or street names ('خیابان ۲۰ متری').
    """
    if not text:
        return None

    norm = normalize_text(text)

    # 1. Explicit area label match (highest confidence)
    for m in _LABEL_AREA_RE.finditer(norm):
        val = _to_float(m.group(1))
        if val is not None and not _is_phone_or_price_number(norm, m.start(1), m.end(1)):
            return val

    # 2. Unit-based match with street-context filtering
    candidates: list[tuple[int, float]] = []
    for m in _UNIT_AREA_RE.finditer(norm):
        raw_num = m.group(1)
        val = _to_float(raw_num)
        if val is None:
            continue
        if _is_phone_or_price_number(norm, m.start(1), m.end(1)):
            continue

        matched_str = m.group(0)
        before = norm[max(0, m.start() - 16):m.start()]
        after = norm[m.end():m.end() + 14]

        # Skip obvious street-width phrases like "خیابان 20 متری", "کوچه 10 متری", "جاده 15 متری"
        is_metri = "متری" in matched_str and "مترمربع" not in matched_str
        is_street_prefix = bool(re.search(r"(?:خیابان|کوچه|بلوار|پلاک|جاده|فرعی)\s*$", before))
        is_street_suffix = bool(re.search(r"^\s*(?:رضوان|سیلو)\b", after))

        if is_street_prefix:
            continue
        if is_metri and is_street_suffix:
            continue

        # Prefer exact "متر" / "متر مربع" / "m²" over bare "متری"
        score = 10
        if "متر مربع" in matched_str or "مترمربع" in matched_str or "m²" in matched_str or "m2" in matched_str.lower():
            score = 30
        elif not is_metri:
            score = 20

        # Boost if followed by shop words ("مغازه", "واحد", "تجاری", "دهنه")
        if re.search(r"^\s*(?:مغازه|واحد|تجاری|دهنه|ملک|انبار|دکان)", after):
            score += 5

        candidates.append((score, val))

    if not candidates:
        return None

    # Highest score first; preserve first occurrence on tie
    candidates.sort(key=lambda x: -x[0])
    return candidates[0][1]


def extract_area_from_post_detail(payload: dict[str, Any]) -> Optional[float]:
    """Extract area strictly from Divar v8/posts-v2/web/{token} JSON widgets."""
    if not isinstance(payload, dict):
        return None

    sections = payload.get("sections") or []
    for section in sections:
        if not isinstance(section, dict):
            continue
        widgets = section.get("widgets") or []
        for widget in widgets:
            if not isinstance(widget, dict):
                continue
            wtype = widget.get("widget_type", "")
            data = widget.get("data") or {}
            if not isinstance(data, dict):
                continue

            # GROUP_INFO_ROW: items list with title="متراژ" and value="۱۲"
            if wtype == "GROUP_INFO_ROW":
                for item in data.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    title = normalize_text(str(item.get("title", "")))
                    if title in ("متراژ", "مساحت", "زیربنا"):
                        val = _to_float(normalize_text(str(item.get("value", ""))))
                        if val is not None:
                            return val

            # UNEXPANDABLE_ROW: title="متراژ", value="۱۲"
            if wtype == "UNEXPANDABLE_ROW":
                title = normalize_text(str(data.get("title", "")))
                if title in ("متراژ", "مساحت", "زیربنا"):
                    val_str = normalize_text(str(data.get("value", "")))
                    m = re.search(r"(\d{1,4}(?:[./]\d{1,2})?)", val_str)
                    if m:
                        val = _to_float(m.group(1))
                        if val is not None:
                            return val

            # Check webengage metadata if present in payload
    seo = payload.get("seo") or {}
    if isinstance(seo, dict):
        web_info = seo.get("web_info") or {}
        if isinstance(web_info, dict):
            # fallback to title/description later
            pass

    # Fallback: check title / description in seo or share or sections
    texts: list[str] = []
    if isinstance(seo, dict):
        if seo.get("title"):
            texts.append(str(seo["title"]))
        if seo.get("description"):
            texts.append(str(seo["description"]))

    for section in sections:
        if not isinstance(section, dict):
            continue
        for widget in section.get("widgets") or []:
            if not isinstance(widget, dict):
                continue
            wtype = widget.get("widget_type", "")
            data = widget.get("data") or {}
            if not isinstance(data, dict):
                continue
            if wtype == "DESCRIPTION_ROW" and data.get("text"):
                texts.append(str(data["text"]))
            elif wtype == "LEGEND_TITLE_ROW" and data.get("title"):
                texts.append(str(data["title"]))

    for t in texts:
        area = extract_area_from_text(t)
        if area is not None:
            return area

    return None


def matches_area_filter(
    area: Optional[float],
    max_area: float = 15.0,
    strict_less_than: bool = True,
) -> bool:
    """Return True if area is known and satisfies the max area condition."""
    if area is None:
        return False
    if area <= 0:
        return False
    if strict_less_than:
        return area < max_area
    return area <= max_area


def format_area(area: Optional[float]) -> str:
    if area is None:
        return "نامشخص"
    if float(area).is_integer():
        return f"{int(area)}"
    return f"{area:g}"


@dataclass
class AdListing:
    """Normalized Divar rental listing."""

    token: str
    title: str
    area: Optional[float] = None
    deposit: str = ""
    rent: str = ""
    district: str = ""
    time_text: str = ""
    url: str = ""
    found_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    source: str = ""

    def __post_init__(self) -> None:
        if not self.url and self.token:
            self.url = f"https://divar.ir/v/{self.token}"

    @property
    def price_summary(self) -> str:
        parts = []
        if self.deposit:
            parts.append(f"ودیعه: {self.deposit}")
        if self.rent:
            parts.append(f"اجاره: {self.rent}")
        return " | ".join(parts) if parts else "نامشخص"

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "title": self.title,
            "area": self.area,
            "deposit": self.deposit,
            "rent": self.rent,
            "district": self.district,
            "time_text": self.time_text,
            "url": self.url,
            "found_at": self.found_at,
            "source": self.source,
        }


class SeenStore:
    """Persistent token-based deduplication store saved as seen_ads.json."""

    def __init__(self, path: Path = Path("seen_ads.json")) -> None:
        self.path = Path(path)
        self._tokens: dict[str, dict[str, Any]] = {}
        self.is_first_run: bool = not self.path.exists()
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            self._tokens = {}
            self.is_first_run = True
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("tokens"), dict):
                self._tokens = raw["tokens"]
                self.is_first_run = False
            elif isinstance(raw, list):
                self._tokens = {str(t): {} for t in raw}
                self.is_first_run = False
            else:
                self._tokens = {}
        except Exception:
            self._tokens = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(self._tokens),
            "tokens": self._tokens,
        }
        self.path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.is_first_run = False

    def has(self, token: str) -> bool:
        return token in self._tokens

    def add(self, ad: AdListing) -> bool:
        """Add listing token. Returns True if it was newly added, False if already seen."""
        if not ad.token or ad.token in self._tokens:
            return False
        self._tokens[ad.token] = {
            "title": ad.title,
            "area": ad.area,
            "deposit": ad.deposit,
            "rent": ad.rent,
            "time_text": ad.time_text,
            "found_at": ad.found_at,
            "url": ad.url,
        }
        return True

    def filter_new(self, ads: list[AdListing]) -> list[AdListing]:
        """Return only listings whose tokens have not been seen before."""
        new_ads: list[AdListing] = []
        seen_in_batch: set[str] = set()
        for ad in ads:
            if not ad.token or ad.token in seen_in_batch or self.has(ad.token):
                continue
            seen_in_batch.add(ad.token)
            new_ads.append(ad)
        return new_ads

    def mark_seen(self, ads: list[AdListing]) -> int:
        added = 0
        for ad in ads:
            if self.add(ad):
                added += 1
        if added > 0 or not self.path.exists():
            self.save()
        return added

    def __len__(self) -> int:
        return len(self._tokens)

    def clear(self) -> None:
        self._tokens = {}
        self.save()

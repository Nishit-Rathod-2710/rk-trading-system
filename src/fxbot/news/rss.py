"""RSS headline ingestion: fetch, de-duplicate, tag currencies."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import feedparser
import httpx

UA = {"User-Agent": "Mozilla/5.0 (compatible; fxbot news reader)"}

# Keywords that tie a headline to a currency. Word-boundary, case-insensitive.
CURRENCY_KEYWORDS: dict[str, list[str]] = {
    "USD": ["fed", "fomc", "powell", "dollar", "greenback", "treasury", "treasuries", "nfp",
            "payrolls", "wall street", "white house", "waller", "jobless claims"],
    "EUR": ["ecb", "lagarde", "euro", "eurozone", "euro area", "germany", "german", "bund", "france", "italy"],
    "GBP": ["boe", "bank of england", "bailey", "sterling", "pound", "britain", "british", "gilt"],
    "JPY": ["boj", "bank of japan", "ueda", "yen", "japan", "japanese", "jgb"],
    "AUD": ["rba", "aussie", "australia", "australian"],
    "CAD": ["boc", "bank of canada", "loonie", "canada", "canadian"],
    "CHF": ["snb", "swiss", "franc", "switzerland"],
    "NZD": ["rbnz", "kiwi", "new zealand"],
    "XAU": ["gold", "bullion", "xau", "kitco", "precious metal", "precious metals", "safe haven", "safe-haven",
            "real yield", "real yields", "etf flows", "etf inflows", "etf outflows", "gold etf", "gold etfs",
            "central bank purchases", "central bank buying", "central bank gold"],
}
_PATTERNS = {
    ccy: re.compile(r"(?<![a-z])(" + "|".join(re.escape(k) for k in kws) + r")(?![a-z])", re.IGNORECASE)
    for ccy, kws in CURRENCY_KEYWORDS.items()
}
# Short country codes are matched case-sensitively so "join us" is not tagged USD.
_CASE_SENSITIVE = {"USD": re.compile(r"(?<![A-Za-z])(US|U\.S\.)(?![A-Za-z])"),
                   "GBP": re.compile(r"(?<![A-Za-z])UK(?![A-Za-z])")}
# Pair codes such as EUR/USD or EURUSD in titles.
_PAIR = re.compile(r"\b(USD|EUR|GBP|JPY|AUD|CAD|CHF|NZD|XAU)/?(USD|EUR|GBP|JPY|AUD|CAD|CHF|NZD)\b")


@dataclass(frozen=True)
class HeadlineItem:
    published: datetime  # UTC
    source: str
    title: str
    link: str | None
    hash: str
    currencies: tuple[str, ...]


def tag_currencies(title: str) -> tuple[str, ...]:
    found = {ccy for ccy, pat in _PATTERNS.items() if pat.search(title)}
    found |= {ccy for ccy, pat in _CASE_SENSITIVE.items() if pat.search(title)}
    for m in _PAIR.finditer(title.upper()):
        found.update(m.groups())
    return tuple(sorted(found))


def headline_hash(title: str) -> str:
    norm = re.sub(r"\W+", " ", title.lower()).strip()
    return hashlib.sha256(norm.encode()).hexdigest()[:32]


def _published(entry) -> datetime | None:
    for key in ("published", "updated"):
        raw = entry.get(key)
        if not raw:
            continue
        try:
            dt = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            try:
                dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                continue
        return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    return None


def parse_feed(content: bytes, source: str, now: datetime | None = None) -> list[HeadlineItem]:
    feed = feedparser.parse(content)
    now = now or datetime.now(UTC)
    out = []
    for e in feed.entries:
        title = (e.get("title") or "").strip()
        if not title:
            continue
        pub = _published(e) or now
        out.append(HeadlineItem(min(pub, now), source, title, e.get("link"), headline_hash(title),
                                tag_currencies(title)))
    return out


async def fetch_feeds(urls: list[str], client: httpx.AsyncClient) -> tuple[list[HeadlineItem], list[str]]:
    """All items from all feeds, de-duplicated by title hash, plus a list of feed errors."""
    items: dict[str, HeadlineItem] = {}
    errors: list[str] = []
    for url in urls:
        try:
            r = await client.get(url, headers=UA, timeout=20, follow_redirects=True)
            r.raise_for_status()
            for it in parse_feed(r.content, httpx.URL(url).host):
                items.setdefault(it.hash, it)
        except Exception as e:  # one bad feed must not stop the others
            errors.append(f"{url}: {type(e).__name__}: {str(e)[:120]}")
    return sorted(items.values(), key=lambda x: x.published), errors

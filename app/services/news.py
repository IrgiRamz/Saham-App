"""
Layanan BERITA emiten untuk Terminal Saham (fitur web, disetujui Irgi 2026-12-06).

Mengambil berita dari dua sumber yang TERBUKTI bisa dibaca server
(situs resmi IDX mengembalikan 403 dari IP VPS, jadi tidak dipakai):
- CNBC Indonesia: RSS market (https://www.cnbcindonesia.com/market/rss)
  + RSS utama (https://www.cnbcindonesia.com/rss) — RSS 2.0 standar.
- EmitenNews: halaman utama + kategori emiten (HTML server-rendered);
  kartu berita berisi judul + waktu relatif ("3 jam yang lalu").

Pencocokan ticker: kode emiten (623 ticker lokal, tanpa suffix .JK) dicari
sebagai KATA UTUH (word boundary, case-insensitive) di judul + ringkasan.
Hanya item yang menyebut >= 1 ticker yang disimpan; satu berita yang
menyebut 3 ticker menghasilkan 3 entri (satu per ticker).

Penyimpanan: data/news.json — list {ticker, title, url, source,
published_at (ISO 8601 +07:00)}. Dedupe per (url, ticker), retensi 30 hari,
maks 3000 item, tulis atomik (tmp + rename). Kegagalan satu sumber tidak
menggagalkan sumber lain; semua hasil dicatat di log.
"""
import html as html_lib
import json
import logging
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

from app.services.screener import get_all_idx_tickers

logger = logging.getLogger("saham_app.news")

WIB = timezone(timedelta(hours=7))
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
NEWS_PATH = os.path.join(BASE_DIR, "data", "news.json")
RETENTION_DAYS = 30
MAX_ITEMS = 3000

CNBC_FEEDS = [
    "https://www.cnbcindonesia.com/market/rss",
    "https://www.cnbcindonesia.com/rss",
]
EMITENNEWS_PAGES = [
    "https://emitennews.com/",
    "https://emitennews.com/category/emiten",
]
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; SahamAppNews/1.0)"}
HTTP_TIMEOUT = 25.0

# Kode emiten yang BENTROK dengan kata umum bahasa Indonesia/Inggris
# (LABA = laba/profit, EMAS = emas/gold, BANK, BALI, KOTA = kota/city, dst).
# Kode-kode ini hanya dihitung sebagai sebutan emiten bila tertulis HURUF
# BESAR SEMUA, persis seperti media menulis kode saham; penyebutan kata
# umumnya ("laba bersih naik", "generasi emas") hampir selalu huruf kecil /
# kapital awal saja. Tanpa penjagaan ini timeline emiten seperti EMAS dan
# LABA akan penuh berita yang sebenarnya bukan tentang perusahaannya.
HOMOGRAPH_CODES = {
    "AGAR", "ANDI", "AREA", "ARMY", "AUTO", "BABY", "BACA", "BALI", "BANK",
    "BATA", "BELL", "BEST", "BOSS", "BUKA", "BULL", "CAMP", "CITY", "DEAL",
    "EAST", "EMAS", "FAST", "FILE", "FILM", "FIRE", "FISH", "FOOD", "GOLD",
    "GOTO", "HEAL", "HERO", "HILL", "HOME", "ICON", "JAWA", "KAYU", "KOIN",
    "KOTA", "LABA", "LUCK", "MARI", "MASA", "MAYA", "NUSA", "PACK", "PALM",
    "POLA", "POLL", "POLY", "POOL", "PORT", "PURE", "RAJA", "RODA", "ROTI",
    "SAFE", "SAME", "SILO", "SOFA", "SURE", "TAXI", "TECH", "TOBA", "TOPS",
    "TRUE", "TYRE", "WINS", "WOOD", "ZONE", "ZINC",
}

_pattern_ci: Optional[re.Pattern] = None
_pattern_cs: Optional[re.Pattern] = None


def _codes() -> List[str]:
    """Daftar kode emiten polos (tanpa .JK), mis. ['AADI', 'AALI', ...]."""
    return [str(t).upper().replace(".JK", "") for t in get_all_idx_tickers()]


def _get_patterns() -> tuple:
    """(regex case-insensitive untuk kode umum, regex case-sensitive untuk
    kode homograf). Keduanya word-boundary."""
    global _pattern_ci, _pattern_cs
    if _pattern_ci is None:
        codes = _codes()
        normal = sorted((c for c in codes if c not in HOMOGRAPH_CODES),
                        key=len, reverse=True)
        homo = sorted((c for c in codes if c in HOMOGRAPH_CODES),
                      key=len, reverse=True)
        _pattern_ci = re.compile(
            r"\b(" + "|".join(re.escape(c) for c in normal) + r")\b",
            re.IGNORECASE,
        )
        _pattern_cs = re.compile(r"\b(" + "|".join(re.escape(c) for c in homo) + r")\b")
    return _pattern_ci, _pattern_cs


def _match_tickers(text: str) -> List[str]:
    if not text:
        return []
    pat_ci, pat_cs = _get_patterns()
    found = {m.group(1).upper() for m in pat_ci.finditer(text)}
    found |= {m.group(1) for m in pat_cs.finditer(text)}
    return sorted(found)


def _strip_html(raw: str) -> str:
    txt = re.sub(r"<!--.*?-->", " ", raw, flags=re.S)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html_lib.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


# --------------------------------------------------------------------- CNBC
def _fetch_cnbc() -> List[Dict[str, str]]:
    """Ambil item RSS CNBC Indonesia: {title, url, summary, published_at}."""
    items: List[Dict[str, str]] = []
    seen_urls = set()
    for feed_url in CNBC_FEEDS:
        try:
            with httpx.Client(timeout=HTTP_TIMEOUT, trust_env=False, follow_redirects=True) as client:
                resp = client.get(feed_url, headers=HTTP_HEADERS)
                resp.raise_for_status()
            root = ET.fromstring(resp.content)
        except Exception as exc:
            logger.warning(f"[BERITA] CNBC feed gagal ({feed_url}): {exc}")
            continue
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            desc = _strip_html(item.findtext("description") or "")
            if not title or not link or link in seen_urls:
                continue
            seen_urls.add(link)
            try:
                dt = datetime.strptime(pub, "%a, %d %b %Y %H:%M:%S %z")
                published = dt.astimezone(WIB).isoformat()
            except Exception:
                published = datetime.now(WIB).isoformat()
            items.append({"title": title, "url": link, "summary": desc,
                          "published_at": published})
    logger.info(f"[BERITA] CNBC: {len(items)} item mentah terbaca.")
    return items


# --------------------------------------------------------------- EmitenNews
_REL_TIME_RE = re.compile(r"(\d+)\s*(menit|jam|hari)\s+yang\s+lalu\s*$", re.IGNORECASE)
_ANCHOR_RE = re.compile(
    r'<a[^>]+href="(https://emitennews\.com/news/[^"]+)"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)


def _fetch_emitennews() -> List[Dict[str, str]]:
    """Kikis kartu berita EmitenNews: judul + waktu relatif dari teks anchor."""
    best: Dict[str, Dict[str, str]] = {}
    for page_url in EMITENNEWS_PAGES:
        try:
            with httpx.Client(timeout=HTTP_TIMEOUT, trust_env=False, follow_redirects=True) as client:
                resp = client.get(page_url, headers=HTTP_HEADERS)
                resp.raise_for_status()
            page = resp.text
        except Exception as exc:
            logger.warning(f"[BERITA] EmitenNews gagal ({page_url}): {exc}")
            continue
        now = datetime.now(WIB)
        for url, inner in _ANCHOR_RE.findall(page):
            text = _strip_html(inner)
            m = _REL_TIME_RE.search(text)
            if not m:
                continue
            n, unit = int(m.group(1)), m.group(2).lower()
            delta = (timedelta(minutes=n) if unit == "menit"
                     else timedelta(hours=n) if unit == "jam"
                     else timedelta(days=n))
            title = text[:m.start()].strip(" -–—>")
            if len(title) < 15:
                continue
            published = (now - delta).isoformat()
            prev = best.get(url)
            if prev is None or len(title) > len(prev["title"]):
                best[url] = {"title": title, "url": url, "summary": title,
                             "published_at": published}
    items = list(best.values())
    logger.info(f"[BERITA] EmitenNews: {len(items)} item mentah terbaca.")
    return items


# -------------------------------------------------------------- penyimpanan
def load_news() -> List[Dict[str, Any]]:
    try:
        with open(NEWS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except FileNotFoundError:
        return []
    except Exception as exc:
        logger.warning(f"[BERITA] File berita rusak ({exc}); dianggap kosong.")
        return []


def _save_news(items: List[Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(NEWS_PATH), exist_ok=True)
    tmp_path = NEWS_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False)
    os.replace(tmp_path, NEWS_PATH)


def news_for_ticker(ticker: str, limit: int = 50) -> List[Dict[str, Any]]:
    """Berita satu emiten dari data/news.json, terbaru dulu."""
    code = ticker.upper().replace(".JK", "")
    mine = [it for it in load_news() if str(it.get("ticker", "")).upper() == code]
    mine.sort(key=lambda it: str(it.get("published_at", "")), reverse=True)
    return mine[:limit]


def fetch_news() -> Dict[str, Any]:
    """Satu siklus pengambilan berita dari semua sumber. Mengembalikan
    ringkasan {added, total, sources}. Tidak pernah melempar exception:
    kegagalan per sumber dicatat dan siklus tetap menyimpan yang berhasil."""
    raw_items: List[Dict[str, str]] = []
    sources: Dict[str, Any] = {}
    for name, fetcher in (("CNBC Indonesia", _fetch_cnbc), ("EmitenNews", _fetch_emitennews)):
        try:
            got = fetcher()
            sources[name] = {"ok": True, "raw": len(got)}
            raw_items.extend({**it, "source": name} for it in got)
        except Exception as exc:
            sources[name] = {"ok": False, "error": str(exc)}
            logger.error(f"[BERITA] Sumber {name} gagal total: {exc}")

    existing = load_news()
    known = {(str(it.get("url", "")), str(it.get("ticker", "")).upper()) for it in existing}
    added = 0
    for it in raw_items:
        tickers = _match_tickers(f"{it.get('title', '')} {it.get('summary', '')}")
        for code in tickers:
            key = (it["url"], code)
            if key in known:
                continue
            known.add(key)
            existing.append({
                "ticker": code,
                "title": it["title"],
                "url": it["url"],
                "source": it["source"],
                "published_at": it["published_at"],
            })
            added += 1

    cutoff = (datetime.now(WIB) - timedelta(days=RETENTION_DAYS)).isoformat()
    kept = [it for it in existing if str(it.get("published_at", "")) >= cutoff]
    kept.sort(key=lambda it: str(it.get("published_at", "")), reverse=True)
    kept = kept[:MAX_ITEMS]
    _save_news(kept)
    logger.info(f"[BERITA] Siklus selesai: +{added} entri baru, total tersimpan {len(kept)}.")
    return {"added": added, "total": len(kept), "sources": sources}

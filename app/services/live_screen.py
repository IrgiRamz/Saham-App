"""
Screening LIVE untuk Terminal Saham — seksi "Live Sekarang" (permintaan
Irgi 2026-12-07: kandidat indikator jangan hanya dari scan sore; beranda
menghitung live saat dibuka).

Berbeda total dari scan resmi:
- Scan resmi (cron Agresif 16:05 & Swing 18:00 WIB) menulis
  data/latest_scans.json dan mengirim WA. Itu TETAP sinyal resmi.
- Modul ini menghitung kualifikasi Swing (screener.run_screening, termasuk
  cek regime IHSG) dan Agresif (momentum._scan_all) terhadap data
  TradingView TERKINI saat beranda dibuka, lalu hasilnya dirender sebagai
  fragmen HTML oleh terminal.build_live_fragment(). Sifatnya SEMENTARA:
  harga masih bergerak, hasil bisa berubah sebelum penutupan.

Pengaman:
- Hasil di-cache ke data/live_screen.json (atomik) dengan TTL 5 menit;
  request dalam TTL dilayani dari cache tanpa menghitung ulang.
- Lock file (O_EXCL) mencegah dua request bersamaan menghitung dobel:
  request kedua menunggu cache segar hasil request pertama.
- Modul ini TIDAK mengirim WA dan TIDAK menulis data/latest_scans.json.
"""
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.services.momentum import _scan_all as momentum_scan_all
from app.services.screener import screener_service

logger = logging.getLogger("saham_app.live_screen")

WIB = timezone(timedelta(hours=7))
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
LIVE_PATH = os.path.join(BASE_DIR, "data", "live_screen.json")
LOCK_PATH = LIVE_PATH + ".lock"
CACHE_TTL_SECONDS = 300          # 5 menit
LOCK_STALE_SECONDS = 240         # lock lebih tua dari ini dianggap yatim
WAIT_SECONDS = 120               # batas tunggu request penunggu lock


def _now() -> datetime:
    return datetime.now(WIB)


def _load_cache() -> Optional[Dict[str, Any]]:
    try:
        with open(LIVE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _cache_fresh(data: Optional[Dict[str, Any]]) -> bool:
    if not data:
        return False
    try:
        ts = datetime.fromisoformat(str(data.get("computed_at", "")))
    except Exception:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=WIB)
    return (_now() - ts).total_seconds() < CACHE_TTL_SECONDS


def _write_cache(payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(LIVE_PATH), exist_ok=True)
    tmp_path = LIVE_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    os.replace(tmp_path, LIVE_PATH)


def _acquire_lock() -> bool:
    try:
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, _now().isoformat(timespec="seconds").encode())
        os.close(fd)
        return True
    except FileExistsError:
        try:
            if time.time() - os.path.getmtime(LOCK_PATH) > LOCK_STALE_SECONDS:
                os.remove(LOCK_PATH)
                return _acquire_lock()
        except OSError:
            pass
        return False
    except OSError:
        return False


def _release_lock() -> None:
    try:
        os.remove(LOCK_PATH)
    except OSError:
        pass


def _compute() -> Dict[str, Any]:
    """Jalankan kualifikasi Swing + Agresif terhadap data TradingView
    terkini. Format keluaran mengikuti scan_store (record_swing /
    record_agresif) agar render terminal memakai pola yang sama.
    Exception dibiarkan naik: pemanggil yang memutuskan tampilannya."""
    # --- Swing: run_screening sudah termasuk cek regime IHSG (fail-closed
    # bearish bila data IHSG tidak terverifikasi) dan Top-N sesuai settings.
    raw_swing = screener_service.run_screening()
    is_bearish = bool(raw_swing) and len(raw_swing) == 1 \
        and bool(raw_swing[0].get("is_market_bearish"))

    def _entry(s: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "ticker": s.get("ticker"),
            "close": s.get("close"),
            "sl": s.get("stop_loss"),
            "tp": s.get("take_profit"),
            "sl_percent": s.get("sl_percent"),
            "tp_percent": s.get("tp_percent"),
            "score": s.get("score"),
            "date": s.get("date"),
        }

    if is_bearish:
        # Sinyal beli resmi nol; kandidat lolos filter saham tampil sebagai
        # pantauan + peringatan IHSG anjlok (keputusan Irgi 2026-12-13).
        swing: Dict[str, Any] = {
            "signals": [], "bearish": True,
            "reason": raw_swing[0].get("reason") or "",
            "watch": [_entry(s) for s in (raw_swing[0].get("watch") or [])],
        }
    else:
        swing = {
            "signals": [_entry(s) for s in (raw_swing or [])],
            "bearish": False, "reason": "", "watch": [],
        }

    # --- Agresif: sinyal penuh + radar dari satu sapuan momentum.
    raw_signals, raw_radar = momentum_scan_all()
    agresif = {
        "signals": [{
            "ticker": c.get("ticker"),
            "close": c.get("close"),
            "change": c.get("change"),
            "sl": c.get("sl"),
            "tp1": c.get("tp1"),
            "lots": c.get("lots"),
            "risk_rp": c.get("risk_rp"),
            "position_rp": c.get("position_rp"),
        } for c in (raw_signals or [])],
        "radar": [{
            "ticker": c.get("ticker"),
            "close": c.get("close"),
            "change": c.get("change"),
            "missing": c.get("missing") or [],
        } for c in (raw_radar or [])],
    }

    return {"computed_at": _now().isoformat(timespec="seconds"),
            "swing": swing, "agresif": agresif}


def get_live_screen() -> Dict[str, Any]:
    """Hasil screening live: dari cache bila masih segar (< 5 menit),
    selain itu hitung ulang (satu penghitung saja; request lain menunggu).
    Melempar exception bila hitungan gagal dan tidak ada cache sama sekali;
    bila ada cache lama, cache lama itu yang disajikan."""
    cache = _load_cache()
    if _cache_fresh(cache):
        return cache  # type: ignore[return-value]

    if _acquire_lock():
        try:
            cache = _load_cache()
            if _cache_fresh(cache):
                return cache  # type: ignore[return-value]
            logger.info("[LIVE] Cache basi/tidak ada; menghitung screening live...")
            payload = _compute()
            _write_cache(payload)
            logger.info("[LIVE] Screening live selesai: "
                        f"{len(payload['swing']['signals'])} swing, "
                        f"{len(payload['agresif']['signals'])} agresif, "
                        f"{len(payload['agresif']['radar'])} radar.")
            return payload
        finally:
            _release_lock()

    # Request lain sedang menghitung: tunggu cache segarnya.
    deadline = time.time() + WAIT_SECONDS
    while time.time() < deadline:
        time.sleep(2)
        cache = _load_cache()
        if _cache_fresh(cache):
            return cache  # type: ignore[return-value]
    cache = _load_cache()
    if cache:
        logger.warning("[LIVE] Penunggu lock kehabisan waktu; sajikan cache lama.")
        return cache
    raise RuntimeError("Screening live sedang dihitung request lain terlalu lama.")

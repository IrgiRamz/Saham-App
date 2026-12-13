"""
Penyimpanan hasil scan terakhir untuk Terminal Saham (2026-12-06).

Setiap scan Swing (/api/v1/scan) dan scan Agresif (/api/v1/momentum) selesai,
ringkasan terstrukturnya ditulis ke data/latest_scans.json agar halaman utama
Terminal Saham bisa menampilkan seksi "Sinyal Terakhir" (permintaan Irgi
2026-12-06: daftar saham lolos kriteria scan terakhir di atas daftar berita).

Struktur file:
{
  "swing":   {"scanned_at": "<ISO WIB>", "signals": [
      {"ticker", "close", "sl", "tp", "sl_percent", "tp_percent",
       "score", "date"}],
     "bearish": bool, "reason": str,
     "watch": [bentuk sama seperti signals; hanya terisi saat bearish,
               pantauan saja BUKAN sinyal beli (keputusan Irgi 2026-12-13)]},
  "agresif": {"scanned_at": "<ISO WIB>", "signals": [
      {"ticker", "close", "change", "sl", "tp1", "lots",
       "risk_rp", "position_rp"}],
     "radar": [{"ticker", "close", "change", "missing": [...]}]}
}

Prinsip: penulisan TIDAK BOLEH menggagalkan alur utama (pengiriman WA).
Semua fungsi di sini menelan exception dan hanya mencatat warning di log.
Tulis atomik (tmp + rename), pola sama seperti news.py.
"""
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

logger = logging.getLogger("saham_app.scan_store")

WIB = timezone(timedelta(hours=7))
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
LATEST_SCANS_PATH = os.path.join(BASE_DIR, "data", "latest_scans.json")


def _now_iso() -> str:
    return datetime.now(WIB).isoformat(timespec="seconds")


def load_latest_scans() -> Dict[str, Any]:
    """Baca data/latest_scans.json; {} bila belum ada / rusak (toleran)."""
    try:
        with open(LATEST_SCANS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        logger.warning(f"[SCAN-STORE] Gagal membaca latest_scans.json: {exc}")
        return {}


def _write_section(section: str, payload: Dict[str, Any]) -> None:
    try:
        data = load_latest_scans()
        data[section] = payload
        os.makedirs(os.path.dirname(LATEST_SCANS_PATH), exist_ok=True)
        tmp_path = LATEST_SCANS_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp_path, LATEST_SCANS_PATH)
        logger.info(f"[SCAN-STORE] Hasil scan {section} tersimpan "
                    f"({payload.get('scanned_at')}).")
    except Exception as exc:
        logger.warning(f"[SCAN-STORE] Gagal menyimpan hasil scan {section}: {exc}")


def _swing_entry(s: Dict[str, Any]) -> Dict[str, Any]:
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


def record_swing(signals: List[Dict[str, Any]]) -> None:
    """Simpan hasil scan Swing. Marker bearish (silent mode) dicatat sebagai
    0 sinyal beli resmi, plus alasan regime dan daftar "watch": kandidat
    yang lolos filter saham untuk ditampilkan terminal sebagai pantauan
    dengan peringatan IHSG anjlok (keputusan Irgi 2026-12-13)."""
    try:
        is_bearish = bool(signals) and len(signals) == 1 \
            and bool(signals[0].get("is_market_bearish"))
        if is_bearish:
            payload = {
                "scanned_at": _now_iso(),
                "signals": [],
                "bearish": True,
                "reason": signals[0].get("reason") or "",
                "watch": [_swing_entry(s)
                          for s in (signals[0].get("watch") or [])],
            }
        else:
            payload = {
                "scanned_at": _now_iso(),
                "signals": [_swing_entry(s) for s in (signals or [])],
                "bearish": False,
                "reason": "",
                "watch": [],
            }
        _write_section("swing", payload)
    except Exception as exc:
        logger.warning(f"[SCAN-STORE] record_swing gagal: {exc}")


def record_agresif(signals: List[Dict[str, Any]],
                   radar: List[Dict[str, Any]]) -> None:
    """Simpan hasil scan Agresif (sinyal penuh + radar) dari momentum._scan_all."""
    try:
        sig_entries = [{
            "ticker": c.get("ticker"),
            "close": c.get("close"),
            "change": c.get("change"),
            "sl": c.get("sl"),
            "tp1": c.get("tp1"),
            "lots": c.get("lots"),
            "risk_rp": c.get("risk_rp"),
            "position_rp": c.get("position_rp"),
        } for c in (signals or [])]
        radar_entries = [{
            "ticker": c.get("ticker"),
            "close": c.get("close"),
            "change": c.get("change"),
            "missing": c.get("missing") or [],
        } for c in (radar or [])]
        _write_section("agresif", {"scanned_at": _now_iso(),
                                   "signals": sig_entries,
                                   "radar": radar_entries})
    except Exception as exc:
        logger.warning(f"[SCAN-STORE] record_agresif gagal: {exc}")

"""
Mode AGRESIF — Momentum Breakout Harian (keputusan Irgi, 2026-11-30).

Kantong eksperimen terpisah (dana Rp1 juta; keputusan Irgi 2026-11-30:
mulai dari Rp1 juta dulu, bukan Rp2 juta) di luar struktur 40/40/20.
Strategi: beli saham likuid yang menutup di/nyaris di high 1 bulan dengan
lonjakan volume dan kenaikan harian terkendali. Keputusan dari data CLOSE
(bukan intraday): scan 16:05 WIB (tepat setelah penutupan), eksekusi besok pagi. Bukan scalping.

Aturan (SPEC-AGRESIF.md):
- Harga Rp100–5.000; turnover >= Rp10 miliar (wajib likuid).
- Close >= 99% High.1M (menekan/menembus high 1 bulan).
- Change hari sinyal +2% s/d +8% (di atas itu kepanasan, skip).
- Volume >= 1,5x rata-rata 30 hari; RSI < 75.
- SL -5% (fraksi BEI); TP1 +15% jual separuh, sisa trailing -7% dari puncak;
  maks pegang 10 hari bursa.
- Sizing: risiko 2% kantong (Rp40 rb) -> posisi acuan Rp800 rb/sinyal;
  maks 2 posisi bersamaan (disiplin di sisi Irgi, sistem hanya mengingatkan).
- Rem: -10% sebulan berhenti; -20% total eksperimen selesai (jurnal via chat).
- Beli besok pagi: gap up > +3% dari close sinyal = skip; gap down < -3% = skip.
- 0 kandidat = diam (seperti swing).
- FILTER DIVIDEN (keputusan Irgi 2026-12-04, buntut sinyal ADRO yang ternyata
  breakout buruan dividen): saham yang ex-dividennya jatuh dalam 15 hari
  kalender ke depan DIBLOKIR TOTAL dari sinyal maupun radar. Daftar blokir
  di data/dividend_blocks.json, diperbarui harian dari pengumuman resmi.
"""
import json
import logging
import math
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.services.scan_store import record_agresif
from app.services.screener import (
    get_all_idx_tickers,
    round_to_idx_tick,
    to_tv_symbol,
    tv_scan,
)

logger = logging.getLogger("saham_app.momentum")

MIN_PRICE = 100
MAX_PRICE = 5000
MIN_TURNOVER = 10_000_000_000
CHANGE_MIN = 2.0
CHANGE_MAX = 8.0
RSI_MAX = 75.0
VOL_SURGE = 1.5
BREAKOUT_TOL = 0.99          # close >= 99% dari High.1M
SL_PCT = 5.0
TP1_PCT = 15.0
POSITION_RP = 400_000        # acuan posisi per sinyal (risiko 2% = Rp20 rb, SL 5%)
POCKET_RP = 1_000_000
MAX_SHOWN = 3
BATCH = 150

COLUMNS = ["close", "change", "RSI", "volume", "average_volume_30d_calc",
           "Value.Traded", "High.1M"]


def _num(row: Optional[Dict[str, Any]], key: str) -> Optional[float]:
    if not row:
        return None
    v = row.get(key)
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


RADAR_TOL = 0.97             # radar: close >= 97% High.1M
RADAR_VOL = 1.2              # radar: volume >= 1,2x rata-rata 30 hari
RADAR_CHANGE_MIN = 1.0
RADAR_CHANGE_MAX = 9.5
RADAR_RSI_MAX = 78.0
MAX_RADAR = 3

WIB = timezone(timedelta(hours=7))
DIV_BLOCK_DAYS = 15          # ex-dividen <= 15 hari kalender lagi = blokir
_BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
DIV_BLOCK_PATH = os.path.join(_BASE_DIR, "data", "dividend_blocks.json")


def _dividend_blocks() -> Dict[str, date]:
    """Daftar blokir dividen: {ticker: tanggal ex-dividen}. Diperbarui harian
    (job 15:30 WIB) dari pengumuman dividen resmi. File hilang/rusak = daftar
    kosong + peringatan di log (scan tetap jalan)."""
    try:
        with open(DIV_BLOCK_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        logger.warning("[AGRESIF] File blokir dividen tidak ada; filter nonaktif.")
        return {}
    except Exception as exc:
        logger.warning(f"[AGRESIF] File blokir dividen rusak ({exc}); filter nonaktif.")
        return {}
    out: Dict[str, date] = {}
    for t, s in (raw or {}).items():
        try:
            out[str(t).upper()] = datetime.strptime(str(s), "%Y-%m-%d").date()
        except Exception:
            continue
    return out


def _scan_all() -> (List[Dict[str, Any]], List[Dict[str, Any]]):
    """Satu sapuan: (sinyal penuh, radar nyaris lolos). Radar = lolos gerbang
    keras (harga + turnover) dan dekat di semua gerbang lain; ditampilkan
    sebagai pantauan, BUKAN sinyal beli (permintaan Irgi 2026-11-30:
    rekomendasi jangan cuma 1 nama, 2-3 nama masuk radar)."""
    # get_all_idx_tickers() mengembalikan kode SUDAH ber suffix .JK
    # (mis. "BUMI.JK"); normalkan dulu ke kode polos agar simbol TV benar.
    tickers = [str(t).upper().replace(".JK", "") for t in get_all_idx_tickers()]
    symbols = [to_tv_symbol(t + ".JK") for t in tickers]
    rows: Dict[str, Dict[str, Any]] = {}
    for i in range(0, len(symbols), BATCH):
        rows.update(tv_scan(symbols[i:i + BATCH], COLUMNS))

    blocks = _dividend_blocks()
    today = datetime.now(WIB).date()
    signals: List[Dict[str, Any]] = []
    radar: List[Dict[str, Any]] = []
    for t in tickers:
        row = rows.get(to_tv_symbol(t + ".JK"))
        close = _num(row, "close")
        change = _num(row, "change")
        rsi = _num(row, "RSI")
        vol = _num(row, "volume")
        avg30 = _num(row, "average_volume_30d_calc")
        turnover = _num(row, "Value.Traded")
        high1m = _num(row, "High.1M")
        if None in (close, change, rsi, vol, avg30, turnover, high1m):
            continue
        if not (MIN_PRICE <= close <= MAX_PRICE):
            continue
        if turnover < MIN_TURNOVER:
            continue
        if avg30 <= 0 or high1m <= 0:
            continue
        ex_div = blocks.get(t.upper())
        if ex_div is not None and today < ex_div <= today + timedelta(days=DIV_BLOCK_DAYS):
            logger.info(f"[AGRESIF] {t} diblokir: ex-dividen {ex_div} "
                        f"dalam {DIV_BLOCK_DAYS} hari (aturan Irgi 2026-12-04).")
            continue
        vol_ratio = vol / avg30
        missing: List[str] = []
        if not (CHANGE_MIN <= change <= CHANGE_MAX):
            missing.append(f"naik harian {change:+.1f}% di luar 2–8%")
        if rsi >= RSI_MAX:
            missing.append(f"RSI {rsi:.0f} kepanasan")
        if vol_ratio < VOL_SURGE:
            missing.append(f"volume baru {vol_ratio:.2f}x (perlu 1,5x)")
        if close < BREAKOUT_TOL * high1m:
            missing.append(f"belum tembus high 1 bln (perlu >= {_fmt_rp(BREAKOUT_TOL * high1m)})")
        entry = int(close)
        base = {"ticker": t.upper(), "close": entry, "change": change,
                "rsi": rsi, "turnover": turnover, "high1m": high1m,
                "vol_ratio": vol_ratio}
        if not missing:
            sl = round_to_idx_tick(entry * (1 - SL_PCT / 100))
            tp1 = round_to_idx_tick(entry * (1 + TP1_PCT / 100))
            lots = max(1, int(POSITION_RP // (entry * 100)))
            signals.append({**base,
                            "sl": sl, "tp1": tp1, "lots": lots,
                            "risk_rp": lots * 100 * (entry - sl),
                            "position_rp": lots * 100 * entry})
        elif (close >= RADAR_TOL * high1m and vol_ratio >= RADAR_VOL
              and RADAR_CHANGE_MIN <= change <= RADAR_CHANGE_MAX
              and rsi < RADAR_RSI_MAX):
            radar.append({**base, "missing": missing})
    signals.sort(key=lambda c: c["turnover"], reverse=True)
    radar.sort(key=lambda c: c["turnover"], reverse=True)
    logger.info(f"[AGRESIF] {len(signals)} sinyal penuh, {len(radar)} radar.")
    return signals[:MAX_SHOWN], radar[:MAX_RADAR]


def scan_momentum() -> List[Dict[str, Any]]:
    signals, _ = _scan_all()
    return signals


def _fmt_rp(v: float) -> str:
    return f"Rp {v:,.0f}".replace(",", ".")


def run_momentum_scan() -> Optional[str]:
    """Pesan WA mode agresif: sinyal penuh (kalau ada) + radar pantauan.
    None hanya bila sinyal DAN radar sama-sama kosong (diam)."""
    cands, radar = _scan_all()
    # Persistensi untuk Terminal Saham (seksi "Sinyal Terakhir"); kegagalan
    # menulis tidak boleh menggagalkan WA (record_agresif menelan exception).
    record_agresif(cands, radar)
    if not cands and not radar:
        logger.info("[AGRESIF] Sinyal dan radar kosong. Silent mode.")
        return None
    lines: List[str] = []
    if cands:
        lines += ["🔥 *SINYAL AGRESIF — MOMENTUM BREAKOUT* 🔥",
                  "_Kantong eksperimen Rp1 juta. Bukan sinyal swing._", ""]
        for c in cands:
            lines += [
                f"📌 *{c['ticker']}* — tutup {_fmt_rp(c['close'])} ({c['change']:+.1f}% hari ini)",
                f"   High 1 bln {_fmt_rp(c['high1m'])} | RSI {c['rsi']:.0f} | Turnover {_fmt_rp(c['turnover'])}",
                f"   🛡️ SL {_fmt_rp(c['sl'])} (-{SL_PCT:.0f}%) | 🎯 TP1 {_fmt_rp(c['tp1'])} (+{TP1_PCT:.0f}%, jual separuh, sisa trailing -7%)",
                f"   Ukuran acuan: {c['lots']} lot (±{_fmt_rp(c['position_rp'])}, risiko ±{_fmt_rp(c['risk_rp'])})",
                "",
            ]
        lines += [
            "⏰ *Beli besok pagi* di pembukaan. Gap up > +3% dari harga tutup sinyal = SKIP. Gap down < -3% = SKIP.",
            "Maks 2 posisi barengan. Maks pegang 10 hari bursa. SL tidak boleh digeser.",
            "Rem: -10% bulan ini = berhenti. -20% total = eksperimen selesai.",
            "Lapor tiap hasil trade ke chat Saham buat jurnal.",
        ]
    else:
        lines += ["📡 *RADAR AGRESIF — belum ada sinyal hari ini*",
                  "_Kantong eksperimen Rp1 juta. Nama-nama di bawah BELUM sinyal._", ""]
    if radar:
        if cands:
            lines += ["", "📡 *RADAR* (nyaris lolos, pantau besok, jangan dibeli dulu):"]
        for c in radar:
            lines += [
                f"👀 *{c['ticker']}* — tutup {_fmt_rp(c['close'])} ({c['change']:+.1f}%)",
                f"   Kurang: {'; '.join(c['missing'])}",
            ]
    return "\n".join(lines)

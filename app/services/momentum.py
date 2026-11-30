"""
Mode AGRESIF — Momentum Breakout Harian (keputusan Irgi, 2026-11-30).

Kantong eksperimen terpisah (dana Rp2 juta) di luar struktur 40/40/20.
Strategi: beli saham likuid yang menutup di/nyaris di high 1 bulan dengan
lonjakan volume dan kenaikan harian terkendali. Keputusan dari data CLOSE
(bukan intraday): scan 18:00 WIB, eksekusi besok pagi. Bukan scalping.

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
"""
import logging
import math
from typing import Any, Dict, List, Optional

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
POSITION_RP = 800_000        # acuan ukuran posisi per sinyal
POCKET_RP = 2_000_000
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


def scan_momentum() -> List[Dict[str, Any]]:
    tickers = get_all_idx_tickers()
    symbols = [to_tv_symbol(t + ".JK") for t in tickers]
    rows: Dict[str, Dict[str, Any]] = {}
    for i in range(0, len(symbols), BATCH):
        rows.update(tv_scan(symbols[i:i + BATCH], COLUMNS))

    found: List[Dict[str, Any]] = []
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
        if not (CHANGE_MIN <= change <= CHANGE_MAX):
            continue
        if rsi >= RSI_MAX:
            continue
        if avg30 <= 0 or vol < VOL_SURGE * avg30:
            continue
        if close < BREAKOUT_TOL * high1m:
            continue
        entry = int(close)
        sl = round_to_idx_tick(entry * (1 - SL_PCT / 100))
        tp1 = round_to_idx_tick(entry * (1 + TP1_PCT / 100))
        lots = max(1, int(POSITION_RP // (entry * 100)))
        found.append({
            "ticker": t.upper(), "close": entry, "change": change, "rsi": rsi,
            "turnover": turnover, "high1m": high1m,
            "sl": sl, "tp1": tp1, "lots": lots,
            "risk_rp": lots * 100 * (entry - sl),
            "position_rp": lots * 100 * entry,
        })
    found.sort(key=lambda c: c["turnover"], reverse=True)
    logger.info(f"[AGRESIF] {len(found)} kandidat momentum breakout lolos.")
    return found[:MAX_SHOWN]


def _fmt_rp(v: float) -> str:
    return f"Rp {v:,.0f}".replace(",", ".")


def run_momentum_scan() -> Optional[str]:
    """Pesan WA sinyal agresif, atau None bila tidak ada kandidat (diam)."""
    cands = scan_momentum()
    if not cands:
        logger.info("[AGRESIF] Tidak ada kandidat. Silent mode.")
        return None
    lines = ["🔥 *SINYAL AGRESIF — MOMENTUM BREAKOUT* 🔥",
             "_Kantong eksperimen Rp2 juta. Bukan sinyal swing._", ""]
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
    return "\n".join(lines)

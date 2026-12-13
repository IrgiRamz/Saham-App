"""
Terminal Saham — halaman web pertama Saham-App (disetujui Irgi 2026-12-06).

Dua halaman server-rendered, ringan, responsif HP:
- GET /               : pencarian kode saham (autocomplete 623 ticker lokal)
                        + seksi "Live Sekarang" (kandidat dihitung live saat
                        dibuka, fragmen dari GET /live-fragment, cache 5
                        menit) + seksi "Sinyal Terakhir" (hasil scan resmi
                        Swing & Agresif dari data/latest_scans.json) +
                        berita terbaru lintas emiten.
- GET /saham/{ticker} : header harga, chart widget TradingView, panel
                        Trading Plan versi SWING (rumus screener) dan versi
                        AGRESIF (rumus momentum), peringatan blokir dividen,
                        dan timeline berita emiten dari data/news.json.

Batasan v1 (lihat SPEC-WEB.md): pin berita berupa timeline di bawah chart,
bukan marker di dalam widget TradingView (widget tidak bisa digambari data
luar); reaksi harga pasca-berita belum dihitung.
"""
import html
import json
import logging
import math
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from app.services import news as news_service
from app.services.momentum import DIV_BLOCK_DAYS, _dividend_blocks
from app.services.scan_store import load_latest_scans
from app.services.screener import (
    JAKARTA_TZ,
    get_all_idx_tickers,
    round_to_idx_tick,
    to_tv_symbol,
    tv_scan,
)

logger = logging.getLogger("saham_app.terminal")

PAGE_COLUMNS = [
    "description", "close", "change", "open", "high", "low", "volume",
    "Value.Traded", "ATR", "RSI", "SMA20", "SMA50", "High.1M",
    "price_52_week_high", "average_volume_30d_calc",
]
AGRESIF_POSITION_RP = 400_000

# Tampilan berita (permintaan Irgi 2026-12-07): hanya berita 3 hari terakhir
# yang ditampilkan, awalnya ringkas; sisanya di balik tombol "Lihat
# selengkapnya". Ini murni filter tampilan — data di data/news.json tetap
# disimpan dengan retensi 30 hari oleh news.py.
NEWS_WINDOW_DAYS = 3
HOME_NEWS_SHOWN = 8
STOCK_NEWS_SHOWN = 5

_MONTHS_ID = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun",
              "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]

_CSS = """
* { box-sizing: border-box; }
body { margin: 0; font-family: -apple-system, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
       background: #f4f6f8; color: #1c2733; }
.wrap { max-width: 1080px; margin: 0 auto; padding: 16px; }
a { color: #0b62c4; text-decoration: none; }
a:hover { text-decoration: underline; }
.card { background: #fff; border: 1px solid #dde3e8; border-radius: 12px;
        padding: 16px; margin-bottom: 16px; }
h1 { font-size: 1.5rem; margin: 0 0 4px; }
h2 { font-size: 1.05rem; margin: 0 0 12px; }
.muted { color: #66788a; font-size: .85rem; }
.price { font-size: 2rem; font-weight: 700; }
.up { color: #0a8a4d; } .down { color: #c62828; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 10px; }
.stat { background: #f7f9fb; border-radius: 8px; padding: 8px 10px; }
.stat .k { font-size: .72rem; color: #66788a; text-transform: uppercase; letter-spacing: .04em; }
.stat .v { font-weight: 600; margin-top: 2px; }
.plans { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
@media (max-width: 760px) { .plans { grid-template-columns: 1fr; } }
.plan-sl { color: #c62828; font-weight: 700; }
.plan-tp { color: #0a8a4d; font-weight: 700; }
ul.check { list-style: none; padding: 0; margin: 10px 0 0; }
ul.check li { padding: 3px 0; font-size: .92rem; }
.ok { color: #0a8a4d; font-weight: 700; }
.no { color: #c62828; font-weight: 700; }
.banner { border-radius: 12px; padding: 14px 16px; margin-bottom: 16px; font-weight: 600; }
.banner-div { background: #fdecea; border: 1px solid #f3b7b1; color: #7c1d16; }
.banner-err { background: #fff4e0; border: 1px solid #f0d29a; color: #6d4c00; }
.news-item { padding: 10px 0; border-bottom: 1px solid #eef1f4; }
.news-item:last-child { border-bottom: none; }
.see-more { margin-top: 10px; padding: 9px 14px; font-size: .9rem; font-weight: 600;
            color: #0b62c4; background: #e8f0fe; border: 1px solid #c9dcfb;
            border-radius: 8px; cursor: pointer; width: 100%; }
.see-more:hover { background: #d7e6fd; }
.badge { display: inline-block; background: #e8f0fe; color: #0b62c4; border-radius: 6px;
         padding: 1px 7px; font-size: .78rem; font-weight: 700; margin-right: 6px; }
.search-box { position: relative; max-width: 520px; }
.search-box input { width: 100%; padding: 13px 14px; font-size: 1.05rem;
                    border: 1px solid #c4ced7; border-radius: 10px; }
.suggest { position: absolute; left: 0; right: 0; top: 52px; background: #fff;
           border: 1px solid #dde3e8; border-radius: 10px; max-height: 300px;
           overflow-y: auto; z-index: 10; box-shadow: 0 8px 24px rgba(0,0,0,.08); }
.suggest div { padding: 10px 14px; cursor: pointer; font-weight: 600; }
.suggest div:hover { background: #f0f5fa; }
.tv-box { height: 540px; }
@media (max-width: 760px) { .tv-box { height: 420px; } }
"""


def _esc(v: Any) -> str:
    return html.escape(str(v if v is not None else ""), quote=True)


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


def _fmt_rp(v: Optional[float]) -> str:
    if v is None:
        return "n/a"
    return "Rp " + f"{v:,.0f}".replace(",", ".")


def _fmt_pct(v: Optional[float], signed: bool = True) -> str:
    if v is None:
        return "n/a"
    return (f"{v:+.2f}%" if signed else f"{v:.2f}%")


def _fmt_dt(iso_str: str) -> str:
    try:
        dt = datetime.fromisoformat(str(iso_str))
        return f"{dt.day} {_MONTHS_ID[dt.month - 1]} {dt.year}, {dt:%H:%M} WIB"
    except Exception:
        return str(iso_str)


def _recent_news(items: List[Dict[str, Any]],
                 days: int = NEWS_WINDOW_DAYS) -> List[Dict[str, Any]]:
    """Saring item berita ke jendela `days` hari terakhir (acuan WIB),
    terbaru dulu. Item dengan published_at tak terbaca dibuang."""
    cutoff = datetime.now(JAKARTA_TZ) - timedelta(days=days)
    out: List[Dict[str, Any]] = []
    for it in items:
        try:
            dt = datetime.fromisoformat(str(it.get("published_at", "")))
        except Exception:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JAKARTA_TZ)
        if dt >= cutoff:
            out.append(it)
    out.sort(key=lambda it: str(it.get("published_at", "")), reverse=True)
    return out


def _with_see_more(rows_html: List[str], limit: int, uid: str) -> str:
    """Gabung baris berita: `limit` pertama tampil langsung, sisanya di
    wadah tersembunyi yang dibuka tombol "Lihat selengkapnya" (JS vanilla
    inline, tanpa reload). Tanpa sisa = tanpa tombol."""
    if len(rows_html) <= limit:
        return "".join(rows_html)
    extra = len(rows_html) - limit
    label = f"Lihat selengkapnya ({extra} berita lagi)"
    toggle = (
        f"<div id=\"more-{uid}\" style=\"display:none\">{''.join(rows_html[limit:])}</div>"
        f"<button type=\"button\" class=\"see-more\" data-label=\"{_esc(label)}\" "
        f"onclick=\"var d=document.getElementById('more-{uid}');"
        f"var open=d.style.display!=='none';"
        f"d.style.display=open?'none':'block';"
        f"this.textContent=open?this.dataset.label:'Tutup';\">{_esc(label)}</button>"
    )
    return "".join(rows_html[:limit]) + toggle


def known_codes() -> List[str]:
    return sorted({str(t).upper().replace(".JK", "") for t in get_all_idx_tickers()})


def is_known_ticker(ticker: str) -> bool:
    return ticker.upper().replace(".JK", "") in set(known_codes())


def _page(title: str, body: str) -> str:
    return (f"<!DOCTYPE html><html lang=\"id\"><head><meta charset=\"utf-8\">"
            f"<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>{_esc(title)}</title><style>{_CSS}</style></head>"
            f"<body><div class=\"wrap\">{body}</div></body></html>")


# ------------------------------------------------------------------ beranda
def _scan_signal_row(code: str, inner: str) -> str:
    return (f"<div class=\"news-item\"><a class=\"badge\" href=\"/saham/{_esc(code)}\">"
            f"{_esc(code)}</a>{inner}</div>")


def _swing_signal_rows(entries: List[Dict[str, Any]]) -> str:
    rows = []
    for s in entries:
        rows.append(_scan_signal_row(s.get("ticker", ""),
            f"Tutup {_fmt_rp(s.get('close'))} · "
            f"SL <span class=\"plan-sl\">{_fmt_rp(s.get('sl'))}</span> · "
            f"TP <span class=\"plan-tp\">{_fmt_rp(s.get('tp'))}</span>"))
    return "".join(rows)


def _swing_bearish_html(swing: Dict[str, Any]) -> str:
    """Regime IHSG buruk: 0 sinyal beli resmi, tetapi kandidat yang lolos
    filter saham tetap ditampilkan sebagai pantauan + peringatan
    "IHSG anjlok / di luar regime" (keputusan Irgi 2026-12-13)."""
    reason = _esc(swing.get("reason", ""))
    reason_txt = f" ({reason})" if reason else ""
    out = (f"<p class=\"muted\">⚠️ IHSG anjlok / di luar regime{reason_txt} · "
           f"0 sinyal beli resmi, Swing silent mode.</p>")
    watch = swing.get("watch") or []
    if watch:
        out += ("<p style=\"margin:12px 0 4px\"><b>👀 Pantauan Swing</b> "
                "<span class=\"muted\">lolos filter saham, BUKAN sinyal beli</span></p>"
                + _swing_signal_rows(watch))
    else:
        out += "<p class=\"muted\">0 kandidat lolos filter saham juga.</p>"
    return out


def _latest_scans_html() -> str:
    """Seksi "Sinyal Terakhir" di beranda (permintaan Irgi 2026-12-06):
    hasil scan Swing + Agresif terakhir dari data/latest_scans.json.
    File belum ada / kedua grup kosong = seksi tidak ditampilkan."""
    data = load_latest_scans()
    if not data:
        return ""
    groups: List[str] = []

    swing = data.get("swing") or {}
    if swing:
        if swing.get("bearish"):
            sw_rows = _swing_bearish_html(swing)
        else:
            sigs = swing.get("signals") or []
            sw_rows = (_swing_signal_rows(sigs) if sigs else
                       "<p class=\"muted\">0 sinyal pada scan terakhir.</p>")
        groups.append(
            f"<p style=\"margin:14px 0 4px\"><b>📊 Swing</b> "
            f"<span class=\"muted\">scan terakhir: {_esc(_fmt_dt(swing.get('scanned_at', '')))}</span></p>"
            f"{sw_rows}")

    agresif = data.get("agresif") or {}
    if agresif:
        sigs = agresif.get("signals") or []
        if sigs:
            rows = []
            for s in sigs:
                rows.append(_scan_signal_row(s.get("ticker", ""),
                    f"Tutup {_fmt_rp(s.get('close'))} ({_fmt_pct(s.get('change'))}) · "
                    f"SL <span class=\"plan-sl\">{_fmt_rp(s.get('sl'))}</span> · "
                    f"TP1 <span class=\"plan-tp\">{_fmt_rp(s.get('tp1'))}</span> · "
                    f"{_esc(s.get('lots', ''))} lot"))
            ag_rows = "".join(rows)
        else:
            ag_rows = "<p class=\"muted\">0 sinyal pada scan terakhir.</p>"
        radar = agresif.get("radar") or []
        radar_html = ""
        if radar:
            rows = []
            for r in radar:
                kurang = "; ".join(str(m) for m in (r.get("missing") or []))
                rows.append(_scan_signal_row(r.get("ticker", ""),
                    f"Tutup {_fmt_rp(r.get('close'))} ({_fmt_pct(r.get('change'))})"
                    f"<div class=\"muted\">Kurang: {_esc(kurang)}</div>"))
            radar_html = ("<p style=\"margin:12px 0 4px\"><b>📡 Radar</b> "
                          "<span class=\"muted\">pantauan saja, BUKAN sinyal beli</span></p>"
                          + "".join(rows))
        groups.append(
            f"<p style=\"margin:14px 0 4px\"><b>🔥 Agresif</b> "
            f"<span class=\"muted\">scan terakhir: {_esc(_fmt_dt(agresif.get('scanned_at', '')))}</span></p>"
            f"{ag_rows}{radar_html}")

    if not groups:
        return ""
    return (f"<div class=\"card\"><h2>🎯 Sinyal Terakhir</h2>"
            f"{''.join(groups)}</div>")


def build_live_fragment() -> str:
    """Fragmen HTML seksi "Live Sekarang" untuk GET /live-fragment
    (permintaan Irgi 2026-12-07): kandidat Swing + Agresif dihitung LIVE
    saat beranda dibuka (cache 5 menit di live_screen), dengan label waktu
    hitung. Hasil SEMENTARA — sinyal resmi tetap scan 16:05 & 18:00.
    Gagal hitung (mis. TradingView tak terjangkau) = pesan sopan, bukan 500."""
    from app.services.live_screen import get_live_screen
    try:
        data = get_live_screen()
    except Exception as exc:
        logger.warning(f"[WEB] Screening live gagal: {exc}")
        return ("<p class=\"muted\">⚠️ Hitungan live sedang tidak bisa "
                "dijalankan (sumber data pasar tidak terjangkau). Coba "
                "muat ulang beberapa saat lagi — sinyal resmi tetap tampil "
                "di seksi Sinyal Terakhir di bawah.</p>")

    try:
        jam = f"{datetime.fromisoformat(str(data.get('computed_at', ''))):%H:%M}"
    except Exception:
        jam = "?"
    parts: List[str] = [
        f"<p class=\"muted\">Live per {_esc(jam)} WIB — hasil sementara dari "
        f"data pasar terkini. Sinyal resmi tetap hasil scan Agresif 16:05 "
        f"&amp; Swing 18:00 WIB.</p>"
    ]

    swing = data.get("swing") or {}
    if swing.get("bearish"):
        parts.append(
            "<p style=\"margin:14px 0 4px\"><b>📊 Swing</b></p>"
            + _swing_bearish_html(swing))
    else:
        sigs = swing.get("signals") or []
        sw_rows = (_swing_signal_rows(sigs) if sigs else
                   "<p class=\"muted\">0 kandidat lolos filter Swing saat ini.</p>")
        parts.append(
            f"<p style=\"margin:14px 0 4px\"><b>📊 Swing</b></p>{sw_rows}")

    agresif = data.get("agresif") or {}
    sigs = agresif.get("signals") or []
    if sigs:
        rows = []
        for s in sigs:
            rows.append(_scan_signal_row(s.get("ticker", ""),
                f"Tutup {_fmt_rp(s.get('close'))} ({_fmt_pct(s.get('change'))}) · "
                f"SL <span class=\"plan-sl\">{_fmt_rp(s.get('sl'))}</span> · "
                f"TP1 <span class=\"plan-tp\">{_fmt_rp(s.get('tp1'))}</span> · "
                f"{_esc(s.get('lots', ''))} lot"))
        ag_rows = "".join(rows)
    else:
        ag_rows = "<p class=\"muted\">0 sinyal Agresif saat ini.</p>"
    radar = agresif.get("radar") or []
    radar_html = ""
    if radar:
        rows = []
        for r in radar:
            kurang = "; ".join(str(m) for m in (r.get("missing") or []))
            rows.append(_scan_signal_row(r.get("ticker", ""),
                f"Tutup {_fmt_rp(r.get('close'))} ({_fmt_pct(r.get('change'))})"
                f"<div class=\"muted\">Kurang: {_esc(kurang)}</div>"))
        radar_html = ("<p style=\"margin:12px 0 4px\"><b>📡 Radar</b> "
                      "<span class=\"muted\">pantauan saja, BUKAN sinyal beli</span></p>"
                      + "".join(rows))
    parts.append(
        f"<p style=\"margin:14px 0 4px\"><b>🔥 Agresif</b></p>{ag_rows}{radar_html}")

    return "".join(parts)


def build_home_page() -> str:
    codes = known_codes()
    latest = _recent_news(news_service.load_news())
    news_html = ""
    if latest:
        rows = []
        for it in latest:
            code = _esc(it.get("ticker", ""))
            rows.append(
                f"<div class=\"news-item\"><a class=\"badge\" href=\"/saham/{code}\">{code}</a>"
                f"<a href=\"{_esc(it.get('url', ''))}\" target=\"_blank\" rel=\"noopener\">{_esc(it.get('title', ''))}</a>"
                f"<div class=\"muted\">{_esc(it.get('source', ''))} · {_esc(_fmt_dt(it.get('published_at', '')))}</div></div>"
            )
        news_html = _with_see_more(rows, HOME_NEWS_SHOWN, "home")
    else:
        news_html = "<p class=\"muted\">Tidak ada berita dalam 3 hari terakhir.</p>"
    body = f"""
    <div class="card">
      <h1>📈 Terminal Saham</h1>
      <p class="muted">Cari kode saham BEI untuk melihat chart, trading plan (Swing &amp; Agresif), dan berita emitennya.</p>
      <div class="search-box">
        <input id="q" type="text" placeholder="Ketik kode saham, mis. ADRO" autocomplete="off">
        <div class="suggest" id="suggest" style="display:none"></div>
      </div>
      <p class="muted">{len(codes)} emiten terdaftar.</p>
    </div>
    <div class="card">
      <h2>⚡ Live Sekarang</h2>
      <div id="live-box"><p class="muted">Menghitung sinyal live...</p></div>
    </div>
    {_latest_scans_html()}
    <div class="card">
      <h2>📰 Berita Terbaru</h2>
      {news_html}
    </div>
    <script>
      const CODES = {json.dumps(codes)};
      const q = document.getElementById('q'), box = document.getElementById('suggest');
      function go(code) {{ window.location = '/saham/' + code; }}
      q.addEventListener('input', () => {{
        const v = q.value.trim().toUpperCase();
        if (!v) {{ box.style.display = 'none'; return; }}
        const hits = CODES.filter(c => c.includes(v)).slice(0, 12);
        if (!hits.length) {{ box.style.display = 'none'; return; }}
        box.innerHTML = hits.map(c => '<div data-code="' + c + '">' + c + '</div>').join('');
        box.style.display = 'block';
        box.querySelectorAll('div').forEach(d => d.addEventListener('click', () => go(d.dataset.code)));
      }});
      q.addEventListener('keydown', (e) => {{
        if (e.key === 'Enter') {{
          const v = q.value.trim().toUpperCase();
          const exact = CODES.find(c => c === v) || CODES.find(c => c.includes(v));
          if (exact) go(exact);
        }}
      }});
      document.addEventListener('click', (e) => {{ if (!e.target.closest('.search-box')) box.style.display = 'none'; }});
      fetch('/live-fragment')
        .then(r => r.text())
        .then(h => {{ document.getElementById('live-box').innerHTML = h; }})
        .catch(() => {{ document.getElementById('live-box').innerHTML = '<p class="muted">Gagal memuat hitungan live. Sinyal resmi ada di seksi Sinyal Terakhir di bawah.</p>'; }});
    </script>
    """
    return _page("Terminal Saham", body)


def build_not_found_page(ticker: str) -> str:
    body = f"""
    <div class="card">
      <h1>404 — Saham tidak ditemukan</h1>
      <p>Kode <b>{_esc(ticker.upper())}</b> tidak ada di daftar emiten BEI yang tercatat.</p>
      <p><a href="/">← Kembali ke pencarian</a></p>
    </div>
    """
    return _page("Tidak ditemukan — Terminal Saham", body)


# ------------------------------------------------------------- halaman saham
def _checklist(items: List[tuple]) -> str:
    lis = []
    for ok, label in items:
        mark = "<span class=\"ok\">✓</span>" if ok else "<span class=\"no\">✗</span>"
        lis.append(f"<li>{mark} {_esc(label)}</li>")
    return "<ul class=\"check\">" + "".join(lis) + "</ul>"


def _swing_plan(row: Dict[str, Any], close: float) -> str:
    atr = _num(row, "ATR") or close * 0.025
    raw_sl_pct = -(1.2 * atr / close) if close else -0.02
    sl_pct = max(-0.045, min(-0.020, raw_sl_pct))
    sl = round_to_idx_tick(close * (1 + sl_pct))
    tp = round_to_idx_tick(close + 2.4 * atr)
    sl_real = ((sl - close) / close) * 100 if close else 0.0
    tp_real = ((tp - close) / close) * 100 if close else 0.0
    rrr = (tp_real / abs(sl_real)) if sl_real else 0.0

    turnover = _num(row, "Value.Traded")
    if turnover is None:
        vol = _num(row, "volume") or 0.0
        turnover = close * vol
    ma20, ma50, rsi = _num(row, "SMA20"), _num(row, "SMA50"), _num(row, "RSI")
    high52 = _num(row, "price_52_week_high")
    if high52 is None or high52 <= close:
        room_ok, room_label = True, "Ruang ke high 52 mgg ≥ 3% (breakout / di atas high)"
    else:
        room = (high52 - close) / close * 100
        room_ok = room >= 3.0
        room_label = f"Ruang ke high 52 mgg {room:.1f}% (perlu ≥ 3%)"
    checks = [
        (close >= 100, f"Harga ≥ Rp100 ({_fmt_rp(close)})"),
        (turnover >= 3_000_000_000, f"Turnover ≥ Rp3 M ({_fmt_rp(turnover)})"),
        (ma20 is not None and ma50 is not None and close > ma20 > ma50,
         f"Tren Close > MA20 > MA50 ({_fmt_rp(close)} > {_fmt_rp(ma20)} > {_fmt_rp(ma50)})"),
        (rsi is not None and 42 <= rsi <= 56, f"RSI 42–56 ({rsi:.1f})" if rsi is not None else "RSI n/a"),
        (room_ok, room_label),
    ]
    passed = all(ok for ok, _ in checks)
    verdict = "✅ LOLOS semua filter swing" if passed else "Belum lolos semua filter swing"
    return f"""
    <div class="card">
      <h2>🎯 Trading Plan — SWING</h2>
      <div class="grid">
        <div class="stat"><div class="k">Entry (Close)</div><div class="v">{_fmt_rp(close)}</div></div>
        <div class="stat"><div class="k">Stop Loss</div><div class="v plan-sl">{_fmt_rp(sl)} ({sl_real:.1f}%)</div></div>
        <div class="stat"><div class="k">Target Profit</div><div class="v plan-tp">{_fmt_rp(tp)} (+{tp_real:.1f}%)</div></div>
        <div class="stat"><div class="k">Risk : Reward</div><div class="v">1 : {rrr:.1f}</div></div>
      </div>
      <p style="margin:10px 0 0"><b>{verdict}</b></p>
      {_checklist(checks)}
    </div>"""


def _agresif_plan(row: Dict[str, Any], close: float) -> str:
    entry = int(close)
    sl = round_to_idx_tick(entry * 0.95)
    tp1 = round_to_idx_tick(entry * 1.15)
    lots = max(1, int(AGRESIF_POSITION_RP // (entry * 100))) if entry > 0 else 0
    position_rp = lots * 100 * entry
    risk_rp = lots * 100 * (entry - sl)
    change = _num(row, "change")
    rsi = _num(row, "RSI")
    vol = _num(row, "volume") or 0.0
    avg30 = _num(row, "average_volume_30d_calc") or 0.0
    high1m = _num(row, "High.1M")
    vol_ratio = (vol / avg30) if avg30 > 0 else 0.0
    checks = [
        (high1m is not None and close >= 0.99 * high1m,
         f"Breakout: close ≥ 99% high 1 bln ({_fmt_rp(close)} vs {_fmt_rp(high1m)})"),
        (vol_ratio >= 1.5, f"Volume ≥ 1,5x rata-rata 30 hari ({vol_ratio:.2f}x)"),
        (change is not None and 2.0 <= change <= 8.0,
         f"Change hari ini 2–8% ({_fmt_pct(change)})"),
        (rsi is not None and rsi < 75, f"RSI < 75 ({rsi:.1f})" if rsi is not None else "RSI n/a"),
    ]
    passed = all(ok for ok, _ in checks)
    verdict = "🔥 Status: SINYAL breakout penuh" if passed else "Status: belum memenuhi syarat breakout"
    return f"""
    <div class="card">
      <h2>🔥 Trading Plan — AGRESIF</h2>
      <div class="grid">
        <div class="stat"><div class="k">Entry (Close)</div><div class="v">{_fmt_rp(entry)}</div></div>
        <div class="stat"><div class="k">Stop Loss (-5%)</div><div class="v plan-sl">{_fmt_rp(sl)}</div></div>
        <div class="stat"><div class="k">TP1 (+15%)</div><div class="v plan-tp">{_fmt_rp(tp1)}</div></div>
        <div class="stat"><div class="k">Ukuran Acuan</div><div class="v">{lots} lot (±{_fmt_rp(position_rp)})</div></div>
        <div class="stat"><div class="k">Risiko per Trade</div><div class="v">±{_fmt_rp(risk_rp)}</div></div>
      </div>
      <p style="margin:10px 0 0"><b>{verdict}</b></p>
      {_checklist(checks)}
    </div>"""


def build_stock_page(ticker: str) -> str:
    code = ticker.upper().replace(".JK", "")
    symbol = to_tv_symbol(code + ".JK")
    row: Optional[Dict[str, Any]] = None
    err_banner = ""
    try:
        rows = tv_scan([symbol], PAGE_COLUMNS)
        row = rows.get(symbol)
    except Exception as exc:
        logger.warning(f"[WEB] tv_scan gagal untuk {code}: {exc}")
    if row is None and not err_banner:
        err_banner = ("<div class=\"banner banner-err\">⚠️ Data pasar saham ini sedang tidak "
                      "tersedia dari TradingView. Chart dan berita di bawah tetap ditampilkan.</div>")

    # ---- header
    if row:
        name = row.get("description") or code
        close = _num(row, "close")
        change = _num(row, "change")
        chg_cls = "up" if (change or 0) >= 0 else "down"
        vol = _num(row, "volume")
        rsi_val = _num(row, "RSI")
        turnover = _num(row, "Value.Traded")
        if turnover is None and close is not None and vol is not None:
            turnover = close * vol
        header = f"""
        <div class="card">
          <h1>{_esc(code)} <span class="muted" style="font-size:1rem">{_esc(name)}</span></h1>
          <div class="price">{_fmt_rp(close)} <span class="{chg_cls}" style="font-size:1.2rem">{_fmt_pct(change)}</span></div>
          <div class="grid" style="margin-top:12px">
            <div class="stat"><div class="k">Open</div><div class="v">{_fmt_rp(_num(row, 'open'))}</div></div>
            <div class="stat"><div class="k">High</div><div class="v">{_fmt_rp(_num(row, 'high'))}</div></div>
            <div class="stat"><div class="k">Low</div><div class="v">{_fmt_rp(_num(row, 'low'))}</div></div>
            <div class="stat"><div class="k">Volume</div><div class="v">{f"{(vol / 100):,.0f} lot" if vol is not None else "n/a"}</div></div>
            <div class="stat"><div class="k">Turnover</div><div class="v">{_fmt_rp(turnover)}</div></div>
            <div class="stat"><div class="k">RSI(14)</div><div class="v">{f"{rsi_val:.1f}" if rsi_val is not None else "n/a"}</div></div>
            <div class="stat"><div class="k">ATR(14)</div><div class="v">{_fmt_rp(_num(row, 'ATR'))}</div></div>
          </div>
        </div>"""
    else:
        close = None
        header = f"<div class=\"card\"><h1>{_esc(code)}</h1></div>"

    # ---- peringatan dividen
    div_banner = ""
    ex_div = _dividend_blocks().get(code)
    if ex_div is not None:
        today = datetime.now(JAKARTA_TZ).date()
        if today < ex_div <= today + timedelta(days=DIV_BLOCK_DAYS):
            div_banner = (f"<div class=\"banner banner-div\">🚫 PERINGATAN DIVIDEN: {code} ex-dividen "
                          f"pada {ex_div.day} {_MONTHS_ID[ex_div.month - 1]} {ex_div.year} "
                          f"({(ex_div - today).days} hari lagi). Mode Agresif MEMBLOKIR saham ini "
                          f"karena harga rawan turun mekanis setelah ex-date.</div>")

    # ---- chart widget
    widget_cfg = json.dumps({
        "autosize": True, "symbol": symbol, "interval": "D",
        "timezone": "Asia/Jakarta", "theme": "light", "style": "1",
        "locale": "id", "allow_symbol_change": False, "calendar": False,
        "support_host": "https://www.tradingview.com",
    })
    chart = f"""
    <div class="card" style="padding:8px">
      <div class="tradingview-widget-container tv-box">
        <div class="tradingview-widget-container__widget" style="height:100%;width:100%"></div>
        <script type="text/javascript" src="https://s3.tradingview.com/external-embedding/embed-widget-advanced-chart.js" async>{widget_cfg}</script>
      </div>
    </div>"""

    # ---- trading plan
    plans = ""
    if row and close:
        plans = f"<div class=\"plans\">{_swing_plan(row, close)}{_agresif_plan(row, close)}</div>"

    # ---- timeline berita (jendela 3 hari terakhir + see more)
    items = _recent_news(news_service.news_for_ticker(code))
    if items:
        rows_html = []
        for it in items:
            rows_html.append(
                f"<div class=\"news-item\"><a href=\"{_esc(it.get('url', ''))}\" target=\"_blank\" rel=\"noopener\">{_esc(it.get('title', ''))}</a>"
                f"<div class=\"muted\">{_esc(it.get('source', ''))} · {_esc(_fmt_dt(it.get('published_at', '')))}</div></div>"
            )
        news_html = _with_see_more(rows_html, STOCK_NEWS_SHOWN, "stock")
    else:
        news_html = "<p class=\"muted\">Tidak ada berita dalam 3 hari terakhir.</p>"
    news_card = f"<div class=\"card\"><h2>📰 Berita {_esc(code)}</h2>{news_html}</div>"

    body = (f"<p><a href=\"/\">← Cari saham lain</a></p>"
            f"{err_banner}{div_banner}{header}{chart}{plans}{news_card}")
    return _page(f"{code} — Terminal Saham", body)

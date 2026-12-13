import logging
from datetime import datetime
from typing import Optional
from fastapi import FastAPI, Header, HTTPException, BackgroundTasks, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.config import settings
from app.services.screener import screener_service
from app.services.scalper import run_scalp_scan, build_scalp_reminder
from app.services.accumulator import build_accumulation_report
from app.services.momentum import run_momentum_scan
from app.services.scan_store import record_swing
from app.services.notifier import notifier_service
from app.services.news import fetch_news
from app.services.terminal import build_home_page, build_live_fragment, build_not_found_page, build_stock_page, is_known_ticker

# Logging Setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("saham_app.main")

app = FastAPI(
    title="Saham App - BEI Swing Trading Signal Detector",
    description="MVP Service untuk mendeteksi sinyal Swing Trading saham IDX & notifikasi via GoWA",
    version="1.0.0"
)

class ScanResponse(BaseModel):
    status: str
    message: str
    timestamp: str

class TestWARequest(BaseModel):
    phone: Optional[str] = None
    message: Optional[str] = "Tes koneksi GoWA dari Saham App"

def verify_cron_key(x_cron_key: Optional[str]):
    """Fail-closed: tanpa SECRET_CRON_KEY terkonfigurasi di .env, semua request ditolak."""
    if not settings.SECRET_CRON_KEY or not x_cron_key or x_cron_key != settings.SECRET_CRON_KEY:
        logger.warning("Percobaan akses tanpa X-Cron-Key yang valid.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Header 'X-Cron-Key' tidak valid atau tidak disertakan."
        )

async def process_stock_scan_background():
    """
    Background task untuk meloloskan screening dan mengirimkan notifikasi ke GoWA.
    Menggunakan Silent Mode jika IHSG Bearish atau 0 Sinyal.
    """
    logger.info("Background task scan saham dimulai.")
    try:
        signals = screener_service.run_screening()

        # Persistensi untuk Terminal Saham (seksi "Sinyal Terakhir"); dicatat
        # untuk SEMUA hasil scan (termasuk bearish/0 sinyal) dan kegagalannya
        # tidak boleh menggagalkan alur WA di bawah.
        record_swing(signals)

        # Check 1: Market Regime IHSG Bearish (Silent Exit - Tidak Kirim Pesan WA).
        # Kandidat pantauan di marker sudah dicatat record_swing untuk terminal.
        if signals and len(signals) == 1 and signals[0].get("is_market_bearish"):
            logger.info("[INFO] Kondisi IHSG bearish/berisiko. Silent mode sinyal beli aktif (tidak ada notifikasi dikirim); kandidat pantauan tercatat untuk terminal.")
            return

        # Check 2: 0 Sinyal Kualifikasi (Silent Exit - Tidak Kirim Pesan WA)
        if not signals:
            logger.info("[INFO] Tidak ada saham yang memenuhi kriteria Swing hari ini. Silent mode aktif (tidak ada notifikasi dikirim).")
            return

        # Check 3: Sinyal Terkualifikasi Ditemukan -> Pengiriman Notifikasi WA
        logger.info(f"Mengirimkan {len(signals)} notifikasi sinyal ke WhatsApp...")
        for sig in signals:
            # RRR dihitung dari level aktual (setelah pembulatan tick & clamping),
            # bukan diklaim hardcoded — angka di pesan harus sama dengan yang diverifikasi kode.
            rrr = (sig['tp_percent'] / abs(sig['sl_percent'])) if sig.get('sl_percent') else 0.0
            resistance_line = ""
            if sig.get('resistance'):
                resistance_line = f"- Resistance (High 52 Minggu): Rp {sig['resistance']:,.0f} (ruang naik {sig.get('resistance_room_pct', 0):.1f}%)\n"
            fundamental_line = f"- Fundamental: {sig.get('fundamental_status', 'tidak terverifikasi')}\n"
            msg = (
                f"🚨 *SINYAL SWING TRADING BEI (TOP 3)* 🚨\n\n"
                f"📌 *Ticker:* {sig['ticker']}\n"
                f"⭐ *Skor Kualitas:* {sig['score']} / 100\n"
                f"💵 *Harga Masuk (Close):* Rp {sig['close']:,.0f}\n"
                f"⚡ *Volatilitas (ATR 14):* {sig['atr']:,.0f} poin\n"
                f"💰 *Turnover Harian:* Rp {sig['turnover']/1e9:.2f} Miliar\n\n"
                f"📊 *Indikator Technical:*\n"
                f"- Trend: Close (Rp {sig['close']:,.0f}) > MA20 (Rp {sig['ma20']:,.0f}) > MA50 (Rp {sig['ma50']:,.0f})\n"
                f"- RSI(14): {sig['rsi14']:.2f} (Syarat Lolos: 42-56)\n"
                f"- Volume Trend: Rata-rata Vol 10 hari ({sig['vol_ma5']/100:,.0f} lot) > Rata-rata Vol 30 hari ({sig['vol_ma20']/100:,.0f} lot)\n"
                f"{resistance_line}"
                f"{fundamental_line}\n"
                f"🎯 *Plan Trading:*\n"
                f"- 🛡️ *Stop Loss:* Rp {sig['stop_loss']:,.0f} ({sig['sl_percent']:.1f}%)\n"
                f"- 🚀 *Target Profit:* Rp {sig['take_profit']:,.0f} (+{sig['tp_percent']:.1f}%)\n"
                f"- ⚖️ *Risk/Reward Ratio Aktual:* 1 : {rrr:.1f}\n\n"
                f"⚠️ *Validasi Pagi 09:15 WAJIB:* batalkan bila gap up > +2.5% atau gap down < -2.0%.\n"
                f"⏰ *Tanggal Data:* {sig['date']}"
            )
            
            await notifier_service.send_message(message=msg)
            
        logger.info(f"Background task selesai. {len(signals)} notifikasi diproses.")
    except Exception as exc:
        logger.error(f"Error pada process_stock_scan_background: {exc}")

async def process_scalp_scan_background():
    """
    Background task Mode SCALPING (intraday). Terpisah total dari mode Swing:
    sinyal hanya dikirim pada jendela sesi BEI, maks 3/hari, dan pesan WA-nya
    berlabel MODE SCALPING dengan peringatan wajib tutup posisi hari yang sama.
    Tidak ada kandidat / di luar sesi = diam (tanpa WA), sama seperti swing.
    """
    logger.info("Background task scalp scan dimulai.")
    try:
        signals = run_scalp_scan()
        if not signals:
            return
        logger.info(f"[SCALP] Mengirimkan {len(signals)} notifikasi scalping ke WhatsApp...")
        for sig in signals:
            vwap_line = f"- VWAP Intraday: Rp {sig['vwap']:,.0f} (harga di atas VWAP)\n" if sig.get('vwap') else ""
            msg = (
                f"⚡ *SINYAL SCALPING BEI (INTRADAY)* ⚡\n"
                f"_MODE SCALPING, bukan swing. Wajib tutup posisi hari ini sebelum 15:30, JANGAN diinapkan._\n\n"
                f"📌 *Ticker:* {sig['ticker']}\n"
                f"⭐ *Skor Momentum:* {sig['score']} / 100\n"
                f"💵 *Harga Sinyal:* Rp {sig['close']:,.0f} (pukul {sig['time']} WIB)\n"
                f"📈 *Naik Hari Ini:* +{sig['change_pct']:.1f}% (dari open +{sig['change_from_open_pct']:.1f}%)\n"
                f"💰 *Turnover Intraday:* Rp {sig['turnover']/1e9:.1f} Miliar\n"
                f"{vwap_line}\n"
                f"🎯 *Plan Scalping:*\n"
                f"- 🛡️ *Stop Loss:* Rp {sig['stop_loss']:,.0f} ({sig['sl_percent']:.1f}%)\n"
                f"- 🚀 *Target 1:* Rp {sig['tp1']:,.0f} (+{sig['tp1_percent']:.1f}%)\n"
                f"- 🚀 *Target 2:* Rp {sig['tp2']:,.0f} (+{sig['tp2_percent']:.1f}%)\n\n"
                f"⚠️ *Aturan mode ini:* SL jangan digeser, kena SL = keluar. Semua posisi scalp ditutup sebelum pasar tutup, untung maupun rugi.\n"
                f"⏰ *Waktu Sinyal:* {sig['time']} WIB (hari bursa berjalan)"
            )
            await notifier_service.send_message(message=msg)
        logger.info(f"[SCALP] Background task selesai. {len(signals)} notifikasi diproses.")
    except Exception as exc:
        logger.error(f"Error pada process_scalp_scan_background: {exc}")

async def process_accumulation_background(force: bool = False):
    """Laporan bulanan Mode Akumulasi (Value + Dividen). Dipanggil cron
    tanggal 28-31 jam 10:00 WIB; gerbang hari kerja terakhir bulan + anti
    dobel ditegakkan di build_accumulation_report(). Berbeda dengan swing,
    laporan ini selalu terkirim pada hari jadwal (termasuk 0 kandidat)."""
    try:
        msg = build_accumulation_report(force=force)
        if not msg:
            logger.info("[AKUMULASI] Bukan hari jadwal / sudah terkirim bulan ini. Diam.")
            return
        await notifier_service.send_message(message=msg)
        logger.info("[AKUMULASI] Laporan bulanan terkirim.")
    except Exception as exc:
        logger.error(f"Error pada process_accumulation_background: {exc}")

async def process_momentum_background():
    """Scan Mode AGRESIF (momentum breakout harian). Dipanggil cron Mon-Fri
    16:05 WIB. 0 kandidat = diam (seperti swing); ada kandidat = WA terkirim."""
    try:
        msg = run_momentum_scan()
        if not msg:
            logger.info("[AGRESIF] Tidak ada sinyal. Diam.")
            return
        await notifier_service.send_message(message=msg)
        logger.info("[AGRESIF] Sinyal momentum terkirim.")
    except Exception as exc:
        logger.error(f"Error pada process_momentum_background: {exc}")

async def process_scalp_reminder_background():
    """Pengingat tutup posisi scalp 15:15 WIB. Diam bila hari ini tidak ada
    sinyal scalp terkirim atau pengingat sudah terkirim (anti dobel)."""
    try:
        msg = build_scalp_reminder()
        if not msg:
            logger.info("[SCALP] Pengingat 15:15 dilewati: tidak ada sinyal hari ini / sudah terkirim.")
            return
        await notifier_service.send_message(message=msg)
        logger.info("[SCALP] Pengingat tutup posisi terkirim.")
    except Exception as exc:
        logger.error(f"Error pada process_scalp_reminder_background: {exc}")

@app.get("/", response_class=HTMLResponse)
def read_root():
    """Terminal Saham: halaman pencarian kode saham (fitur web, 2026-12-06).
    Halaman ini publik-readonly: tidak menampilkan nomor target, URL gateway,
    atau data sensitif apa pun."""
    return build_home_page()

@app.get("/saham/{ticker}", response_class=HTMLResponse)
def stock_page(ticker: str):
    """Halaman per saham: chart TradingView, trading plan Swing + Agresif,
    peringatan dividen, dan timeline berita emiten."""
    if not is_known_ticker(ticker):
        return HTMLResponse(content=build_not_found_page(ticker), status_code=404)
    return build_stock_page(ticker)

@app.get("/live-fragment", response_class=HTMLResponse)
def live_fragment():
    """Fragmen HTML seksi "Live Sekarang" di beranda Terminal Saham
    (permintaan Irgi 2026-12-07): kandidat Swing + Agresif dihitung live
    saat beranda dibuka (cache 5 menit di live_screen). Endpoint ini TIDAK
    mengirim WA dan TIDAK mengubah data/latest_scans.json — sinyal resmi
    tetap hasil scan cron 16:05 & 18:00 WIB."""
    return build_live_fragment()

@app.get("/health")
def health_check():
    return {"status": "healthy"}

@app.post("/api/v1/test-wa")
async def test_whatsapp_connection(
    body: Optional[TestWARequest] = None,
    x_cron_key: str = Header(None, alias="X-Cron-Key")
):
    """Endpoint mandiri (Quick Test) untuk menguji koneksi & pengiriman pesan WhatsApp via GoWA.
    Dilindungi X-Cron-Key yang sama dengan endpoint scan — tanpa ini siapa pun
    bisa memakai gateway untuk mengirim WA ke nomor mana pun."""
    verify_cron_key(x_cron_key)
    phone = (body.phone if body and body.phone else None) or settings.GOWA_TARGET_PHONE
    msg = (body.message if body and body.message else None) or "Tes koneksi GoWA dari Saham App"

    logger.info(f"Memicu test kirim pesan WA ke {phone}...")
    success = await notifier_service.send_message(message=msg, phone=phone)

    if not settings.WA_NOTIFICATIONS_ENABLED:
        return {
            "status": "skipped",
            "message": "Notifikasi WA dimatikan (WA_NOTIFICATIONS_ENABLED=false); pesan tes dilewati dan tidak dikirim ke GoWA.",
            "target_phone": phone,
            "timestamp": datetime.now().isoformat()
        }

    if success:
        return {
            "status": "success",
            "message": f"Pesan tes berhasil dikirim ke {phone} via GoWA.",
            "target_phone": phone,
            "timestamp": datetime.now().isoformat()
        }
    else:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Gagal mengirim pesan tes ke {phone}. Periksa server log untuk detail respons GoWA."
        )

@app.post("/api/v1/scan", status_code=status.HTTP_202_ACCEPTED, response_model=ScanResponse)
def trigger_stock_scan(
    background_tasks: BackgroundTasks,
    x_cron_key: str = Header(None, alias="X-Cron-Key")
):
    """
    Endpoint HTTP untuk memicu scanning saham BEI secara non-blocking via BackgroundTasks.
    Proteksi sederhana dengan Header 'X-Cron-Key'.
    """
    verify_cron_key(x_cron_key)

    background_tasks.add_task(process_stock_scan_background)

    return ScanResponse(
        status="success",
        message="Proses pemindaian saham Swing Trading dimulai di latar belakang.",
        timestamp=datetime.now().isoformat()
    )

@app.post("/api/v1/scalp", status_code=status.HTTP_202_ACCEPTED, response_model=ScanResponse)
def trigger_scalp_scan(
    background_tasks: BackgroundTasks,
    x_cron_key: str = Header(None, alias="X-Cron-Key")
):
    """
    Endpoint Mode SCALPING (intraday). Dipanggil cron tiap 15 menit pada jam
    bursa; jendela sesi, kuota harian, dan dedupe ticker ditegakkan di dalam
    run_scalp_scan() sehingga panggilan di luar sesi aman (tidak mengirim WA).
    """
    verify_cron_key(x_cron_key)

    background_tasks.add_task(process_scalp_scan_background)

    return ScanResponse(
        status="success",
        message="Proses pemindaian Scalping dimulai di latar belakang.",
        timestamp=datetime.now().isoformat()
    )

@app.post("/api/v1/accumulate", status_code=status.HTTP_202_ACCEPTED, response_model=ScanResponse)
def trigger_accumulation_report(
    background_tasks: BackgroundTasks,
    force: bool = False,
    x_cron_key: str = Header(None, alias="X-Cron-Key")
):
    """Laporan bulanan Mode Akumulasi; dipanggil cron tanggal 28-31 jam 10:00 WIB.
    Parameter force=1 hanya untuk pengujian manual (tetap wajib X-Cron-Key)."""
    verify_cron_key(x_cron_key)

    background_tasks.add_task(process_accumulation_background, force)

    return ScanResponse(
        status="success",
        message="Proses laporan Akumulasi bulanan dimulai di latar belakang.",
        timestamp=datetime.now().isoformat()
    )

@app.post("/api/v1/momentum", status_code=status.HTTP_202_ACCEPTED, response_model=ScanResponse)
def trigger_momentum_scan(
    background_tasks: BackgroundTasks,
    x_cron_key: str = Header(None, alias="X-Cron-Key")
):
    """Scan Mode AGRESIF (momentum breakout); dipanggil cron Mon-Fri 16:05 WIB."""
    verify_cron_key(x_cron_key)

    background_tasks.add_task(process_momentum_background)

    return ScanResponse(
        status="success",
        message="Proses scan Agresif (momentum breakout) dimulai di latar belakang.",
        timestamp=datetime.now().isoformat()
    )

@app.post("/api/v1/fetch-news")
def trigger_fetch_news(
    x_cron_key: str = Header(None, alias="X-Cron-Key")
):
    """Pengambilan berita emiten (CNBC Indonesia RSS + EmitenNews) untuk
    Terminal Saham; dipanggil cron tiap 30 menit. Sengaja SINKRON (bukan
    background) agar pemanggil langsung menerima ringkasan hasil siklus:
    berapa entri baru dan total tersimpan di data/news.json."""
    verify_cron_key(x_cron_key)

    result = fetch_news()
    return {
        "status": "success",
        "message": f"Siklus berita selesai: +{result['added']} entri baru, total {result['total']} tersimpan.",
        "added": result["added"],
        "total": result["total"],
        "sources": result["sources"],
        "timestamp": datetime.now().isoformat()
    }

@app.post("/api/v1/scalp-reminder", status_code=status.HTTP_202_ACCEPTED, response_model=ScanResponse)
def trigger_scalp_reminder(
    background_tasks: BackgroundTasks,
    x_cron_key: str = Header(None, alias="X-Cron-Key")
):
    """Pengingat tutup posisi scalp; dipanggil cron 15:15 WIB hari bursa."""
    verify_cron_key(x_cron_key)

    background_tasks.add_task(process_scalp_reminder_background)

    return ScanResponse(
        status="success",
        message="Proses pengingat tutup posisi Scalping dimulai di latar belakang.",
        timestamp=datetime.now().isoformat()
    )

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=settings.PORT, reload=True)

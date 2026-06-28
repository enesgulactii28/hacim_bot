import asyncio
import os
import aiohttp
import logging
from datetime import datetime

BOT_TOKEN         = os.environ.get("HACIM_BOT_TOKEN", "BURAYA_BOT_TOKEN_YAZ")
CHAT_ID           = os.environ.get("HACIM_CHAT_ID", "BURAYA_CHAT_ID_YAZ")

SCAN_INTERVAL_SEC = 120
VOLUME_MULTIPLIER = 3.0      # Son mum hacmi, ortalamanın 3 katını geçerse sinyal
CANDLE_INTERVAL   = "5m"
AVG_PERIOD        = 20       # Ortalama için kaç mum bakılacak
CONCURRENT        = 20

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

BASE_URLS = [
    "https://fapi1.binance.com",
    "https://fapi2.binance.com",
    "https://fapi.binance.com",
    "https://fapi3.binance.com",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S"
)
log = logging.getLogger("HacimBot")

# ─── ÇALIŞAN URL ─────────────────────────────────────────────────────────────
async def find_working_base(session):
    for url in BASE_URLS:
        try:
            async with session.get(
                f"{url}/fapi/v1/exchangeInfo",
                timeout=aiohttp.ClientTimeout(total=10)
            ) as r:
                data = await r.json(content_type=None)
                if isinstance(data, dict) and "symbols" in data:
                    log.info(f"✅ Bağlantı OK: {url}")
                    return url
        except Exception as e:
            log.warning(f"{url} → {e}")
    return None

# ─── FORMAT ──────────────────────────────────────────────────────────────────
def fmt_vol(n):
    if n >= 1e9:  return f"{n/1e9:.2f}B"
    if n >= 1e6:  return f"{n/1e6:.2f}M"
    if n >= 1e3:  return f"{n/1e3:.2f}K"
    return f"{n:.2f}"

def fmt_price(n):
    if n >= 1000: return f"{n:,.2f}"
    if n >= 1:    return f"{n:.4f}"
    return f"{n:.6f}"

# ─── BİNANCE API ─────────────────────────────────────────────────────────────
async def get_symbols(session, base):
    async with session.get(
        f"{base}/fapi/v1/exchangeInfo",
        timeout=aiohttp.ClientTimeout(total=15)
    ) as r:
        data = await r.json(content_type=None)
    symbols_raw = data.get("symbols", []) if isinstance(data, dict) else []
    return sorted([
        s["symbol"] for s in symbols_raw
        if isinstance(s, dict)
        and s.get("quoteAsset") == "USDT"
        and s.get("contractType") == "PERPETUAL"
        and s.get("status") == "TRADING"
    ])

async def get_klines(session, base, symbol, limit=22):
    url = f"{base}/fapi/v1/klines?symbol={symbol}&interval={CANDLE_INTERVAL}&limit={limit}"
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
        data = await r.json(content_type=None)
    if isinstance(data, dict):
        raise Exception(f"Kline hata: {data}")
    return [{"open": float(k[1]), "close": float(k[4]),
             "quoteVolume": float(k[7])} for k in data]

async def get_ticker_24h(session, base):
    async with session.get(
        f"{base}/fapi/v1/ticker/24hr",
        timeout=aiohttp.ClientTimeout(total=15)
    ) as r:
        data = await r.json(content_type=None)
    items = data if isinstance(data, list) else data.get("data", [])
    return {
        item["symbol"]: {
            "changePercent": float(item.get("priceChangePercent", 0)),
            "quoteVolume":   float(item.get("quoteVolume", 0)),
            "lastPrice":     float(item.get("lastPrice", 0)),
        }
        for item in items
        if isinstance(item, dict) and item.get("symbol", "").endswith("USDT")
    }

# ─── TELEGRAM ────────────────────────────────────────────────────────────────
async def send_telegram(session, text):
    try:
        async with session.post(
            f"{TG_API}/sendMessage",
            json={"chat_id": CHAT_ID, "text": text,
                  "parse_mode": "HTML", "disable_web_page_preview": True}
        ) as r:
            if r.status != 200:
                log.error(f"Telegram hata {r.status}: {await r.text()}")
    except Exception as e:
        log.error(f"Telegram gönderi hatası: {e}")

def build_message(entry, ticker_24h):
    sym        = entry["symbol"]
    last_vol   = entry["lastVolume"]
    avg_vol    = entry["avgVolume"]
    multiplier = entry["multiplier"]
    price      = entry["closePrice"]
    now        = datetime.now().strftime("%H:%M:%S")

    t24   = ticker_24h.get(sym, {})
    chg24 = t24.get("changePercent", 0)
    vol24 = t24.get("quoteVolume", 0)
    arrow = "🟢" if chg24 >= 0 else "🔴"
    sign  = "+" if chg24 >= 0 else ""

    # Patlama gücü
    if multiplier >= 10:
        guc = "🔥🔥🔥 DEV PATLAMA"
    elif multiplier >= 5:
        guc = "🔥🔥 Çok Güçlü"
    else:
        guc = "🔥 Güçlü"

    return (
        f"💥 <b>HACİM PATLAMASI — {sym}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 <b>Patlama Gücü:</b> {multiplier:.1f}x ortalama {guc}\n"
        f"💰 <b>Fiyat:</b> ${fmt_price(price)}\n\n"
        f"📈 <b>Anlık Hacim:</b> {fmt_vol(last_vol)} USDT\n"
        f"📉 <b>Ortalama Hacim:</b> {fmt_vol(avg_vol)} USDT\n"
        f"📊 <b>24s Hacim:</b> {fmt_vol(vol24)} USDT\n"
        f"📉 <b>24s Değişim:</b> {arrow} {sign}{chg24:.2f}%\n\n"
        f"🕐 {now}\n"
        f"🔗 <a href='https://www.binance.com/en/futures/{sym}'>Binance Futures →</a>"
    )

# ─── TARAMA ──────────────────────────────────────────────────────────────────
async def scan_symbol(session, base, symbol):
    try:
        klines = await get_klines(session, base, symbol, limit=AVG_PERIOD + 2)
        if len(klines) < AVG_PERIOD + 1:
            return None

        # Son kapanan mum (sondan bir önceki, son mum henüz açık)
        closed  = klines[:-1]
        last    = closed[-1]
        history = closed[:-1]  # Önceki 20 mum

        last_vol = last["quoteVolume"]
        avg_vol  = sum(k["quoteVolume"] for k in history) / len(history)

        if avg_vol == 0:
            return None

        multiplier = last_vol / avg_vol
        if multiplier < VOLUME_MULTIPLIER:
            return None

        return {
            "symbol":     symbol,
            "lastVolume": last_vol,
            "avgVolume":  avg_vol,
            "multiplier": round(multiplier, 2),
            "closePrice": last["close"],
        }
    except Exception as e:
        log.debug(f"{symbol}: {e}")
        return None

async def run_scan(session, base, ticker_24h):
    log.info("Hacim taraması başladı…")
    try:
        symbols = await get_symbols(session, base)
        log.info(f"{len(symbols)} sembol taranıyor.")
    except Exception as e:
        log.error(f"Sembol listesi alınamadı: {e}")
        return

    sem   = asyncio.Semaphore(CONCURRENT)
    found = []

    async def safe_scan(sym):
        async with sem:
            r = await scan_symbol(session, base, sym)
            if r: found.append(r)

    await asyncio.gather(*[safe_scan(s) for s in symbols])

    if not found:
        log.info(f"Hacim patlaması bulunamadı (eşik: {VOLUME_MULTIPLIER}x).")
        return

    found.sort(key=lambda x: x["multiplier"], reverse=True)
    log.info(f"💥 {len(found)} hacim patlaması bulundu!")

    for entry in found:
        await send_telegram(session, build_message(entry, ticker_24h))
        log.info(f"  → {entry['symbol']} {entry['multiplier']}x patlama")
        await asyncio.sleep(0.3)

# ─── ANA DÖNGÜ ───────────────────────────────────────────────────────────────
async def main():
    log.info("HACİM BOT BAŞLADI")
    connector = aiohttp.TCPConnector(limit=60)
    async with aiohttp.ClientSession(connector=connector) as session:

        base = await find_working_base(session)
        if not base:
            await send_telegram(session, "❌ Binance'a bağlanılamıyor!")
            return

        await send_telegram(session,
            f"💥 <b>Hacim Patlama Botu Aktif!</b>\n"
            f"📡 Her {SCAN_INTERVAL_SEC//60} dakikada bir tarama\n"
            f"⚡ Eşik: {VOLUME_MULTIPLIER}x ortalama hacim\n"
            f"✅ Bağlantı: {base}"
        )

        while True:
            try:
                ticker_24h = await get_ticker_24h(session, base)
                log.info(f"24s verisi: {len(ticker_24h)} sembol")
            except Exception as e:
                log.error(f"24h ticker hatası: {e}")
                ticker_24h = {}

            await run_scan(session, base, ticker_24h)
            log.info(f"Sonraki tarama {SCAN_INTERVAL_SEC}sn sonra…\n")
            await asyncio.sleep(SCAN_INTERVAL_SEC)

if __name__ == "__main__":
    asyncio.run(main())

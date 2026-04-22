from __future__ import annotations
import logging, time, requests
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

MAX_DISCREPANCY_PCT = 1.0

BINANCE_SYMBOLS = {
    "bitcoin":"BTCUSDT","ethereum":"ETHUSDT","solana":"SOLUSDT",
    "cardano":"ADAUSDT","binancecoin":"BNBUSDT","avalanche-2":"AVAXUSDT",
    "chainlink":"LINKUSDT","matic-network":"MATICUSDT","gnosis":"GNOUSDT",
}

def _coingecko_price_at(coingecko_id, unix_ts, timeout=10):
    date_str = datetime.fromtimestamp(unix_ts, tz=timezone.utc).strftime("%d-%m-%Y")
    url = f"https://api.coingecko.com/api/v3/coins/{coingecko_id}/history"
    try:
        resp = requests.get(url, params={"date":date_str,"localization":"false"}, timeout=timeout, headers={"Accept":"application/json"})
        resp.raise_for_status()
        price = resp.json()["market_data"]["current_price"]["usd"]
        logger.debug("CoinGecko %s @ %s = $%.2f", coingecko_id, date_str, price)
        return float(price)
    except Exception as exc:
        logger.warning("CoinGecko fallo para %s: %s", coingecko_id, exc)
        return None

def _binance_price_at(symbol, unix_ts, timeout=10):
    ts_ms = unix_ts * 1000
    try:
        resp = requests.get("https://api.binance.com/api/v3/klines",
            params={"symbol":symbol,"interval":"1d","startTime":ts_ms,"endTime":ts_ms+86400000,"limit":1},
            timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        if not data: return None
        price = float(data[0][4])
        logger.debug("Binance %s = $%.2f", symbol, price)
        return price
    except Exception as exc:
        logger.warning("Binance fallo para %s: %s", symbol, exc)
        return None

def get_verified_price(coingecko_id, unix_ts):
    cg_price = _coingecko_price_at(coingecko_id, unix_ts)
    time.sleep(1.2)
    binance_symbol = BINANCE_SYMBOLS.get(coingecko_id)
    secondary_price = _binance_price_at(binance_symbol, unix_ts) if binance_symbol else None
    if cg_price and secondary_price:
        disc = abs(cg_price - secondary_price) / cg_price * 100
        if disc <= MAX_DISCREPANCY_PCT:
            avg = (cg_price + secondary_price) / 2
            logger.info("Precio verificado %s: $%.2f (disc=%.2f%%)", coingecko_id, avg, disc)
            return avg, 1.0
        else:
            logger.warning("Discrepancia alta %s: CG=%.2f vs Binance=%.2f (%.1f%%)", coingecko_id, cg_price, secondary_price, disc)
            return None, 0.0
    elif cg_price:
        return cg_price, 0.90
    elif secondary_price:
        return secondary_price, 0.90
    return None, 0.0

def determine_answer(asset, threshold, direction, reference_date, min_confidence=0.95):
    from resolver.contracts import ANSWER_YES, ANSWER_NO
    price, confidence = get_verified_price(asset, reference_date)
    if price is None or confidence < min_confidence:
        return None, confidence
    if direction == "above":
        answer = ANSWER_YES if price > threshold else ANSWER_NO
    else:
        answer = ANSWER_YES if price < threshold else ANSWER_NO
    logger.info("%s $%.2f vs umbral $%.2f -> %s (conf=%.2f)", asset, price, threshold, "YES" if answer==ANSWER_YES else "NO", confidence)
    return answer, confidence
import os
import time
import json
import threading
from collections import deque

import requests
from flask import Flask, jsonify, render_template_string, request
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

VERSION = "v13-cs-api"  # top bar me dikhta hai: isse pata chalta hai naya code load hua ya nahi

# --- CoinSwitch API Config (Env se read hota hai) ---
CS_BASE_URL = "https://coinswitch.co"
CS_API_KEY = os.environ.get("CS_API_KEY", "").strip()
CS_SECRET_KEY = os.environ.get("CS_SECRET_KEY", "").strip()
CS_LIVE_ORDER = os.environ.get("CS_LIVE_ORDER", "0").strip() == "1"

BOT = {"thread": None, "loops": 0, "last_loop": 0, "err": "", "ok": 0, "fail": 0, "wide": 0, "glitch": 0}
BOT_LOCK = threading.Lock()
TICK_GATE = threading.Lock()
LOCK = threading.RLock()
QUOTES = deque(maxlen=60)
TICKS = deque()
TICKER_CACHE = {"t": 0, "data": None}
PRICE_SRC = {"v": ""}
CANDLE_CACHE = {}

app = Flask(__name__)

STATE = {
    "balance_inr": 10000.0,
    "locked_inr": 0.0,
    "pos": None,
    "history": [],
    "settings": {
        "auto": True,
        "leverage": 20,
        "amount": 1000,
        "tp": 1.0,
        "sl": 0.5,
        "trail": 0.5,
        "auto_pct": 0.5,
        "auto_coin": "BTC",
        "close_pct": 0.1,
        "min_range_pct": 0.25,
        "win_sec": 10,
        "tol_pct": 0.02,
        "max_spread": 0.15,
    },
    "last_price": 0,
    "last_time": 0,
    "last_close_time": 0,
    "last_coin": "BTC",
    "last_ch24": 0,
    "tick_time": 0,
    "tick_coin": "",
    "tick_src": "",
    "quote": None,
    "prev_tick": None,
    "cand_tick": None,
    "diag": "",
    "win_info": None,
}


# --- CoinSwitch Ed25519 Signing & API Helpers ---
def cs_sign_request(method: str, path: str, query_params: dict | None = None):
    method = method.upper()
    if query_params:
        from urllib.parse import urlencode, unquote
        qs = urlencode(query_params)
        decoded_path = f"{path}?{unquote(qs)}" if qs else path
    else:
        decoded_path = path

    epoch = str(int(time.time() * 1000))
    signing_msg = f"{method}{decoded_path}{epoch}".encode("utf-8")

    if not CS_API_KEY or not CS_SECRET_KEY:
        return {"Content-Type": "application/json"}, decoded_path

    priv = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(CS_SECRET_KEY))
    sig_hex = priv.sign(signing_msg).hex()
    headers = {
        "Content-Type": "application/json",
        "X-AUTH-APIKEY": CS_API_KEY,
        "X-AUTH-SIGNATURE": sig_hex,
        "X-AUTH-EPOCH": epoch,
    }
    return headers, decoded_path


def cs_request(method: str, path: str, query_params: dict | None = None, body: dict | None = None):
    headers, final_path = cs_sign_request(method, path, query_params)
    url = f"{CS_BASE_URL}{final_path}"
    if method.upper() == "GET":
        resp = requests.get(url, headers=headers, timeout=8)
    elif method.upper() == "POST":
        resp = requests.post(url, headers=headers, data=json.dumps(body or {}), timeout=8)
    elif method.upper() == "DELETE":
        resp = requests.delete(url, headers=headers, params=query_params, timeout=8)
    else:
        raise ValueError(f"Unsupported HTTP method: {method}")
    resp.raise_for_status()
    return resp.json()


def cs_place_order_hook(coin: str, side: str, price_inr: float, amount_inr: float, lev: int, is_close: bool = False):
    """Jab CS_LIVE_ORDER=1 aur keys set hon tab CoinSwitch API par order bhejta hai."""
    if not (CS_LIVE_ORDER and CS_API_KEY and CS_SECRET_KEY):
        return None
    order_side = "sell" if (side in ("SHORT", "CLOSE_LONG")) else "buy"
    payload = {
        "symbol": f"{coin}/USDT",
        "side": order_side,
        "type": "market",
        "leverage": lev,
        "reduceOnly": bool(is_close),
        "clientOrderId": f"bot_{int(time.time() * 1000)}",
    }
    try:
        return cs_request("POST", "/trade/api/v2/futures/order", body=payload)
    except Exception as e:
        STATE["history"].insert(0, f"⚠️ CS API Order Err ({coin} {side}): {str(e)[:90]}")
        return None


def fetch_ticker():
    c = TICKER_CACHE
    if c["data"] is not None and time.time() - c["t"] < 0.8:
        return c["data"]
    data = requests.get("https://api.coindcx.com/exchange/ticker", timeout=5, headers={"User-Agent": "Mozilla/5.0"}).json()
    c["data"] = data
    c["t"] = time.time()
    return data


def get_quote(coin):
    """CoinDCX ticker se last, bid, ask. Kuch na mile to None."""
    t = fetch_ticker()
    hit = None
    n = 0
    for mk in t:
        if mk.get("market") == f"{coin}INR":
            n += 1
            if hit is None:
                hit = mk
    if hit is None:
        return None

    def f(k):
        try:
            return float(hit.get(k, 0) or 0)
        except Exception:
            return 0.0

    return {"last": f("last_price"), "bid": f("bid"), "ask": f("ask"), "ch24": f("change_24_hour"), "n": n}


def quote_ok(q):
    return bool(q) and q["bid"] > 0 and q["ask"] >= q["bid"] and q["ask"] < q["bid"] * 1.05


def current_spread(coin):
    q = STATE.get("quote")
    if q and q["coin"] == coin and time.time() - q["t"] < 5:
        return q["spread"]
    return None


def fill_price(coin, action, mid):
    """Asli order jaisa fill: BUY = ask, SELL = bid (taaza bid/ask ho to). Nahi to mid."""
    q = STATE.get("quote")
    if q and q["coin"] == coin and time.time() - q["t"] < 5 and q["bid"] > 0 and q["ask"] >= q["bid"] and q["ask"] < q["bid"] * 1.05:
        return q["ask"] if action == "BUY" else q["bid"]
    return mid


def get_live_price(coin, allow_fallback=True):
    """CoinDCX INR price. allow_fallback=False => Binance ka price KABHI nahi milega (bot/trade ke liye)."""
    try:
        t = fetch_ticker()
        for mk in t:
            if mk.get("market") == f"{coin}INR":
                pr = float(mk.get("last_price", 0))
                if pr > 0:
                    PRICE_SRC["v"] = "CoinDCX"
                    return pr, float(mk.get("change_24_hour", 0))
    except Exception:
        pass
    if not allow_fallback:
        return 0, 0
    try:
        r = requests.get(f"https://data-api.binance.vision/api/v3/ticker/24hr?symbol={coin}USDT", timeout=6).json()
        PRICE_SRC["v"] = "Binance x88"
        return float(r["lastPrice"]) * 88, float(r["priceChangePercent"])
    except Exception:
        return 0, 0


def get_data_coin(coin, interval="1m"):
    pair = f"I-{coin}_INR"
    price_inr, ch24 = get_live_price(coin)
    candles_inr = []
    try:
        ck = (pair, interval)
        hit = CANDLE_CACHE.get(ck)
        if hit and time.time() - hit[0] < 2:
            r = hit[1]
        else:
            r = requests.get(
                f"https://public.coindcx.com/market_data/candles?pair={pair}&interval={interval}&limit=50",
                timeout=10,
                headers={"User-Agent": "Mozilla/5.0"},
            ).json()
            CANDLE_CACHE[ck] = (time.time(), r)
        raw = r.get("data", r) if isinstance(r, dict) else r
        for k in raw:
            if isinstance(k, dict):
                candles_inr.append({
                    "time": int(k.get("time", 0)),
                    "open": float(k.get("open", 0)),
                    "high": float(k.get("high", 0)),
                    "low": float(k.get("low", 0)),
                    "close": float(k.get("close", 0)),
                })
            else:
                ts = int(k[0])
                ts = int(ts / 1000) if ts > 10000000000 else ts
                candles_inr.append({
                    "time": ts,
                    "open": float(k[1]),
                    "high": float(k[2]),
                    "low": float(k[3]),
                    "close": float(k[4]),
                })
        candles_inr = sorted(candles_inr, key=lambda x: x["time"])
        if not candles_inr:
            raise Exception("no candles")
        if price_inr == 0:
            price_inr = candles_inr[-1]["close"]
        last = candles_inr[-1]
        last["close"] = price_inr
        if price_inr > last["high"]:
            last["high"] = price_inr
        if price_inr < last["low"]:
            last["low"] = price_inr
        return price_inr, ch24, candles_inr
    except Exception:
        try:
            sym = coin + "USDT"
            bi = {"1m": "1m", "5m": "5m", "15m": "15m", "1h": "1h", "4h": "4h", "1d": "1d"}.get(interval, "1m")
            r2 = requests.get(f"https://data-api.binance.vision/api/v3/klines?symbol={sym}&interval={bi}&limit=50", timeout=10).json()
            candles = [
                {
                    "time": int(int(k[0]) / 1000),
                    "open": float(k[1]) * 88,
                    "high": float(k[2]) * 88,
                    "low": float(k[3]) * 88,
                    "close": float(k[4]) * 88,
                }
                for k in r2
            ]
            if candles:
                candles[-1]["close"] = price_inr if price_inr > 0 else candles[-1]["close"]
                if price_inr > 0:
                    if price_inr > candles[-1]["high"]:
                        candles[-1]["high"] = price_inr
                    if price_inr < candles[-1]["low"]:
                        candles[-1]["low"] = price_inr
            return price_inr, ch24, candles
        except Exception:
            return 0, 0, []


def calc_pnl(pos, curr_inr):
    if not pos:
        return 0, 0, 0
    pct = (
        ((curr_inr - pos["entry_inr"]) / pos["entry_inr"] * 100)
        if pos["side"] == "LONG"
        else ((pos["entry_inr"] - curr_inr) / pos["entry_inr"] * 100)
    )
    gross = pos["amount"] * (pos["lev"] * pct / 100)
    fee = pos["amount"] * pos["lev"] * 0.001
    net = gross - fee
    return round(pct, 3), round(gross, 2), round(net, 2)


def close_pos(reason, curr_inr):
    pos = STATE["pos"]
    if not pos:
        return
    curr_inr = fill_price(pos["coin"], "SELL" if pos["side"] == "LONG" else "BUY", curr_inr)
    cs_place_order_hook(
        pos["coin"],
        "CLOSE_LONG" if pos["side"] == "LONG" else "CLOSE_SHORT",
        curr_inr,
        pos["amount"],
        pos["lev"],
        is_close=True,
    )
    pct, gross, net = calc_pnl(pos, curr_inr)
    fee = pos["amount"] * pos["lev"] * 0.001
    STATE["locked_inr"] -= pos["amount"]
    STATE["balance_inr"] += pos["amount"] + net
    STATE["history"].insert(
        0,
        f"{pos['coin']} {pos['side']} {reason} @ ₹{curr_inr:,.2f} | Gross ₹{gross:.2f} - Fee ₹{fee:.2f} = Net ₹{net:.2f} ({pct}%) | Lev {pos['lev']}x | Window High ₹{pos.get('c_high',0):,.2f} Low ₹{pos.get('c_low',0):,.2f}",
    )
    STATE["history"] = STATE["history"][:30]
    STATE["pos"] = None
    STATE["last_close_time"] = time.time()


def open_pos(coin, side, entry_inr, auto=False, c_low=0, c_high=0):
    s = STATE["settings"]
    if STATE["pos"]:
        return False
    if STATE["balance_inr"] < s["amount"]:
        return False
    if time.time() - STATE["last_close_time"] < 2:
        return False
    sp = current_spread(coin)
    entry_inr = fill_price(coin, "BUY" if side == "LONG" else "SELL", entry_inr)
    cs_place_order_hook(coin, side, entry_inr, s["amount"], s["leverage"], is_close=False)
    STATE["balance_inr"] -= s["amount"]
    STATE["locked_inr"] += s["amount"]
    STATE["pos"] = {
        "coin": coin,
        "side": side,
        "entry_inr": entry_inr,
        "amount": s["amount"],
        "lev": s["leverage"],
        "time": time.time(),
        "auto": auto,
        "peak": entry_inr,
        "trough": entry_inr,
        "c_low": c_low,
        "c_high": c_high,
        "candle_time": 0,
    }
    STATE["history"].insert(
        0,
        f"{coin} {side} {'HIGH-LOW' if auto else 'MANUAL'} Open @ ₹{entry_inr:,.2f} | Amt ₹{s['amount']} Lev {s['leverage']}x"
        + (f" | Spread {sp:.3f}%" if sp is not None else ""),
    )
    return True


def check_trade_logic(coin, price_inr, candles=None):
    with LOCK:
        _check_trade_logic(coin, price_inr, candles)


def _check_trade_logic(coin, price_inr, candles=None):
    s = STATE["settings"]
    now = time.time()
    if STATE.get("tick_coin") != coin:
        TICKS.clear()
        STATE["tick_coin"] = coin
    TICKS.append((now, price_inr))
    while TICKS and now - TICKS[0][0] > 45:
        TICKS.popleft()
    win_sec = max(1, min(40, float(s.get("win_sec", 10))))
    win = [pr for (t, pr) in TICKS if now - t <= win_sec]
    c_low = min(win)
    c_high = max(win)
    tol = price_inr * (s.get("tol_pct", 0.02) / 100)
    close_off = price_inr * (s.get("close_pct", 0.25) / 100)
    candle_range = c_high - c_low
    min_range = price_inr * (s.get("min_range_pct", 0.40) / 100)
    try:
        eff_pct = max(s.get("min_range_pct", 0.40), s.get("close_pct", 0.25) * 1.5)
        rng_pct = candle_range / price_inr * 100
        d_hi = (c_high - price_inr) / price_inr * 100
        d_lo = (price_inr - c_low) / price_inr * 100
        tp_ = s.get("tol_pct", 0.02)
        STATE["win_info"] = {
            "move": round(rng_pct, 3),
            "need": round(eff_pct, 3),
            "sec": win_sec,
            "n": len(win),
            "d_hi": round(d_hi, 3),
            "d_lo": round(d_lo, 3),
        }
        if STATE["pos"]:
            STATE["diag"] = "🔒 Trade khula hai - band hone ka intezaar"
        elif not s.get("auto", True):
            STATE["diag"] = "⛔ AUTO OFF hai - nayi entry nahi lagegi (manual LONG/SHORT chalega)"
        elif (current_spread(coin) is not None) and current_spread(coin) > s.get("max_spread", 0.15):
            STATE["diag"] = f"⛔ Spread {current_spread(coin):.3f}% hai, Max {s.get('max_spread', 0.15)}% se zyada - entry skip (asli order me ye nuksaan hota)"
        elif rng_pct < eff_pct:
            STATE["diag"] = f"⏳ Pichhle {win_sec:g}s me move {
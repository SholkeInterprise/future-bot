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
            STATE["diag"] = f"⏳ Pichhle {win_sec:g}s me move {rng_pct:.3f}% hua, chahiye {eff_pct:.3f}% ({len(win)} readings) - X% pura hone ka intezaar"
        elif d_hi <= tp_ or d_lo <= tp_:
            STATE["diag"] = f"✅ {win_sec:g}s me {rng_pct:.3f}% move pura aur price High/Low ke paas hai - entry lagni chahiye"
        else:
            STATE["diag"] = f"⏳ {win_sec:g}s me {rng_pct:.3f}% move hua, par price High se {d_hi:.3f}% aur Low se {d_lo:.3f}% door hai - entry tab jab {tp_}% ke andar aaye"
    except Exception:
        pass
    if not STATE["pos"]:
        if not s.get("auto", True):
            STATE["last_price"] = price_inr
            STATE["last_time"] = time.time()
            return
        _sp = current_spread(coin)
        if _sp is not None and _sp > s.get("max_spread", 0.15):
            STATE["last_price"] = price_inr
            STATE["last_time"] = time.time()
            return
        if candle_range < min_range:
            STATE["last_price"] = price_inr
            STATE["last_time"] = time.time()
            return
        if price_inr >= (c_high - tol):
            if (c_high - (c_low + close_off)) < close_off * 0.5:
                STATE["last_price"] = price_inr
                return
            open_pos(coin, "SHORT", price_inr, auto=True, c_low=c_low, c_high=c_high)
            STATE["last_price"] = price_inr
            STATE["last_time"] = time.time()
            return
        if price_inr <= (c_low + tol):
            if ((c_high - close_off) - c_low) < close_off * 0.5:
                STATE["last_price"] = price_inr
                return
            open_pos(coin, "LONG", price_inr, auto=True, c_low=c_low, c_high=c_high)
            STATE["last_price"] = price_inr
            STATE["last_time"] = time.time()
            return
    STATE["last_price"] = price_inr
    STATE["last_time"] = time.time()
    if STATE["pos"]:
        pos = STATE["pos"]
        curr = price_inr
        if pos["side"] == "LONG":
            if curr > pos["peak"]:
                pos["peak"] = curr
        else:
            if curr < pos["trough"]:
                pos["trough"] = curr
        live_pct, gross, net = calc_pnl(pos, curr)
        off = pos["entry_inr"] * (s.get("close_pct", 0.25) / 100)
        if pos["side"] == "SHORT":
            target = pos["c_low"] + off
            if curr <= target and (pos["entry_inr"] - curr) >= off * 0.5:
                close_pos(f"CLOSE ✅ Low ₹{pos['c_low']:,.2f} + {s.get('close_pct',0.25)}% pe aaya", curr)
                return
        if pos["side"] == "LONG":
            target = pos["c_high"] - off
            if curr >= target and (curr - pos["entry_inr"]) >= off * 0.5:
                close_pos(f"CLOSE ✅ High ₹{pos['c_high']:,.2f} - {s.get('close_pct',0.25)}% pe aaya", curr)
                return
        if live_pct >= s["tp"]:
            close_pos("TP HIT ✅", curr)
        elif live_pct <= -s["sl"]:
            close_pos("SL HIT ❌", curr)
        elif pos["side"] == "LONG" and curr <= pos["peak"] * (1 - s["trail"] / 100) and net > 0:
            close_pos("TRAIL HIT 📈", curr)
        elif pos["side"] == "SHORT" and curr >= pos["trough"] * (1 + s["trail"] / 100) and net > 0:
            close_pos("TRAIL HIT 📉", curr)


def accept_tick(coin, mid, now):
    prev = STATE.get("prev_tick")
    cand = STATE.get("cand_tick")
    if prev and prev[0] == coin and now - prev[1] <= 5 and abs(mid - prev[2]) / prev[2] * 100 > 0.12:
        if cand and cand[0] == coin and now - cand[1] <= 5 and abs(mid - cand[2]) / cand[2] * 100 <= 0.06:
            STATE["prev_tick"] = (coin, now, mid)
            STATE["cand_tick"] = None
            return True
        STATE["cand_tick"] = (coin, now, mid)
        return False
    STATE["prev_tick"] = (coin, now, mid)
    STATE["cand_tick"] = None
    return True


def tick_once(src="thread"):
    s = STATE["settings"]
    coin = STATE["pos"]["coin"] if STATE["pos"] else s.get("auto_coin", "BTC")
    try:
        q = get_quote(coin)
    except Exception:
        q = None
    if q and q["last"] > 0:
        valid = quote_ok(q)
        mid = (q["bid"] + q["ask"]) / 2 if valid else q["last"]
        spread = (q["ask"] - q["bid"]) / mid * 100 if valid else None
        now = time.time()
        STATE["quote"] = {
            "coin": coin,
            "t": now,
            "last": q["last"],
            "bid": q["bid"],
            "ask": q["ask"],
            "mid": mid,
            "spread": spread,
            "n": q["n"],
        }
        QUOTES.append((now, q["last"], q["bid"], q["ask"]))
        BOT["ok"] += 1
        STATE["last_coin"] = coin
        STATE["last_ch24"] = q["ch24"]
        STATE["tick_time"] = now
        STATE["tick_src"] = src
        max_sp = s.get("max_spread", 0.15)
        if spread is not None and spread > max_sp:
            BOT["wide"] += 1
            STATE["diag"] = f"⛔ Spread {spread:.3f}% > Max {max_sp}% - ye tick ignore kiya (nakli uchhal se bachne ke liye)"
            return True
        if not accept_tick(coin, mid, now):
            BOT["glitch"] += 1
            STATE["diag"] = "⚡ Ek tick me achanak bada jump - agla tick confirm kare tabhi maanunga"
            return True
        check_trade_logic(coin, mid)
        return True
    BOT["fail"] += 1
    STATE["diag"] = "⚠️ CoinDCX se price nahi mila - Binance ka price mix nahi karta (galat signal banta hai). Retry ho raha hai"
    return False


def maybe_tick(src="page"):
    if time.time() - STATE.get("tick_time", 0) < 1.2:
        return
    if not TICK_GATE.acquire(blocking=False):
        return
    try:
        if time.time() - STATE.get("tick_time", 0) >= 1.2:
            tick_once(src)
    except Exception as e:
        BOT["err"] = str(e)[:80]
        STATE["diag"] = f"⚠️ Bot error: {e}"
    finally:
        TICK_GATE.release()


def background_bot():
    print("🤖 HIGH-LOW FIXED BOT START (CoinSwitch API ready)")
    time.sleep(3)
    while True:
        BOT["loops"] += 1
        BOT["last_loop"] = time.time()
        try:
            tick_once("thread")
        except Exception as e:
            print("BG Error:", e)
            BOT["err"] = str(e)[:80]
            STATE["diag"] = f"⚠️ Bot error: {e}"
        time.sleep(1.0)


def ensure_bot():
    t = BOT["thread"]
    if t is not None and t.is_alive():
        return
    with BOT_LOCK:
        t = BOT["thread"]
        if t is not None and t.is_alive():
            return
        BOT["thread"] = threading.Thread(target=background_bot, daemon=True, name="bot")
        BOT["thread"].start()


ensure_bot()

HTML = """
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>*{box-sizing:border-box}html,body{max-width:100%;overflow-x:hidden}body{font-family:Arial;text-align:center;padding:8px}#topbar{position:sticky;top:0;z-index:50;background:#111;color:#fff;padding:8px 10px;margin:-8px -8px 8px;font-size:16px;font-weight:bold;display:flex;flex-wrap:wrap;gap:4px 14px;justify-content:center;align-items:center}#topbar .sm{font-size:13px;font-weight:normal;color:#ddd}#tb_age{color:#fbbf24;font-size:12px}button{padding:10px 14px;margin:3px;font-size:15px;border-radius:8px;border:1px solid #000}.long{background:#22c55e;color:#fff}.short{background:#ef4444;color:#fff}.close{background:#000;color:#fff}.tf{background:#eef}.tf.active{background:#000;color:#fff}.tool{background:#fff;border:2px solid #7c3aed}.tool.active{background:#7c3aed;color:#fff}.box{border:1px solid #ccc;border-radius:10px;padding:10px;margin:8px auto;max-width:860px;text-align:left}input,select{padding:8px;margin:4px;font-size:15px;width:110px}.on{color:green;font-weight:bold}.off{color:red;font-weight:bold}.live{color:#ef4444;font-weight:bold;animation:blink 1s infinite}@keyframes blink{50%{opacity:0.3}}.tpbox{background:#f0fdf4;border:1px solid #22c55e;border-radius:8px;padding:8px;margin-top:8px}.slbox{background:#fef2f2;border:1px solid #ef4444;border-radius:8px;padding:6px;margin-top:6px}.hlbox{background:#fff7ed;border:1px solid #f59e0b;border-radius:8px;padding:8px;margin-top:8px}</style>
<div id="topbar"><span id="tb_price">Loading...</span><span class="sm" style="color:#9ca3af">__VER__</span><span id="tb_ch" class="sm"></span><span id="tb_pnl" class="sm"></span><span id="tb_wallet" class="sm"></span><span id="tb_feed" class="sm"></span><span id="tb_age"></span>
<div style="flex-basis:100%;text-align:left"><div id="tb_win" style="font-size:13px;font-weight:bold;color:#fbbf24">⏱ Bot ke pehle price ka intezaar...</div>
<div style="height:7px;background:#444;border-radius:4px;margin:3px 0"><div id="tb_fill" style="height:7px;border-radius:4px;width:0%;background:#f59e0b"></div></div>
<div id="tb_quote" style="font-size:12px;color:#93c5fd;margin-bottom:2px"></div>
<div id="tb_diag" style="font-size:12px;font-weight:normal;color:#fbbf24;word-break:break-word"></div></div></div>
<h2>🚀 Future Bot - 1m HIGH-LOW FIXED ✅ + CoinSwitch API 🤖</h2>
<div><button onclick="load('BTC')">BTC</button><button onclick="load('ETH')">ETH</button><button onclick="load('SOL')">SOL</button><button onclick="load('DOGE')">DOGE</button><button onclick="load('XRP')">XRP</button><button onclick="load('ADA')">ADA</button><button onclick="load('BNB')">BNB</button></div>
<h1 id="p">Loading...</h1>
<div><span class="live">● LIVE</span> <span id="liveInfo" style="font-size:14px"></span></div>
<h2 id="bal" style="color:#0a7">💰 Wallet: ₹10,000</h2>
<h3 id="locked" style="color:#d97706">🔒 Locked: ₹0 | Total: ₹10,000</h3>
<h3 id="pos">No Position</h3>
<h3 id="trailInfo" style="color:#7c3aed">Trailing: -</h3>
<div id="diag" style="font-size:14px;font-weight:bold;color:#b45309;margin:4px auto;max-width:860px"></div>
<h3 id="pnl" style="color:blue">Live PnL: ₹0</h3>
<div class="box"><b>⚙️ SETTING</b><br>
Leverage: <select id="lev" onchange="saveSet()"><option>1</option><option>2</option><option>5</option><option selected>10</option><option>20</option></select> x &nbsp;
Amount ₹: <input id="amt" type="number" value="1000" onchange="saveSet()"> &nbsp;
TP %: <input id="tp" type="number" value="1.0" step="0.1" onchange="saveSet()"> &nbsp;
SL %: <input id="sl" type="number" value="0.5" step="0.1" onchange="saveSet()"> &nbsp;
Trail %: <input id="trail" type="number" value="0.5" step="0.1" onchange="saveSet()"><br>
<b>🤖 AUTO:</b> <select id="auto" onchange="saveSet()"><option value="1" selected>ON ✅</option><option value="0">OFF ❌</option></select>
<input id="auto_pct" type="hidden" value="0.5">
Auto Coin: <select id="auto_coin" onchange="saveSet()"><option>BTC</option><option>ETH</option><option>SOL</option><option>DOGE</option><option>XRP</option><option>ADA</option><option>BNB</option></select><br>
<span id="autoTxt" class="on">AUTO ON</span>
<div class="hlbox"><b>⚡ HIGH-LOW FIXED LOGIC - Live 1m Candle</b><br>
Close %: <input id="close_pct" type="number" value="0.25" step="0.05" oninput="updateEff()" onchange="saveSet();updateEff()"> % &nbsp;
Min Move X %: <input id="min_range_pct" type="number" value="0.40" step="0.05" oninput="updateEff()" onchange="saveSet();updateEff()"> % <span id="effRange" style="font-size:13px;color:#b45309"></span><br>
Time Window: <input id="win_sec" type="number" min="1" max="40" step="1" value="10" oninput="updateEff()" onchange="saveSet();updateEff()"> sec &nbsp;
Entry Tol %: <input id="tol_pct" type="number" min="0" step="0.01" value="0.02" onchange="saveSet()"> % &nbsp;
Max Spread %: <input id="max_spread" type="number" min="0" step="0.01" value="0.15" onchange="saveSet()"> %<br>
<span id="stratTxt" style="font-size:13px"></span><br><b id="applyStatus" style="font-size:13px;color:#888">Setting abhi apply nahi hui</b>
</div>
<div id="tpPreview"></div>
</div>
<div><button class="long" onclick="trade('LONG')">🟢 LONG Lagao</button><button class="short" onclick="trade('SHORT')">🔴 SHORT Lagao</button><button class="close" onclick="trade('CLOSE')">❌ Band Karo</button><button onclick="resetBal()">🔄 Wallet Reset ₹10,000</button></div>
<div style="margin-top:12px"><b>⏱️ TIME FRAME:</b>
<button class="tf active" id="tf-1m" onclick="setTF('1m')">1m</button><button class="tf" id="tf-5m" onclick="setTF('5m')">5m</button><button class="tf" id="tf-15m" onclick="setTF('15m')">15m</button><button class="tf" id="tf-1h" onclick="setTF('1h')">1h</button><button class="tf" id="tf-4h" onclick="setTF('4h')">4h</button><button class="tf" id="tf-1d" onclick="setTF('1d')">1D</button>
</div>
<div style="margin-top:8px"><b>📐 LINE TOOL:</b>
<button class="tool active" id="tool-none" onclick="setTool('none')">🖱️ Normal</button><button class="tool" id="tool-h" onclick="setTool('h')">➖ H-Line (Price)</button><button class="tool" id="tool-v" onclick="setTool('v')">➡️ V-Line (Time)</button><button onclick="clearLines()">🗑️ Lines Clear</button>
</div>
<canvas id="c" width="860" height="340" style="border:1px solid #000;width:100%;max-width:860px;margin-top:10px;cursor:crosshair"></canvas>
<h3>📜 History</h3><div id="h"></div>
<script>
let cur='BTC'; let tf='1m'; let tool='none'; let hLines=[]; let vLines=[]; let lastCandles=[]; let lastPrice=0; let curPos=null; let curEntry=0;
function setTF(t){tf=t;document.querySelectorAll('.tf').forEach(b=>b.classList.remove('active'));document.getElementById('tf-'+t).classList.add('active');fetchData();}
function setTool(t){tool=t;document.querySelectorAll('.tool').forEach(b=>b.classList.remove('active'));if(t!='none')document.getElementById('tool-'+t).classList.add('active');else document.getElementById('tool-none').classList.add('active');}
function clearLines(){hLines=[];vLines=[];drawChart();}
async function load(coin){cur=coin;document.getElementById('auto_coin').value=coin;saveSet();fetchData();}
async function saveSet(){let s={leverage:document.getElementById('lev').value,amount:document.getElementById('amt').value,tp:document.getElementById('tp').value,sl:document.getElementById('sl').value,trail:document.getElementById('trail').value,auto:document.getElementById('auto').value,auto_pct:document.getElementById('auto_pct').value,auto_coin:document.getElementById('auto_coin').value,close_pct:document.getElementById('close_pct').value,min_range_pct:document.getElementById('min_range_pct').value,win_sec:document.getElementById('win_sec').value,max_spread:document.getElementById('max_spread').value,tol_pct:document.getElementById('tol_pct').value};await fetch('/api/settings?leverage='+s.leverage+'&amount='+s.amount+'&tp='+s.tp+'&sl='+s.sl+'&trail='+s.trail+'&auto='+s.auto+'&auto_pct='+s.auto_pct+'&auto_coin='+s.auto_coin+'&close_pct='+s.close_pct+'&min_range_pct='+s.min_range_pct+'&win_sec='+s.win_sec+'&max_spread='+s.max_spread+'&tol_pct='+s.tol_pct).then(r=>r.json()).then(d=>showApplied(d.settings)).catch(()=>{let a=document.getElementById('applyStatus');a.innerText='❌ Server tak nahi pahunchi - setting apply NAHI hui';a.style.color='#dc2626';});document.getElementById('autoTxt').innerText=s.auto=='1'?'AUTO ON - High pe SHORT | Low pe LONG | Close '+s.close_pct+'%':'AUTO OFF';updateTpSlPreview();}
async function trade(side){let r=await fetch('/api/trade?coin='+cur+'&side='+side);let d=await r.json();alert(d.msg);fetchData();}
async function resetBal(){await fetch('/api/reset');fetchData();}
function fmtINR(n){return '₹'+Number(n).toLocaleString('en-IN',{minimumFractionDigits:2, maximumFractionDigits:2});}
function fmtPrice(n){return Number(n).toLocaleString('en-IN',{minimumFractionDigits:2, maximumFractionDigits:2});}
function updateTpSlPreview(){
let tp=parseFloat(document.getElementById('tp').value)||0;let sl=parseFloat(document.getElementById('sl').value)||0;let lev=parseFloat(document.getElementById('lev').value)||10;let amt=parseFloat(document.getElementById('amt').value)||1000;let fee=amt*lev*0.001;let tpGross=amt*lev*tp/100;let slGross=amt*lev*sl/100;let tpNet=tpGross-fee;let slNet=-(slGross+fee);let basePrice=(curPos&&curEntry>0)?curEntry:lastPrice;let side=(curPos&&curPos.side)?curPos.side:'LONG';let tpPrice,slPrice;if(side=='LONG'){tpPrice=basePrice*(1+tp/100);slPrice=basePrice*(1-sl/100);}else{tpPrice=basePrice*(1-tp/100);slPrice=basePrice*(1+sl/100);}let baseLabel=(curPos&&curEntry>0)?('Entry ₹'+fmtPrice(basePrice)+' ('+side+') se'):('Live ₹'+fmtPrice(basePrice)+' pe '+side+' lagao to');let html='<div class="tpbox"><b>🎯 TP Preview - '+baseLabel+'</b><br>✅ TP '+tp+'% → Price <b>₹'+fmtPrice(tpPrice)+'</b> | Gross +₹'+tpGross.toFixed(2)+' - Fee ₹'+fee.toFixed(2)+' = Net <b style="color:green">+₹'+tpNet.toFixed(2)+'</b></div>';html+='<div class="slbox"><b>🛑 SL Preview - '+baseLabel+'</b><br>❌ SL '+sl+'% → Price <b>₹'+fmtPrice(slPrice)+'</b> | Gross -₹'+slGross.toFixed(2)+' - Fee ₹'+fee.toFixed(2)+' = Net <b style="color:red">₹'+slNet.toFixed(2)+'</b></div>';document.getElementById('tpPreview').innerHTML=html;}
function drawChart(){let cv=document.getElementById('c');let x=cv.getContext('2d');x.clearRect(0,0,860,340);if(!lastCandles.length)return;let allLow=[...lastCandles.map(a=>a.low),lastPrice];let allHigh=[...lastCandles.map(a=>a.high),lastPrice];let lo=Math.min(...allLow);let hi=Math.max(...allHigh);let rg=hi-lo||1;lo-=rg*0.08;hi+=rg*0.08;rg=hi-lo;let chartW=700;let w=chartW/lastCandles.length;let yOf=p=>10+((hi-p)/rg)*300;let xOf=i=>i*w+w/2;x.font='12px Arial';x.fillStyle='#666';x.strokeStyle='#eee';for(let i=0;i<=5;i++){let p=lo+(rg*i/5);let y=yOf(p);x.beginPath();x.moveTo(0,y);x.lineTo(chartW,y);x.stroke();x.fillText(fmtINR(p),708,y+4);}let yL=yOf(lastPrice);x.strokeStyle='#2563eb';x.setLineDash([4,3]);x.lineWidth=1;x.beginPath();x.moveTo(0,yL);x.lineTo(chartW,yL);x.stroke();x.setLineDash([]);x.lineWidth=1;hLines.forEach(p=>{let y=yOf(p);x.strokeStyle='#7c3aed';x.setLineDash([6,4]);x.lineWidth=1;x.beginPath();x.moveTo(0,y);x.lineTo(chartW,y);x.stroke();x.setLineDash([]);});vLines.forEach(idx=>{let px=xOf(idx);x.strokeStyle='#f59e0b';x.setLineDash([6,4]);x.lineWidth=1;x.beginPath();x.moveTo(px,0);x.lineTo(px,310);x.stroke();x.setLineDash([]);});lastCandles.forEach((c,i)=>{let px=xOf(i);let yH=yOf(c.high);let yL2=yOf(c.low);let yO=yOf(c.open);let yC=yOf(c.close);let isLast=(i==lastCandles.length-1);let g=c.close>=c.open;x.strokeStyle=g?'green':'red';x.fillStyle=g?'green':'red';x.beginPath();x.moveTo(px,yH);x.lineTo(px,yL2);x.stroke();let bw=isLast?10:7;x.fillRect(px-bw/2,Math.min(yO,yC),bw,Math.max(3,Math.abs(yC-yO)));if(isLast){x.strokeStyle='#000';x.lineWidth=2.5;x.setLineDash([]);x.strokeRect(px-bw/2-1,Math.min(yO,yC)-1,bw+2,Math.max(4,Math.abs(yC-yO))+2);x.lineWidth=1;x.fillStyle='#000';x.font='bold 11px Arial';x.fillText('● LIVE',px-18,Math.min(yO,yC)-6);x.font='12px Arial';}});x.fillStyle='#2563eb';x.fillRect(708,yL-10,142,20);x.fillStyle='#fff';x.fillText(fmtINR(lastPrice),712,yL+4);x.fillStyle='#666';hLines.forEach(p=>{let y=yOf(p);x.fillStyle='#7c3aed';x.fillRect(708,y-10,142,20);x.fillStyle='#fff';x.fillText(fmtINR(p),712,y+4);x.fillStyle='#666';});}
document.getElementById('c').addEventListener('click',function(e){if(tool=='none')return;let rect=this.getBoundingClientRect();let cx=(e.clientX-rect.left)*(860/rect.width);let cy=(e.clientY-rect.top)*(340/rect.height);if(!lastCandles.length)return;let lo=Math.min(...lastCandles.map(a=>a.low));let hi=Math.max(...lastCandles.map(a=>a.high));let rg=hi-lo||1;lo-=rg*0.08;hi+=rg*0.08;rg=hi-lo;if(tool=='h'){let price=hi-((cy-10)/300)*rg;hLines.push(price);alert('H-Line Price: ₹'+price.toFixed(2));}if(tool=='v'){let idx=Math.floor(cx/(700/lastCandles.length));vLines.push(idx);}drawChart();});
async function fetchData(){let r=await fetch('/api/data?coin='+cur+'&interval='+tf);let d=await r.json();lastCandles=d.candles;lastPrice=d.price_inr;curPos=d.pos_obj;curEntry=d.entry_inr;document.getElementById('p').innerText=(d.src&&d.src!=='CoinDCX'?'⚠️ [Binance estimate] ':'')+cur+' : ₹'+d.price_inr.toLocaleString('en-IN',{maximumFractionDigits:2})+' | '+d.position+' ('+d.change+'%)';document.getElementById('bal').innerText='💰 Available Wallet: ₹'+d.balance.toLocaleString('en-IN',{maximumFractionDigits:2});document.getElementById('locked').innerText='🔒 Locked: ₹'+d.locked.toLocaleString('en-IN',{maximumFractionDigits:2})+' | Total: ₹'+(d.balance+d.locked).toLocaleString('en-IN',{maximumFractionDigits:2});document.getElementById('pos').innerText=d.pos_msg;document.getElementById('diag').innerText=d.diag||'';document.getElementById('trailInfo').innerText=d.trail_msg;let p=document.getElementById('pnl');p.innerText='Live PnL Net (Fee kat ke): ₹'+d.live_pnl+' ('+d.live_pct+'%) | Gross ₹'+d.live_gross; p.style.color=d.live_pnl>=0?'green':'red';document.getElementById('h').innerHTML=d.history.map(x=>'<div>'+x+'</div>').join('');drawChart();updateTpSlPreview();}
function updateEff(){let mr=parseFloat(document.getElementById('min_range_pct').value)||0;let cp=parseFloat(document.getElementById('close_pct').value)||0;let amt=parseFloat(document.getElementById('amt').value)||0;let lev=parseFloat(document.getElementById('lev').value)||1;let eff=Math.max(mr,cp*1.5);let fee=amt*lev*0.001;let net=amt*lev*(eff-cp)/100-fee;let n=(net>=0?'+':'-')+'₹'+Math.abs(net).toFixed(2);document.getElementById('effRange').innerText='→ Asli Min Range = '+eff.toFixed(3)+'% (kam se kam 1.5 x Close %)';document.getElementById('liveInfo').innerText='High pe SHORT | Low pe LONG | Close = '+cp+'% andar | Fee ₹'+fee.toFixed(2)+' | Min Range '+eff.toFixed(3)+'% (Move '+(document.getElementById('win_sec').value||10)+'s me) | Kam Move Skip';let st=document.getElementById('stratTxt');st.innerText='Pichhle '+(document.getElementById('win_sec').value||10)+' sec ka live High/Low. SHORT = High pe khulega, Low + '+cp+'% pe band. LONG = Low pe khulega, High - '+cp+'% pe band. Asli Min Range '+eff.toFixed(3)+'% se kam move pe trade nahi khulega. Sabse chhoti range par Net lagbhag '+n+' (Fee ₹'+fee.toFixed(2)+' ke baad).';st.style.color=net>=0?'#166534':'#b91c1c';}
function showApplied(st){if(!st)return;updateEff();let a=document.getElementById('applyStatus');a.innerText='✅ Server par apply hui ('+new Date().toLocaleTimeString()+'): Close '+st.close_pct+'% | Min Range '+st.min_range_pct+'% | Asli Min '+Math.max(st.min_range_pct,st.close_pct*1.5).toFixed(3)+'%';a.style.color='#16a34a';}
async function syncSettings(){try{let r=await fetch('/api/get_settings');let d=await r.json();let m={lev:'leverage',amt:'amount',tp:'tp',sl:'sl',trail:'trail',auto_pct:'auto_pct',auto_coin:'auto_coin',close_pct:'close_pct',min_range_pct:'min_range_pct',win_sec:'win_sec',max_spread:'max_spread',tol_pct:'tol_pct'};for(let id in m){if(d[m[id]]!==undefined)document.getElementById(id).value=d[m[id]];}document.getElementById('auto').value=d.auto?'1':'0';cur=d.auto_coin||cur;showApplied(d);}catch(e){}updateEff();}
let lastTick=0,lastTickCoin='',lastPid=0,multiPid=false;
async function fetchPrice(){let age=document.getElementById('tb_age');try{let r=await fetch('/api/price');let d=await r.json();let el=document.getElementById('tb_price');if(d.price>0){if(lastTickCoin==d.coin&&lastTick){el.style.color=d.price>lastTick?'#4ade80':(d.price<lastTick?'#f87171':'#fff');}lastTick=d.price;lastTickCoin=d.coin;el.innerText=d.coin+' ₹'+fmtPrice(d.price);}else{el.innerText=d.coin+' ₹ --';}let c=document.getElementById('tb_ch');c.innerText='24h '+d.ch24+'%';c.style.color=d.ch24>=0?'#4ade80':'#f87171';let pn=document.getElementById('tb_pnl');if(d.side){pn.innerText=d.side+' Net ₹'+d.net+' ('+d.pct+'%)';pn.style.color=d.net>=0?'#4ade80':'#f87171';}else{pn.innerText='No Position';pn.style.color='#ddd';}document.getElementById('tb_wallet').innerText='Wallet ₹'+Number(d.balance).toLocaleString('en-IN')+' | Locked ₹'+Number(d.locked).toLocaleString('en-IN');let qq=d.quote;let tq=document.getElementById('tb_quote');if(qq&&qq.bid>0){tq.innerText='Bid ₹'+fmtPrice(qq.bid)+' | Ask ₹'+fmtPrice(qq.ask)+' | Spread '+(qq.spread===null?'-':qq.spread.toFixed(3)+'%')+' | Last ₹'+fmtPrice(qq.last)+(qq.n>1?' | ⚠️ ticker me '+qq.n+' entries':'');}else if(qq){tq.innerText='Bid/Ask nahi mila, sirf Last ₹'+fmtPrice(qq.last);}else{tq.innerText='';}document.getElementById('tb_feed').innerText=d.bot?('CoinDCX ✓'+d.bot.ok+' ✗'+d.bot.fail+' ⛔'+d.bot.wide+' ⚡'+d.bot.glitch):'';let stale=(d.age===null||d.age>10);age.innerText=d.age===null?'⚠️ bot ko abhi tak price nahi mila':(stale?'⚠️ bot data '+Math.round(d.age)+'s purana':'');if(!stale&&d.bot&&d.bot.loop_age!==null&&d.bot.loop_age>15&&d.bot.src!=='thread'){age.innerText='⚠️ bot thread atka hai - abhi sirf page khula hone par chal raha hai';}let w=d.win;let tw=document.getElementById('tb_win');let f=document.getElementById('tb_fill');if(w&&!stale){let pc=w.need>0?Math.min(100,w.move/w.need*100):0;tw.innerText='⏱ Pichhle '+w.sec+'s me move: '+w.move.toFixed(3)+'% / chahiye '+w.need.toFixed(3)+'%  ('+Math.round(pc)+'%)  | High se '+w.d_hi.toFixed(3)+'% , Low se '+w.d_lo.toFixed(3)+'% door | '+w.n+' readings';f.style.width=pc+'%';f.style.background=pc>=100?'#22c55e':'#f59e0b';}else{tw.innerText='⏱ Window move abhi nahi mil raha (bot ko price chahiye)';f.style.width='0%';}let bi=d.bot;if(bi){if(lastPid&&lastPid!==bi.pid)multiPid=true;lastPid=bi.pid;}let bs=bi?('🤖 Bot thread '+(bi.alive?'chal raha':'BAND')+' | loops '+bi.loops+' | last loop '+(bi.loop_age===null?'-':bi.loop_age+'s pehle')+' | pid '+bi.pid+(bi.src?' | tick: '+bi.src:'')+(bi.err?' | err: '+bi.err:'')):'';let dg=(d.diag||'')+((stale||!d.diag)&&bs?'  ['+bs+']':'')+(multiPid?'  ⚠️ Server me 1 se zyada worker chal rahe hain - Start Command me --workers 1 karo':'');document.getElementById('tb_diag').innerText=dg;let dd=document.getElementById('diag');if(dd)dd.innerText=dg;}catch(e){age.innerText='⚠️ server se connection nahi';}}
syncSettings().then(()=>{fetchData();});setInterval(fetchData,5000);setInterval(fetchPrice,1000);fetchPrice();
</script>
"""


@app.route("/")
def home():
    return render_template_string(HTML.replace("__VER__", VERSION))


@app.before_request
def _watchdog():
    ensure_bot()


@app.after_request
def no_cache(resp):
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


@app.route("/api/settings")
def settings():
    casts = {
        "leverage": int,
        "amount": float,
        "tp": float,
        "sl": float,
        "trail": float,
        "auto_pct": float,
        "close_pct": float,
        "min_range_pct": float,
        "win_sec": int,
        "tol_pct": float,
        "max_spread": float,
    }
    for k, fn in casts.items():
        if k in request.args:
            try:
                STATE["settings"][k] = fn(request.args.get(k))
            except Exception:
                pass
    STATE["settings"]["win_sec"] = max(1, min(40, int(STATE["settings"].get("win_sec", 10))))
    STATE["settings"]["tol_pct"] = max(0.0, min(1.0, float(STATE["settings"].get("tol_pct", 0.02))))
    STATE["settings"]["max_spread"] = max(0.0, min(5.0, float(STATE["settings"].get("max_spread", 0.15))))
    if "auto" in request.args:
        STATE["settings"]["auto"] = request.args.get("auto") == "1"
    if "auto_coin" in request.args:
        STATE["settings"]["auto_coin"] = request.args.get("auto_coin")
    return jsonify({"ok": True, "settings": STATE["settings"]})


@app.route("/api/get_settings")
def get_settings():
    return jsonify(STATE["settings"])


@app.route("/api/validate_cs")
def validate_cs():
    if not (CS_API_KEY and CS_SECRET_KEY):
        return jsonify({"ok": False, "msg": "CS_API_KEY / CS_SECRET_KEY set nahi hai"})
    try:
        res = cs_request("GET", "/trade/api/v2/validate/keys")
        return jsonify({"ok": True, "res": res})
    except Exception as e:
        return jsonify({"ok": False, "err": str(e)}), 400


@app.route("/api/tick")
def api_tick():
    maybe_tick("ping")
    return jsonify({"ok": True, "tick_age": round(time.time() - STATE["tick_time"], 1) if STATE.get("tick_time") else None})


@app.route("/api/quotes")
def api_quotes():
    rows = [
        {
            "t": round(t, 1),
            "last": l,
            "bid": b,
            "ask": a,
            "spread_pct": round((a - b) / ((a + b) / 2) * 100, 3) if b > 0 and a >= b else None,
        }
        for (t, l, b, a) in list(QUOTES)[-40:]
    ]
    return jsonify(rows)


@app.route("/health")
def health():
    return "ok"


@app.route("/api/price")
def api_price():
    maybe_tick("page")
    with LOCK:
        pos = STATE["pos"]
        coin = pos["coin"] if pos else STATE["settings"].get("auto_coin", "BTC")
        price = STATE["last_price"] if STATE.get("last_coin") == coin else 0
        net = pct = None
        if pos and price > 0:
            pct, _, net = calc_pnl(pos, price)
        age = (time.time() - STATE["tick_time"]) if STATE.get("tick_time") else None
        return jsonify({
            "coin": coin,
            "price": round(price, 2),
            "ch24": round(STATE.get("last_ch24", 0), 2),
            "side": pos["side"] if pos else None,
            "net": net,
            "pct": pct,
            "balance": round(STATE["balance_inr"], 2),
            "locked": round(STATE["locked_inr"], 2),
            "age": None if age is None else round(age, 1),
            "diag": STATE.get("diag", ""),
            "win": STATE.get("win_info"),
            "quote": STATE.get("quote"),
            "cs_live_order": CS_LIVE_ORDER,
            "bot": {
                "alive": bool(BOT["thread"] and BOT["thread"].is_alive()),
                "loops": BOT["loops"],
                "loop_age": round(time.time() - BOT["last_loop
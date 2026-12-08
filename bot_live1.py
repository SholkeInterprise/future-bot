"""CoinSwitch Futures V2 - LIVE TRADING Bot (Render-ready).

Body-to-Body 2-Candle Chain Strategy (Both Sides) + Completed Reversal Candle % Break Exit.
Strategy / entry / exit logic paper bot (bot_paper8) jaisi hi hai; fark sirf execution me:
  * REAL MARKET orders CoinSwitch PRO Futures par (REAL MONEY).
  * SL (STOP_MARKET) aur Net TP (TAKE_PROFIT_MARKET) exchange par reduce_only orders ke roop me lagte hain.
  * Reversal-candle exit bot-side chalta hai: SL/TP orders cancel -> MARKET reduce_only close.
  * Exchange hi source of truth hai: positions/wallet roz sync hote hain, SL/TP trigger detect hota hai.
SAFETY: default DRY-RUN hai (koi order nahi jata). Real orders ke liye Render env me
LIVE_ORDERS=1 aur LIVE_CONFIRM=I_ACCEPT_REAL_MONEY_RISK dono set karne padenge.
"""
import os
import json
import time
import uuid
import threading
import urllib.parse
import hmac
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP, ROUND_CEILING, ROUND_FLOOR
from flask import Flask, jsonify, render_template_string, request, Response
import requests
from cryptography.hazmat.primitives.asymmetric import ed25519

BASE_URL = "https://coinswitch.co"
EXCHANGE = "EXCHANGE_2"
API_KEY = os.getenv("COINSWITCH_API_KEY", "").strip()
SECRET_KEY = os.getenv("COINSWITCH_SECRET_KEY", "").strip()

MAX_DAILY_LOSS_USDT = float(os.getenv("MAX_DAILY_LOSS_USDT", "5"))
MAX_TRADES_PER_DAY = int(os.getenv("MAX_TRADES_PER_DAY", "20"))
MAX_CONSEC_LOSSES = int(os.getenv("MAX_CONSEC_LOSSES", "3"))
AUTO_COOLDOWN_SEC = int(os.getenv("AUTO_COOLDOWN_SEC", "15"))
MAX_MARGIN_USDT = os.getenv("MAX_MARGIN_USDT", "50")
MIN_MARGIN_USDT = os.getenv("MIN_MARGIN_USDT", "1")
MIN_LEVERAGE = int(os.getenv("MIN_LEVERAGE", "1"))
MAX_LEVERAGE = int(os.getenv("MAX_LEVERAGE", "100"))
DEFAULT_LEVERAGE = int(os.getenv("DEFAULT_LEVERAGE", "10"))
DEFAULT_MARGIN_USDT = os.getenv("DEFAULT_MARGIN_USDT", "").strip() or "10"
USDT_INR_RATE_FALLBACK = os.getenv("USDT_INR_RATE", "").strip()

TAKER_FEE_PCT = float(os.getenv("PAPER_FEE_PCT", os.getenv("TAKER_FEE_PCT", "0.06")))
SLIPPAGE_BUFFER_PCT = float(os.getenv("PAPER_SLIPPAGE_PCT", os.getenv("SLIPPAGE_BUFFER_PCT", "0.01")))
PAPER_MAINT_MARGIN_PCT = float(os.getenv("PAPER_MAINT_MARGIN_PCT", "0.5"))
LIVE_STATE_FILE = os.getenv("LIVE_STATE_FILE", "/tmp/live_body_chain_state.json")
LIVE_CONFIRM_PHRASE = "I_ACCEPT_REAL_MONEY_RISK"
LIVE_ORDERS = os.getenv("LIVE_ORDERS", "0").strip().lower() in ("1", "true", "yes", "on")
LIVE_CONFIRM = os.getenv("LIVE_CONFIRM", "").strip()
LIVE_ARMED = bool(LIVE_ORDERS and LIVE_CONFIRM == LIVE_CONFIRM_PHRASE)
SYNC_SEC = float(os.getenv("LIVE_SYNC_SEC", "8"))
SL_BACKSTOP_PCT = float(os.getenv("SL_BACKSTOP_PCT", "0.2"))
FILL_WAIT_SEC = float(os.getenv("FILL_WAIT_SEC", "15"))

STRATEGY_TFS = ("1m", "5m", "15m")
_t = os.getenv("STRATEGY_TF", "1m").strip().lower()
DEFAULT_STRATEGY_TF = _t if _t in STRATEGY_TFS else "1m"
DEFAULT_BODY_TOL_PCT = float(os.getenv("BODY_TOL_PCT", "0.05"))
MIN_BODY_PCT = float(os.getenv("MIN_BODY_PCT", "0.005"))
DEFAULT_TP_NET_PCT = float(os.getenv("TP_NET_PCT", "0.8"))
DEFAULT_REV_BREAK_PCT = float(os.getenv("REV_BREAK_PCT", "0.05"))

DASHBOARD_USER = os.getenv("DASHBOARD_USER", "admin")
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")

app = Flask(__name__)
HTTP = requests.Session()
COINS = ["BTC", "ETH", "SOL", "DOGE", "XRP", "ADA", "BNB"]
INTERVALS = {"1m": "1", "5m": "5", "15m": "15", "1h": "60", "4h": "240", "1d": "1440"}
LOCK = threading.RLock()
RATE = {"until": 0.0, "wait": 15.0}
INTERVAL_SECS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
TZ_OFFSET_MIN = int(os.getenv("TZ_OFFSET_MIN", "330"))
TZ_LABEL = os.getenv("TZ_LABEL", "IST")


def now_ist(fmt="%Y-%m-%d %H:%M:%S"):
    return time.strftime(fmt, time.gmtime(time.time() + TZ_OFFSET_MIN * 60))


HB = {"loop": 0.0, "ok": 0.0, "err": 0, "err_day": "", "last_err": "", "last_err_t": 0.0, "in_error": False, "err_since": 0.0}
STALE = {}

STATE = {
    "settings": {
        "auto": False,
        "leverage": max(MIN_LEVERAGE, min(MAX_LEVERAGE, DEFAULT_LEVERAGE)),
        "amount": float(DEFAULT_MARGIN_USDT),
        "sl": 1.0,
        "auto_coin": "SOL",
        "one_trade_per_candle": True,
        "strategy_tf": DEFAULT_STRATEGY_TF,
        "body_tol_pct": DEFAULT_BODY_TOL_PCT,
        "tp_net_pct": DEFAULT_TP_NET_PCT,
        "rev_break_pct": DEFAULT_REV_BREAK_PCT,
    },
    "positions": {},
    "history": [],
    "trades": [],
    "last_price": 0.0,
    "last_time": 0.0,
    "last_close_time": 0.0,
    "traded_candle_ts": None,
    "last_error": None,
    "fx_error": None,
    "risk": {"day": "", "trades": 0, "pnl": 0.0, "consec_losses": 0, "halted": None},
}


class CoinSwitchError(RuntimeError):
    pass


RL_LIMITS = {
    "order": (16, 60.0), "cancel": (16, 60.0), "cancel_all": (8, 60.0),
    "status": (16, 60.0), "positions": (16, 60.0), "wallet": (14, 60.0), "leverage": (8, 60.0),
}
RL_HITS = {}
RL_LOCK = threading.Lock()


def rl_acquire(bucket, wait_max=0.0):
    """CoinSwitch ki 20/60s limits ke andar rehne ke liye local sliding-window limiter."""
    if not bucket:
        return
    limit, window = RL_LIMITS[bucket]
    deadline = time.time() + wait_max
    while True:
        with RL_LOCK:
            now = time.time()
            hits = [t for t in RL_HITS.get(bucket, []) if now - t < window]
            if len(hits) < limit:
                hits.append(now)
                RL_HITS[bucket] = hits
                return
            wait = window - (now - hits[0])
            RL_HITS[bucket] = hits
        if time.time() + min(max(wait, 0.1), 1.0) > deadline:
            raise CoinSwitchError(f"Local rate-limit ({bucket}): {int(wait) + 1}s baad koshish karein")
        time.sleep(min(max(wait, 0.1), 1.0))


class CoinSwitchClient:
    """CoinSwitch Futures V2 client: market data + account + REAL order endpoints."""

    def __init__(self, api_key, secret_hex):
        if not api_key or not secret_hex:
            raise CoinSwitchError("Render Environment Variables me COINSWITCH_API_KEY aur COINSWITCH_SECRET_KEY set karein.")
        try:
            seed = bytes.fromhex(secret_hex)
            if len(seed) != 32:
                raise ValueError("Secret key hex decode ke baad 32 bytes honi chahiye")
            self.private_key = ed25519.Ed25519PrivateKey.from_private_bytes(seed)
        except Exception as exc:
            raise CoinSwitchError(f"CoinSwitch secret key format invalid: {exc}")
        self.api_key = api_key

    def request(self, method, path, params=None, body=None, bucket=None, wait_max=0.0, retry=None):
        method = method.upper()
        if retry is None:
            retry = (method == "GET")   # order/cancel/leverage par auto-retry NAHI (duplicate order se bachne ke liye)
        remain = RATE["until"] - time.time()
        if remain > 0:
            if wait_max >= remain:
                time.sleep(remain + 0.2)
            else:
                raise CoinSwitchError(f"CoinSwitch HTTP 429: rate-limit backoff, {int(remain) + 1}s baad dobara koshish")
        rl_acquire(bucket, wait_max)

        full_path = path
        if params:
            query = urllib.parse.urlencode(params)
            full_path += ("&" if "?" in full_path else "?") + query
        signed_path = urllib.parse.unquote_plus(full_path)

        resp = None
        for attempt in range(2 if retry else 1):
            epoch = str(int(time.time() * 1000))
            message = (method + signed_path + epoch).encode("utf-8")
            signature = self.private_key.sign(message).hex()
            headers = {
                "Content-Type": "application/json",
                "X-AUTH-APIKEY": self.api_key,
                "X-AUTH-SIGNATURE": signature,
                "X-AUTH-EPOCH": epoch,
            }
            try:
                resp = HTTP.request(method, BASE_URL + signed_path, headers=headers, json=body, timeout=(4.0, 10.0))
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                if retry and attempt == 0:
                    time.sleep(0.5)
                    continue
                if method != "GET":
                    raise CoinSwitchError(f"AMBIGUOUS: {method} {path} network error, order ban gaya ya nahi pata nahi: {exc}")
                raise
            if retry and attempt == 0 and resp.status_code in (500, 502, 503, 504, 520, 521, 522, 523, 524):
                time.sleep(0.5)
                continue
            break

        try:
            data = resp.json()
        except Exception:
            data = {"raw": resp.text[:1000]}
        if resp.status_code == 429:
            RATE["until"] = time.time() + RATE["wait"]
            RATE["wait"] = min(RATE["wait"] * 2, 120.0)
        if not resp.ok:
            prefix = "AMBIGUOUS: " if (method != "GET" and resp.status_code >= 500) else ""
            raise CoinSwitchError(f"{prefix}CoinSwitch HTTP {resp.status_code}: {data}")
        if isinstance(data, dict) and data.get("error"):
            raise CoinSwitchError(str(data["error"]))
        RATE["wait"] = 15.0
        return data

    def get(self, path, params=None):
        return self.request("GET", path, params)

    # ---- market data ----
    def usdt_inr_ticker(self):
        return self.get("/trade/api/v2/24hr/ticker", {"exchange": "coinswitchx", "symbol": "USDT/INR"})

    def ticker(self, symbol):
        return self.get("/trade/api/v2/futures/ticker", {"exchange": EXCHANGE, "symbol": symbol})

    def klines(self, symbol, interval, window_secs=None):
        params = {"exchange": EXCHANGE, "symbol": symbol, "interval": interval, "limit": 50}
        if window_secs:
            end_ms = int(time.time() * 1000)
            params["start_time"] = end_ms - int(window_secs) * 1000
            params["end_time"] = end_ms
        return self.get("/trade/api/v2/futures/klines", params)

    def instruments(self):
        return self.get("/trade/api/v2/futures/instrument_info", {"exchange": EXCHANGE})

    # ---- account ----
    def wallet_balance(self):
        return self.request("GET", "/trade/api/v2/futures/wallet_balance", bucket="wallet", wait_max=10.0)

    def positions(self, symbol):
        return self.request("GET", "/trade/api/v2/futures/positions", {"exchange": EXCHANGE, "symbol": symbol},
                            bucket="positions", wait_max=20.0)

    def order_status(self, order_id):
        return self.request("GET", "/trade/api/v2/futures/order", {"order_id": order_id}, bucket="status", wait_max=20.0)

    def get_leverage(self, symbol):
        return self.request("GET", "/trade/api/v2/futures/leverage", {"exchange": EXCHANGE, "symbol": symbol},
                            bucket="leverage", wait_max=10.0)

    # ---- REAL order endpoints ----
    def update_leverage(self, symbol, leverage):
        body = {"symbol": symbol, "exchange": EXCHANGE, "leverage": int(leverage)}
        return self.request("POST", "/trade/api/v2/futures/leverage", body=body, bucket="leverage", wait_max=20.0)

    def place_order(self, symbol, side, order_type, quantity, price=None, trigger_price=None, reduce_only=None):
        body = {
            "exchange": EXCHANGE,
            "symbol": symbol,
            "side": side,
            "order_type": order_type,
            "quantity": quantity,
            "client_order_id": str(uuid.uuid4()),
        }
        if price is not None:
            body["price"] = price
        if trigger_price is not None:
            body["trigger_price"] = trigger_price
        if reduce_only is not None:
            body["reduce_only"] = bool(reduce_only)
        return self.request("POST", "/trade/api/v2/futures/order", body=body, bucket="order", wait_max=30.0)

    def cancel_order(self, order_id):
        return self.request("DELETE", "/trade/api/v2/futures/order", body={"exchange": EXCHANGE, "order_id": order_id},
                            bucket="cancel", wait_max=20.0)

    def cancel_all(self, symbol=None):
        body = {"exchange": EXCHANGE}
        if symbol:
            body["symbol"] = symbol
        return self.request("POST", "/trade/api/v2/futures/cancel_all", body=body, bucket="cancel_all", wait_max=20.0)


CLIENT = None
CLIENT_ERROR = None
try:
    CLIENT = CoinSwitchClient(API_KEY, SECRET_KEY)
except Exception as exc:
    CLIENT_ERROR = str(exc)


def unwrap(obj):
    return obj.get("data", obj) if isinstance(obj, dict) else obj


def D(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError):
        raise CoinSwitchError(f"Invalid number: {value}")


def find_num(obj, names):
    if isinstance(obj, dict):
        for key, val in obj.items():
            if key.lower() in names:
                try:
                    return Decimal(str(val))
                except Exception:
                    pass
        for val in obj.values():
            found = find_num(val, names)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for val in obj:
            found = find_num(val, names)
            if found is not None:
                return found
    return None


def require_client():
    if CLIENT is None:
        raise CoinSwitchError(CLIENT_ERROR or "CoinSwitch market data client unavailable")
    return CLIENT


def get_instrument(symbol):
    data = unwrap(cached_call("instruments", 600.0, lambda: require_client().instruments(), 86400.0))
    if isinstance(data, dict):
        item = data.get(symbol) or data.get(symbol.lower()) or data.get(symbol.upper())
        if item:
            return item
    return None


def get_usdt_inr_rate():
    try:
        raw = unwrap(require_client().usdt_inr_ticker())
        item = raw.get("USDT/INR", raw) if isinstance(raw, dict) else raw
        rate = find_num(item, {"lastprice", "last_price", "price"})
        if rate and rate > 0:
            return float(rate), "CoinSwitch spot ticker"
    except Exception as exc:
        STATE["fx_error"] = str(exc)[:300]
    if USDT_INR_RATE_FALLBACK:
        try:
            rate = float(D(USDT_INR_RATE_FALLBACK))
            if rate > 0:
                return rate, "Render USDT_INR_RATE fallback"
        except Exception:
            pass
    return 0.0, "INR conversion unavailable"


def get_price(coin):
    symbol = coin + "USDT"
    data = unwrap(require_client().ticker(symbol))
    p = find_num(data, {"last_price", "lastprice", "mark_price", "price", "index_price"})
    if p is None or p <= 0:
        raise CoinSwitchError(f"Ticker me valid price nahi mila: {data}")
    change = find_num(data, {"price_change_percent", "change_24_hour", "change_percent", "pricechangepercent"}) or Decimal("0")
    return float(p), float(change)


def _fetch_klines_raw(symbol, interval):
    """Pehle explicit time-window ke saath (latest candles pakkad me aayein), fail/empty ho to purana tarika."""
    step = INTERVAL_SECS.get(interval, 60)
    iv = INTERVALS.get(interval, "1")
    try:
        data = unwrap(require_client().klines(symbol, iv, window_secs=step * 50))
        if isinstance(data, dict):
            data = data.get("candles", data.get("list", []))
        if isinstance(data, list) and data:
            return data
    except CoinSwitchError as exc:
        if "429" in str(exc):
            raise
    except Exception:
        pass
    data = unwrap(require_client().klines(symbol, iv))
    if isinstance(data, dict):
        data = data.get("candles", data.get("list", []))
    return data


def get_candles(coin, interval="1m"):
    symbol = coin + "USDT"
    data = _fetch_klines_raw(symbol, interval)
    candles = []
    for c in data if isinstance(data, list) else []:
        try:
            ts = int(Decimal(str(c.get("start_time", c.get("time", 0)))))
            if ts > 10_000_000_000:
                ts //= 1000
            candles.append({
                "time": ts,
                "open": float(c.get("o", c.get("open"))),
                "high": float(c.get("h", c.get("high"))),
                "low": float(c.get("l", c.get("low"))),
                "close": float(c.get("c", c.get("close"))),
            })
        except Exception:
            continue
    candles.sort(key=lambda x: x["time"])
    return candles


def record(msg):
    STATE["history"].insert(0, now_ist() + " " + TZ_LABEL + " | " + str(msg)[:700])
    del STATE["history"][150:]


def round_step(value, step):
    value, step = D(value), D(step)
    if step <= 0:
        raise CoinSwitchError("Exchange quantity/price step invalid")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def tick_step(info):
    precision = int(info.get("price_precision", 2))
    tick = D(info.get("tick_size", "1"))
    return tick * (Decimal(10) ** (-precision))


def to_tick(value, info):
    if not info:
        return round(float(value), 6)
    try:
        tick = tick_step(info)
        return float((D(value) / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick)
    except Exception:
        return round(float(value), 6)


def tp_to_tick(side, value, info):
    if not info:
        return round(float(value), 6)
    try:
        tick = tick_step(info)
        mode = ROUND_CEILING if side == "LONG" else ROUND_FLOOR
        return float((D(value) / tick).to_integral_value(rounding=mode) * tick)
    except Exception:
        return round(float(value), 6)


_CACHE = {}
_TICKS = {}
_LOCAL = {}      # (coin, interval) -> {bucket_ts: candle} : bot ke apne tick-based finished candles
FEED_LAG = {}    # (coin, interval) -> last 2 closed candles me se kitni missing hain (0 = feed theek)
FEED_WARN = {}   # log spam rokne ke liye
LAST_LOG = {"key": None, "t": 0.0}


def cached_call(key, ttl, fn, max_stale=0.0):
    now = time.time()
    hit = _CACHE.get(key)
    if hit and now - hit[0] <= ttl:
        return hit[1]
    try:
        val = fn()
    except Exception:
        if hit and now - hit[0] <= ttl + max_stale:
            STALE[key] = time.time()
            return hit[1]
        raise
    _CACHE[key] = (time.time(), val)
    STALE.pop(key, None)
    return val


def price_cached(coin, ttl=1.5, max_stale=0.0):
    return cached_call("price:" + coin, ttl, lambda: get_price(coin), max_stale)


def candles_cached(coin, interval="1m", max_stale=0.0):
    step = INTERVAL_SECS.get(interval, 60)
    key = "candles:" + coin + ":" + interval
    now = time.time()
    bucket = int(now // step)
    hit = _CACHE.get(key)
    if hit and now - hit[0] <= 5.0 and hit[2] == bucket:
        return [dict(c) for c in hit[1]]
    try:
        candles = get_candles(coin, interval)
    except Exception:
        if hit and now - hit[0] <= 5.0 + max_stale:
            STALE[key] = time.time()
            return [dict(c) for c in hit[1]]
        raise
    _CACHE[key] = (time.time(), candles, bucket)
    STALE.pop(key, None)
    return [dict(c) for c in candles]


def live_candles(coin, interval, price, max_stale=0.0):
    candles = candles_cached(coin, interval, max_stale)
    step = INTERVAL_SECS.get(interval, 60)
    now = time.time()
    cur_bucket = int(now // step) * step

    api_closed = [dict(c) for c in candles if int(c["time"]) < cur_bucket]
    live_from_api = next((dict(c) for c in candles if int(c["time"]) == cur_bucket), None)

    px_val = float(price) if price and price > 0 else (
        float(live_from_api["close"]) if live_from_api else (float(api_closed[-1]["close"]) if api_closed else 0.0)
    )

    key = (coin, interval)
    local = _LOCAL.setdefault(key, {})
    tk = _TICKS.get(key)

    # purani (ab complete) bucket ko local candle ke roop me save karo
    if tk and tk["start"] < cur_bucket and tk.get("close"):
        local[tk["start"]] = {
            "time": tk["start"], "open": tk["open"], "high": tk["high"],
            "low": tk["low"], "close": tk["close"], "src": "local",
        }
        for t in sorted(local)[:-60]:
            local.pop(t, None)

    if px_val <= 0:
        return api_closed + ([live_from_api] if live_from_api else [])

    base_open = float(live_from_api["open"]) if live_from_api else (
        float(tk["close"]) if (tk and tk["start"] < cur_bucket and tk.get("close")) else
        (float(api_closed[-1]["close"]) if api_closed else px_val)
    )
    api_high = float(live_from_api["high"]) if live_from_api else px_val
    api_low = float(live_from_api["low"]) if live_from_api else px_val

    if not tk or tk["start"] != cur_bucket:
        tk = {
            "start": cur_bucket,
            "open": base_open,
            "high": max(base_open, px_val, api_high),
            "low": min(base_open, px_val, api_low),
            "close": px_val,
        }
        _TICKS[key] = tk
    else:
        if live_from_api:
            tk["open"] = base_open
        tk["high"] = max(tk["high"], px_val, api_high)
        tk["low"] = min(tk["low"], px_val, api_low)
        tk["close"] = px_val

    # API candle ko priority; jo candles API me missing hain unhe local se bharo
    by_time = {int(c["time"]): c for c in api_closed}
    for t, lc in local.items():
        if t < cur_bucket and t not in by_time and t >= cur_bucket - step * 40:
            by_time[t] = dict(lc)
    closed = [by_time[t] for t in sorted(by_time)]

    # feed health: last 2 closed candles (cur-1, cur-2) maujood honi chahiye
    lag = sum(1 for k in (1, 2) if (cur_bucket - step * k) not in by_time)
    FEED_LAG[key] = lag
    prev = FEED_WARN.get(key, {"lag": 0, "t": 0.0})
    if lag != prev["lag"] and now - prev["t"] >= 60:
        try:
            if lag > 0:
                record(f"⚠️ {coin} {interval} kline feed peeche hai ({lag} candle missing) - jab tak feed theek na ho auto entry skip")
            elif prev["lag"] > 0:
                record(f"✅ {coin} {interval} kline feed theek ho gaya")
        except Exception:
            pass
        FEED_WARN[key] = {"lag": lag, "t": now}
    elif key not in FEED_WARN:
        FEED_WARN[key] = {"lag": lag, "t": 0.0}

    live_bar = {
        "time": cur_bucket,
        "open": tk["open"],
        "high": tk["high"],
        "low": tk["low"],
        "close": px_val,
    }
    return closed[-34:] + [live_bar]


def fx_cached():
    hit = _CACHE.get("fx")
    try:
        return float(hit[1][0]) if hit else 0.0
    except Exception:
        return 0.0


def fx_rate():
    try:
        rate, _src = cached_call("fx", 60.0, get_usdt_inr_rate, 3600.0)
        return float(rate or 0.0)
    except Exception:
        return 0.0


def inr_fmt(x, dec=2):
    x = float(x)
    neg = x < 0
    whole, _, frac = f"{abs(x):.{dec}f}".partition(".")
    if len(whole) > 3:
        head, tail, parts = whole[:-3], whole[-3:], []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts + [tail])
    return ("-" if neg else "") + "₹" + whole + ("." + frac if dec else "")


def px(usdt, dec=2):
    r = fx_cached()
    return inr_fmt(float(usdt) * r, dec) if r > 0 else f"{float(usdt):,.{dec}f} USDT"


def px_both(usdt):
    r = fx_cached()
    return f"{inr_fmt(float(usdt) * r)} ({float(usdt):.4f} USDT)" if r > 0 else f"{float(usdt):.4f} USDT"


def money(usdt):
    r = fx_cached()
    return f"{inr_fmt(float(usdt) * r)} ({float(usdt):+.4f} USDT)" if r > 0 else f"{float(usdt):+.4f} USDT"


def set_diag(coin, text):
    STATE["auto_diag"] = {"coin": coin, "t": time.time(), "text": text}


def net_tp_price(side, entry, qty, fee_open, net_pct):
    f = TAKER_FEE_PCT / 100.0
    sl_ = SLIPPAGE_BUFFER_PCT / 100.0
    target = qty * entry * net_pct / 100.0
    if side == "LONG":
        return (qty * entry + fee_open + target) / (qty * (1.0 - sl_) * (1.0 - f))
    return (qty * entry - fee_open - target) / (qty * (1.0 + sl_) * (1.0 + f))


def net_tp_move_pct(net_pct):
    f = TAKER_FEE_PCT / 100.0
    return {
        "long": (net_tp_price("LONG", 1.0, 1.0, f, net_pct) - 1.0) * 100.0,
        "short": (1.0 - net_tp_price("SHORT", 1.0, 1.0, f, net_pct)) * 100.0,
    }


def calc_liq_price(side, entry, leverage, info=None):
    lev = max(1.0, float(leverage))
    maint = PAPER_MAINT_MARGIN_PCT / 100.0
    raw = entry * (1.0 - (1.0 / lev) + maint) if side == "LONG" else entry * (1.0 + (1.0 / lev) - maint)
    return to_tick(max(0.0, raw), info)


# =====================================================================
#  LIVE EXECUTION LAYER  (real orders - CoinSwitch PRO Futures)
# =====================================================================
LEV_SET = {}
TERMINAL_WORDS = ("EXEC", "CANCEL", "REJECT", "EXPIRE", "FAIL")


def _num(v, default=0.0):
    try:
        return float(v)
    except Exception:
        return default


def live_save():
    try:
        payload = {
            "positions": STATE["positions"],
            "risk": STATE["risk"],
            "traded_candle_ts": STATE["traded_candle_ts"],
            "last_close_time": STATE["last_close_time"],
            "trades": STATE["trades"][-200:],
            "settings": STATE["settings"],
        }
        tmp = LIVE_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, LIVE_STATE_FILE)
    except Exception as exc:
        STATE["last_error"] = "live state save failed: " + str(exc)[:200]


def live_load():
    try:
        if not os.path.exists(LIVE_STATE_FILE):
            return
        with open(LIVE_STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        STATE["positions"] = data.get("positions") or {}
        STATE["risk"].update(data.get("risk", {}))
        STATE["traded_candle_ts"] = data.get("traded_candle_ts")
        STATE["last_close_time"] = data.get("last_close_time", 0.0)
        STATE["trades"] = data.get("trades", [])
        saved = data.get("settings")
        if isinstance(saved, dict):
            for k in STATE["settings"]:
                if k in saved:
                    STATE["settings"][k] = saved[k]
        STATE["settings"]["auto"] = False   # LIVE: restart ke baad AUTO hamesha OFF, haath se ON karein
        record("Live state restored from " + LIVE_STATE_FILE + " | AUTO OFF (restart ke baad manually ON karein)")
    except Exception as exc:
        STATE["last_error"] = "live state load failed: " + str(exc)[:200]


# ---------------- exchange reads ----------------
def _fetch_wallet():
    data = unwrap(require_client().wallet_balance())
    rows = data.get("base_asset_balances", []) if isinstance(data, dict) else []
    bal = {}
    for r in rows:
        if str(r.get("base_asset", "")).upper() == "USDT":
            bal = r.get("balances", {}) or {}
            break
    if not bal:
        raise CoinSwitchError(f"Wallet response me USDT balance nahi mila: {str(data)[:200]}")
    return {
        "available": _num(bal.get("total_available_balance")),
        "blocked": _num(bal.get("total_blocked_balance")),
        "total": _num(bal.get("total_balance")),
        "source": "COINSWITCH LIVE WALLET",
    }


def wallet_info(max_age=8.0, stale=120.0):
    return cached_call("wallet", max_age, _fetch_wallet, stale)


def ex_positions(symbol):
    data = unwrap(require_client().positions(symbol))
    if isinstance(data, dict):
        data = data.get("positions", [data] if data.get("symbol") else [])
    return data if isinstance(data, list) else []


def ex_position(symbol):
    """Exchange par open position (dict) ya None. Network error par exception (None nahi)."""
    for p in ex_positions(symbol):
        if (
            str(p.get("symbol", "")).upper() == symbol.upper()
            and _num(p.get("position_size")) > 0
            and str(p.get("status", "OPEN")).upper() == "OPEN"
        ):
            return p
    return None


def _order_from_status(resp):
    d = unwrap(resp)
    if isinstance(d, dict) and isinstance(d.get("order"), dict):
        return d["order"]
    return d if isinstance(d, dict) else {}


def _is_terminal(o):
    st = str(o.get("status", "")).upper()
    return any(w in st for w in TERMINAL_WORDS)


def _executed(o):
    return bool(o) and "EXEC" in str(o.get("status", "")).upper() and _num(o.get("exec_quantity"), 1.0) > 0


def _wait_order(order_id, timeout=8.0):
    end = time.time() + timeout
    last = {}
    while time.time() < end:
        try:
            last = _order_from_status(require_client().order_status(order_id))
            if _is_terminal(last):
                return last
        except CoinSwitchError:
            pass
        time.sleep(1.2)
    return last


def _wait_for_position(symbol, timeout):
    end = time.time() + timeout
    while True:
        ex = ex_position(symbol)
        if ex:
            return ex
        if time.time() >= end:
            return None
        time.sleep(1.2)


def _wait_gone(symbol, timeout):
    end = time.time() + timeout
    while True:
        if ex_position(symbol) is None:
            return True
        if time.time() >= end:
            return False
        time.sleep(1.2)


def get_position(coin):
    return STATE["positions"].get(coin)


def calc_unrealised(pos, price):
    entry = float(pos["entry"])
    qty = float(pos["qty"])
    return (price - entry) * qty if pos["side"] == "LONG" else (entry - price) * qty


def _pos_from_exchange(coin, ex, adopted=False):
    entry = _num(ex.get("avg_entry_price"))
    return {
        "coin": coin, "symbol": coin + "USDT",
        "side": str(ex.get("position_side", "")).upper(),
        "entry": entry, "qty": _num(ex.get("position_size")),
        "margin": _num(ex.get("position_margin")),
        "leverage": int(_num(ex.get("leverage"), 1)),
        "sl": 0.0, "tp": 0.0, "liq": _num(ex.get("liquidation_price")),
        "fee_open": 0.0, "opened": now_ist(), "opened_ts": time.time(),
        "candle_low": entry, "candle_high": entry, "candle_ts": None,
        "auto": False, "tf": STATE["settings"].get("strategy_tf", "1m"),
        "sl_order_id": None, "tp_order_id": None, "adopted": bool(adopted),
    }


# ---------------- exchange writes ----------------
def ensure_leverage(symbol, lev):
    if LEV_SET.get(symbol) == lev:
        return
    c = require_client()
    try:
        cur = find_num(unwrap(c.get_leverage(symbol)), {"leverage"})
        if cur is not None and int(cur) == int(lev):
            LEV_SET[symbol] = lev
            return
    except Exception:
        pass
    try:
        c.update_leverage(symbol, int(lev))
    except CoinSwitchError as exc:
        raise CoinSwitchError(f"Leverage {lev}x set nahi hua (order nahi bheja): {exc}")
    LEV_SET[symbol] = lev
    record(f"⚙️ {symbol} leverage {lev}x set")


def place_protection(symbol, side, sl=None, tp=None):
    """Exchange-side STOP_MARKET (SL) + TAKE_PROFIT_MARKET (Net TP). Dono pure position par, reduce_only."""
    close_side = "SELL" if side == "LONG" else "BUY"
    c = require_client()
    sl_id = tp_id = None
    if sl and float(sl) > 0:
        r = unwrap(c.place_order(symbol, close_side, "STOP_MARKET", 0, trigger_price=float(sl), reduce_only=True))
        sl_id = r.get("order_id") if isinstance(r, dict) else None
        if not sl_id:
            raise CoinSwitchError(f"SL order id nahi mila: {str(r)[:200]}")
    if tp and float(tp) > 0:
        try:
            r = unwrap(c.place_order(symbol, close_side, "TAKE_PROFIT_MARKET", 0, trigger_price=float(tp), reduce_only=True))
            tp_id = r.get("order_id") if isinstance(r, dict) else None
        except Exception as exc:
            record(f"⚠️ {symbol} Net TP order set nahi hua ({str(exc)[:150]}) - sirf SL active hai")
    return sl_id, tp_id


def replace_protection(coin, new_sl=None, new_tp=None):
    pos = STATE["positions"][coin]
    c = require_client()
    for kind, newv in (("sl", new_sl), ("tp", new_tp)):
        if newv is None:
            continue
        old = pos.get(kind + "_order_id")
        sl_id, tp_id = place_protection(pos["symbol"], pos["side"], newv if kind == "sl" else None, newv if kind == "tp" else None)
        new_id = sl_id if kind == "sl" else tp_id
        if not new_id:
            raise CoinSwitchError(f"{kind.upper()} order exchange par set nahi hua; purana order rakha gaya.")
        if old:
            try:
                c.cancel_order(old)
            except Exception as exc:
                record(f"⚠️ purana {kind.upper()} order cancel nahi hua: {str(exc)[:120]}")
        pos[kind + "_order_id"] = new_id
        pos[kind] = float(newv)
    live_save()


def _market_close(symbol, side, qty):
    close_side = "SELL" if side == "LONG" else "BUY"
    c = require_client()
    try:
        return unwrap(c.place_order(symbol, close_side, "MARKET", float(qty), reduce_only=True))
    except CoinSwitchError as exc:
        # sirf tab bina reduce_only retry jab error khud reduce_only ke baare me ho (warna naya opposite position khul sakta hai)
        if "AMBIGUOUS" not in str(exc) and "reduce" in str(exc).lower():
            return unwrap(c.place_order(symbol, close_side, "MARKET", float(qty)))
        raise


def _finalize_trade(coin, pos, exit_px, fee_close, reason):
    entry = float(pos["entry"])
    qty = float(pos["qty"])
    fee_open = float(pos.get("fee_open", 0.0))
    gross = (exit_px - entry) * qty if pos["side"] == "LONG" else (entry - exit_px) * qty
    net_pnl = gross - fee_open - fee_close
    closed_at = now_ist()
    trade = {
        "opened": pos.get("opened", "--"), "closed": closed_at, "day": closed_at[:10],
        "coin": coin, "side": pos["side"], "entry": round(entry, 6), "exit": round(exit_px, 6),
        "qty": qty, "leverage": pos["leverage"], "margin": float(pos.get("margin", 0.0)),
        "net": round(net_pnl, 6), "reason": reason, "tf": pos.get("tf", "1m"),
    }
    STATE["positions"].pop(coin, None)
    STATE["trades"].append(trade)
    del STATE["trades"][:-500]
    record_trade_result(net_pnl)
    STATE["last_close_time"] = time.time()
    _CACHE.pop("wallet", None)
    record(f"🔴 LIVE {coin} {pos['side']} CLOSE ({reason}) @ {px_both(exit_px)} | Net PnL: {money(net_pnl)} (fills+fees se)")
    live_save()
    return trade


def _handle_external_close(coin, pos):
    """Position exchange par band mil gayi (SL/TP/liquidation/manual) - state saaf karo aur trade log karo."""
    c = require_client()

    def _st(oid):
        if not oid:
            return None
        try:
            return _order_from_status(c.order_status(oid))
        except Exception:
            return None

    sl_o = _st(pos.get("sl_order_id"))
    tp_o = None if _executed(sl_o) else _st(pos.get("tp_order_id"))
    if _executed(sl_o):
        reason, o = "EXCHANGE SL TRIGGER", sl_o
    elif _executed(tp_o):
        reason, o = "EXCHANGE NET TP", tp_o
    else:
        reason, o = "EXCHANGE CLOSE (liq/manual/unknown)", None
    try:
        c.cancel_all(pos["symbol"])
    except Exception as exc:
        record(f"⚠️ cleanup cancel_all fail: {str(exc)[:120]}")
    exit_px = _num(o.get("avg_execution_price")) if o else 0.0
    fee_close = _num(o.get("execution_fee")) if o else 0.0
    if exit_px <= 0:
        try:
            exit_px = price_cached(coin, 1.0)[0]
        except Exception:
            exit_px = float(pos["entry"])
    if fee_close <= 0:
        fee_close = float(pos["qty"]) * exit_px * TAKER_FEE_PCT / 100.0
    return _finalize_trade(coin, pos, exit_px, fee_close, reason)


def sync_live_position(coin, pos, force=False):
    now = time.time()
    if not force and now - pos.get("synced", 0.0) < SYNC_SEC:
        return
    pos["synced"] = now
    ex = ex_position(pos["symbol"])
    if ex is None:
        # naya khula position kabhi-kabhi 1-2 sec positions API me nahi dikhta: 2 baar miss + 20s grace
        if now - pos.get("opened_ts", 0.0) < 20.0 and not force:
            return
        pos["miss"] = pos.get("miss", 0) + 1
        if pos["miss"] >= 2 or force:
            _handle_external_close(coin, pos)
        return
    pos["miss"] = 0
    qty = _num(ex.get("position_size"))
    if qty > 0 and abs(qty - float(pos["qty"])) > 1e-12:
        record(f"ℹ️ {coin} qty exchange se update: {pos['qty']} -> {qty}")
        pos["qty"] = qty
    ent = _num(ex.get("avg_entry_price"))
    if ent > 0:
        pos["entry"] = ent
    liq = _num(ex.get("liquidation_price"))
    if liq > 0:
        pos["liq"] = liq


def open_live_position(coin, side, margin, leverage, auto=False, candle_low=0.0, candle_high=0.0, candle_ts=None):
    margin = D(margin)
    if margin < D(MIN_MARGIN_USDT):
        raise CoinSwitchError(f"Margin kam se kam {D(MIN_MARGIN_USDT)} USDT hona chahiye.")
    if margin > D(MAX_MARGIN_USDT):
        raise CoinSwitchError(f"Per-trade margin {D(MAX_MARGIN_USDT)} USDT cap se zyada hai.")
    side = str(side).upper()
    if side not in ("LONG", "SHORT"):
        raise CoinSwitchError("Side LONG ya SHORT hona chahiye.")
    leverage = int(leverage)
    symbol = coin + "USDT"
    s = STATE["settings"]

    with LOCK:
        if coin in STATE["positions"]:
            raise CoinSwitchError(f"{symbol} par pehle se position khuli hai.")

        price, _ = price_cached(coin, 1.0)
        info = get_instrument(symbol)
        if info:
            lev_min, lev_max = D(info.get("min_leverage", 1)), D(info.get("max_leverage", 100))
            if D(leverage) < lev_min or D(leverage) > lev_max:
                raise CoinSwitchError(f"Leverage allowed range {lev_min}-{lev_max}x hai.")
        est_entry = to_tick(price, info)
        qty_step = D(info.get("base_quantity_step_size", info.get("lot_size", "0.001"))) if info else D("0.001")
        qty = round_step(D(margin) * D(leverage) / D(str(est_entry)), qty_step)
        min_qty = D(info.get("min_base_quantity", "0")) if info else D("0")
        if qty < min_qty or qty <= 0:
            raise CoinSwitchError(f"{symbol}: calculated qty {qty} minimum {min_qty} se kam hai.")

        plan = f"{coin} {side} MARKET qty {qty} | Lev {leverage}x | Margin {margin} USDT | ~{px_both(price)}"
        if not LIVE_ARMED:
            record("🧪 DRY-RUN (order NAHI bheja): " + plan)
            raise CoinSwitchError(
                "DRY-RUN: order exchange par nahi bheja. Live ke liye Render me LIVE_ORDERS=1 aur "
                f"LIVE_CONFIRM={LIVE_CONFIRM_PHRASE} set karein."
            )

        if ex_position(symbol):
            raise CoinSwitchError(f"{symbol} par exchange me pehle se position khuli hai - naya order nahi bheja.")
        wal = cached_call("wallet", 0.0, _fetch_wallet, 0.0)
        if wal["available"] < float(margin) * 1.03:
            raise CoinSwitchError(f"Wallet me sirf {wal['available']:.4f} USDT available hai, {float(margin) * 1.03:.4f} chahiye.")
        ensure_leverage(symbol, leverage)

        order_side = "BUY" if side == "LONG" else "SELL"
        order_id, ambiguous = None, False
        record("🔴 LIVE ORDER bhej raha hoon: " + plan)
        try:
            r = unwrap(require_client().place_order(symbol, order_side, "MARKET", float(qty)))
            order_id = r.get("order_id") if isinstance(r, dict) else None
        except CoinSwitchError as exc:
            if "AMBIGUOUS" not in str(exc):
                raise
            ambiguous = True
            record(f"⚠️ Order response ambiguous, position se verify kar raha hoon: {str(exc)[:160]}")

        ex = _wait_for_position(symbol, FILL_WAIT_SEC)
        if not ex:
            if order_id:
                try:
                    require_client().cancel_order(order_id)
                except Exception:
                    pass
                ex = _wait_for_position(symbol, 4.0)
            if not ex:
                if ambiguous:
                    halt_auto("Order status unknown - exchange par manually check karein")
                raise CoinSwitchError("Order ke baad exchange par position nahi mili (order reject/cancel ya fill pending). Exchange check karein.")

        entry = _num(ex.get("avg_entry_price"))
        qty_f = _num(ex.get("position_size"))
        liq = _num(ex.get("liquidation_price"))
        lev_ex = int(_num(ex.get("leverage"), leverage))
        fee_open = qty_f * entry * TAKER_FEE_PCT / 100.0
        if order_id:
            try:
                f = _num(_order_from_status(require_client().order_status(order_id)).get("execution_fee"))
                if f > 0:
                    fee_open = f
            except Exception:
                pass

        sl_pct = s["sl"] / 100.0
        sl = to_tick(entry * (1.0 - sl_pct) if side == "LONG" else entry * (1.0 + sl_pct), info)
        tp = tp_to_tick(side, net_tp_price(side, entry, qty_f, fee_open, s["tp_net_pct"]), info)

        pos = {
            "coin": coin, "symbol": symbol, "side": side, "entry": entry, "qty": qty_f,
            "margin": float(margin), "leverage": lev_ex, "sl": sl, "tp": tp, "liq": liq,
            "fee_open": fee_open, "opened": now_ist(), "opened_ts": time.time(),
            "candle_low": float(candle_low) if candle_low else entry,
            "candle_high": float(candle_high) if candle_high else entry,
            "candle_ts": candle_ts, "auto": bool(auto), "tf": s.get("strategy_tf", "1m"),
            "sl_order_id": None, "tp_order_id": None, "adopted": False,
        }
        STATE["positions"][coin] = pos    # pehle register: protection fail ho tab bhi bot isse manage kare
        if auto:
            STATE["risk"]["trades"] += 1
            if candle_ts is not None:
                STATE["traded_candle_ts"] = candle_ts
        _CACHE.pop("wallet", None)
        live_save()

        try:
            sl_id, tp_id = place_protection(symbol, side, sl, tp)
        except Exception as exc:
            record(f"🚨 SL/TP exchange par set nahi hua ({str(exc)[:200]}) - position turant band kar raha hoon")
            try:
                close_live_position(coin, "SL PLACE FAILED")
            except Exception as exc2:
                halt_auto("SL set fail + close fail - exchange par TURANT manually band karein")
                record(f"🚨🚨 CLOSE BHI FAIL: {str(exc2)[:200]}")
            raise CoinSwitchError(f"SL exchange par set nahi hua, position band ki: {exc}")
        pos["sl_order_id"], pos["tp_order_id"] = sl_id, tp_id

        net_target = qty_f * entry * s["tp_net_pct"] / 100.0
        record(
            f"🔴 LIVE {coin} {side} {'AUTO' if auto else 'MANUAL'} OPEN @ {px_both(entry)} | Qty {qty_f} | "
            f"Lev {lev_ex}x | Liq {px(liq)} | SL {px(sl)} | Net TP {px(tp)} [target {money(net_target)}]"
        )
        live_save()
        return pos


def close_live_position(coin, reason="MANUAL CLOSE", exit_override=None):
    symbol = coin + "USDT"
    with LOCK:
        pos = STATE["positions"].get(coin)
        ex = ex_position(symbol)
        if not ex:
            if pos:
                _handle_external_close(coin, pos)
            return {"message": "Exchange par is coin ki koi open position nahi hai."}
        if not pos:
            pos = _pos_from_exchange(coin, ex, adopted=True)
            STATE["positions"][coin] = pos
        side = str(ex.get("position_side") or pos["side"]).upper()
        c = require_client()

        try:
            c.cancel_all(symbol)    # SL/TP hatao (warna reduce-only close ke saath takra sakte hain)
        except Exception as exc:
            record(f"⚠️ {symbol} cancel_all fail: {str(exc)[:150]}")

        last_err, close_o, qty_last = None, None, _num(ex.get("position_size"))
        for _attempt in range(3):
            cur = ex_position(symbol)
            if not cur:
                break
            qty_last = _num(cur.get("position_size"))
            try:
                r = _market_close(symbol, side, qty_last)
                oid = r.get("order_id") if isinstance(r, dict) else None
                if oid:
                    close_o = _wait_order(oid, 8.0)
            except CoinSwitchError as exc:
                last_err = exc
                record(f"⚠️ {symbol} close order error: {str(exc)[:200]}")
            if _wait_gone(symbol, 8.0):
                break

        if ex_position(symbol):
            try:
                sl_id, tp_id = place_protection(symbol, side, pos.get("sl"), pos.get("tp"))
                pos["sl_order_id"], pos["tp_order_id"] = sl_id, tp_id
            except Exception as exc:
                record(f"🚨 Protection dobara set nahi hui: {str(exc)[:150]}")
            live_save()
            halt_auto("Close order fill nahi hua - exchange par manually check karein")
            raise CoinSwitchError(f"{symbol} position close nahi hui: {last_err or 'fill confirm nahi hua'}")

        exit_px = _num(close_o.get("avg_execution_price")) if close_o else 0.0
        if exit_px <= 0:
            exit_px = float(exit_override) if exit_override else price_cached(coin, 1.0)[0]
        fee_close = _num(close_o.get("execution_fee")) if close_o else 0.0
        if fee_close <= 0:
            fee_close = qty_last * exit_px * TAKER_FEE_PCT / 100.0
        pos["qty"] = qty_last or pos["qty"]
        return _finalize_trade(coin, pos, exit_px, fee_close, reason)


def reconcile_startup():
    """Start/resync par exchange ko source of truth maano (state file /tmp me ud sakti hai)."""
    coins = set(STATE["positions"].keys())
    coins.add(STATE["settings"].get("auto_coin", "SOL"))
    adopted = []
    for coin in sorted(coins):
        symbol = coin + "USDT"
        ex = ex_position(symbol)
        pos = STATE["positions"].get(coin)
        if ex and not pos:
            STATE["positions"][coin] = _pos_from_exchange(coin, ex, adopted=True)
            adopted.append(coin)
            record(f"⚠️ {symbol} par exchange me bot ke bina khuli position mili (side {ex.get('position_side')}) - adopt ki; SL/TP bot ne set nahi kiye")
        elif pos and not ex:
            _handle_external_close(coin, pos)
        elif ex and pos:
            sync_live_position(coin, pos, force=True)
    if adopted:
        halt_auto("Exchange par unmanaged position mili - check karke Close ya Resume karein")
    record("🔴 LIVE ARMED: real orders chalu" if LIVE_ARMED else "🧪 DRY-RUN mode: order nahi jayega (LIVE_ORDERS=1 + LIVE_CONFIRM chahiye)")
    live_save()


def _candle_body_info(c):
    op = float(c["open"])
    cl = float(c["close"])
    if op <= 0:
        return "FLAT", op, cl, 0.0
    body_pct = abs(cl - op) / op * 100.0
    if body_pct < MIN_BODY_PCT:
        return "FLAT", op, cl, body_pct
    if cl > op:
        return "BULL", op, cl, body_pct
    return "BEAR", op, cl, body_pct


def _check_completed_reversal_break_exit(side, closed_candles, price, break_pct):
    if not closed_candles or len(closed_candles) < 2 or price <= 0:
        return None
    c_prev = closed_candles[-2]
    c_done = closed_candles[-1]
    d_done, _, _, _ = _candle_body_info(c_done)
    brk = max(0.0, float(break_pct)) / 100.0

    if side == "SHORT":
        ref_high = float(c_prev["high"])
        target_high = ref_high * (1.0 + brk)
        if d_done == "BULL" and price >= target_high:
            return f"REV CANDLE + {break_pct:.2f}% HIGH BREAK"
    elif side == "LONG":
        ref_low = float(c_prev["low"])
        target_low = ref_low * (1.0 - brk)
        if d_done == "BEAR" and price <= target_low:
            return f"REV CANDLE + {break_pct:.2f}% LOW BREAK"
    return None


def _try_close(coin, pos, reason):
    if time.time() < pos.get("close_retry_after", 0.0):
        return
    try:
        close_live_position(coin, reason)
    except Exception as exc:
        p = STATE["positions"].get(coin) or pos
        p["close_fails"] = p.get("close_fails", 0) + 1
        p["close_retry_after"] = time.time() + 20.0
        record(f"❌ CLOSE FAILED ({p['close_fails']}) {coin} [{reason}]: {str(exc)[:250]}")
        if p["close_fails"] >= 3:
            halt_auto("Close baar-baar fail - exchange par manually check karein")


def monitor_live_position(coin, price, pos, candles=None):
    if not pos or price <= 0:
        return
    try:
        sync_live_position(coin, pos)
    except Exception as exc:
        STATE["last_error"] = "sync: " + str(exc)[:200]
        return
    pos = STATE["positions"].get(coin)
    if not pos:
        return

    # Exchange SL fail/late ho to bot-side backstop
    sl = float(pos.get("sl", 0) or 0)
    bk = SL_BACKSTOP_PCT / 100.0
    if sl > 0:
        if pos["side"] == "LONG" and price <= sl * (1.0 - bk):
            _try_close(coin, pos, "SL BACKSTOP")
            return
        if pos["side"] == "SHORT" and price >= sl * (1.0 + bk):
            _try_close(coin, pos, "SL BACKSTOP")
            return

    try:
        tf = pos.get("tf") or STATE["settings"].get("strategy_tf", "1m")
        all_cs = candles if candles is not None else live_candles(coin, tf, price, 30.0)
        closed_cs = all_cs[:-1] if len(all_cs) >= 3 else []
        break_pct = float(STATE["settings"].get("rev_break_pct", DEFAULT_REV_BREAK_PCT))
        reason = _check_completed_reversal_break_exit(pos["side"], closed_cs, price, break_pct)
        if reason:
            _try_close(coin, pos, f"{reason} ({tf})")
    except Exception:
        pass


def _risk_roll():
    r = STATE["risk"]
    today = now_ist("%Y-%m-%d")
    if r["day"] != today:
        r.update({"day": today, "trades": 0, "pnl": 0.0, "consec_losses": 0})
    return r


def halt_auto(reason):
    STATE["settings"]["auto"] = False
    STATE["risk"]["halted"] = reason
    record("AUTO HALTED: " + str(reason))


def risk_block_reason():
    r = _risk_roll()
    if r["halted"]:
        return f"HALTED: {r['halted']}"
    if r["pnl"] <= -abs(MAX_DAILY_LOSS_USDT):
        halt_auto(f"Daily loss limit {MAX_DAILY_LOSS_USDT} USDT hit")
        return f"Daily loss limit {MAX_DAILY_LOSS_USDT} USDT hit"
    if r["trades"] >= MAX_TRADES_PER_DAY:
        halt_auto("Max trades/day reached")
        return "Max trades/day reached"
    if r["consec_losses"] >= MAX_CONSEC_LOSSES:
        halt_auto(f"{MAX_CONSEC_LOSSES} consecutive losses hit")
        return f"{MAX_CONSEC_LOSSES} consecutive losses hit"
    rem = AUTO_COOLDOWN_SEC - (time.time() - STATE["last_close_time"])
    if rem > 0:
        return f"Cooldown {int(rem) + 1}s"
    return None


def record_trade_result(pnl):
    r = _risk_roll()
    r["pnl"] += float(pnl)
    r["consec_losses"] = (r["consec_losses"] + 1) if pnl < 0 else 0


def _evaluate_body_chain(candles, price, tol_pct):
    closed = candles[:-1] if candles and len(candles) >= 3 else candles
    if not closed or len(closed) < 2:
        return {"signal": None, "rev_status": "Wait candles", "summary": "Candles wait (<3)"}

    c1, c2 = closed[-2], closed[-1]
    c3_open = float(candles[-1]["open"]) if candles and len(candles) >= 3 else float(c2["close"])
    d1, _s1, e1, b1_pct = _candle_body_info(c1)
    d2, s2, e2, b2_pct = _candle_body_info(c2)

    def _near(a, b):
        if b <= 0:
            return False
        return (abs(a - b) / b * 100.0) <= tol_pct

    gap12_pct = (abs(s2 - e1) / e1 * 100.0) if e1 > 0 else 999.0
    gap23_pct = (abs(c3_open - e2) / e2 * 100.0) if e2 > 0 else 999.0

    signal = None
    if d1 in ("BULL", "BEAR") and d1 == d2:
        c2_from_c1 = _near(s2, e1)
        c3_from_c2 = _near(c3_open, e2)
        if c2_from_c1 and c3_from_c2:
            signal = "LONG" if d1 == "BULL" else "SHORT"
            summary = f"2x {d1} body-chain matched -> {signal}"
        else:
            summary = f"2x {d1} | gap12={gap12_pct:.3f}%, gap23={gap23_pct:.3f}% (tol {tol_pct}%)"
    else:
        summary = f"C1:{d1} ({b1_pct:.2f}%), C2:{d2} ({b2_pct:.2f}%) | need 2 same-side body-chain"

    rev_status = "Waiting completed reversal + prev high/low % break"
    if len(closed) >= 2 and price > 0:
        brk = max(0.0, float(STATE["settings"].get("rev_break_pct", DEFAULT_REV_BREAK_PCT))) / 100.0
        if d2 == "BULL":
            tgt = float(c1["high"]) * (1.0 + brk)
            rev_status = f"Done BULL | Short exit >= {px(tgt)} (+{brk*100:.2f}% over C1 high)"
        elif d2 == "BEAR":
            tgt = float(c1["low"]) * (1.0 - brk)
            rev_status = f"Done BEAR | Long exit <= {px(tgt)} (-{brk*100:.2f}% below C1 low)"

    return {
        "signal": signal,
        "rev_status": rev_status,
        "d1": d1,
        "d2": d2,
        "c1_end": e1,
        "c2_start": s2,
        "c2_end": e2,
        "c3_open": c3_open,
        "c3_ts": candles[-1]["time"] if candles else c2["time"],
        "summary": summary,
    }


def check_auto_strategy(coin, price, candles):
    s = STATE["settings"]
    if not s["auto"] or not candles:
        return
    if get_position(coin):
        return

    tf = s.get("strategy_tf", "1m")
    lag = FEED_LAG.get((coin, tf), 0)
    if lag > 0:
        set_diag(coin, f"{tf} {coin}: kline feed {lag} candle peeche hai - trade skip (stale data)")
        return
    tol_pct = float(s.get("body_tol_pct", DEFAULT_BODY_TOL_PCT))
    ev = _evaluate_body_chain(candles, price, tol_pct)
    c3_ts = ev.get("c3_ts")

    block = risk_block_reason()
    if block:
        set_diag(coin, f"{tf} {coin}: {ev['summary']} | {block}")
        return

    if s.get("one_trade_per_candle", True) and c3_ts is not None and STATE.get("traded_candle_ts") == c3_ts:
        set_diag(coin, f"{tf} {coin}: {ev['summary']} | Is candle par trade ho chuki")
        return

    set_diag(coin, f"{tf} {coin}: {ev['summary']}")

    sig = ev.get("signal")
    if sig in ("LONG", "SHORT"):
        live_c = candles[-1]
        c_low = min(float(live_c["low"]), price)
        c_high = max(float(live_c["high"]), price)
        if time.time() < STATE.get("open_retry_after", 0.0):
            set_diag(coin, f"{tf} {coin}: signal {sig} | order retry cooldown")
            return
        STATE["traded_candle_ts"] = c3_ts   # ek candle par ek hi order attempt
        try:
            open_live_position(coin, sig, s["amount"], s["leverage"], True, c_low, c_high, c3_ts)
            STATE["open_fails"] = 0
        except Exception as exc:
            msg = str(exc)
            if msg.startswith("DRY-RUN"):
                return
            STATE["open_fails"] = STATE.get("open_fails", 0) + 1
            STATE["open_retry_after"] = time.time() + 60.0
            record(f"❌ AUTO OPEN FAILED ({STATE['open_fails']}/3) {coin} {sig}: {msg[:300]}")
            if STATE["open_fails"] >= 3:
                halt_auto("3 consecutive order failures")


BG_THREAD = None
BOT_STATUS = "not started"
START_LOCK = threading.Lock()


def background_guard():
    try:
        background_bot()
    except BaseException as exc:
        STATE["worker_death"] = repr(exc)[:300]
        record("WORKER DIED: " + repr(exc)[:200])


def ensure_worker():
    global BG_THREAD, BOT_STATUS
    if CLIENT is None or not DASHBOARD_PASSWORD:
        return
    if BG_THREAD is not None and BG_THREAD.is_alive():
        return
    with START_LOCK:
        if BG_THREAD is not None and BG_THREAD.is_alive():
            return
        BG_THREAD = threading.Thread(target=background_guard, daemon=True, name="live-body-worker")
        BG_THREAD.start()
        BOT_STATUS = "running"


def background_bot():
    try:
        reconcile_startup()
    except Exception as exc:
        record("Startup reconcile error: " + str(exc)[:250])
    while True:
        HB["loop"] = time.time()
        try:
            s = STATE["settings"]
            coins = set(STATE["positions"].keys())
            auto_coin = s.get("auto_coin", "SOL")
            if s["auto"]:
                coins.add(auto_coin)
            if not coins:
                time.sleep(2)
                continue
            fx_rate()
            for coin in sorted(coins):
                price, _ = price_cached(coin, 1.5)
                if price <= 0:
                    continue
                STATE["last_price"] = price
                STATE["last_time"] = time.time()
                stf = s.get("strategy_tf", "1m")
                candles_stf = live_candles(coin, stf, price)
                with LOCK:
                    pos = get_position(coin)
                    if pos:
                        monitor_live_position(coin, price, pos, candles_stf)
                    if bool(s["auto"]) and coin == auto_coin and not get_position(coin):
                        check_auto_strategy(coin, price, candles_stf)
            STATE["last_error"] = None
            now = time.time()
            if HB["in_error"]:
                record(f"✅ Market feed recovered | error {int(now - HB['err_since'])}s raha")
                HB["in_error"] = False
            HB["ok"] = now
        except Exception as exc:
            msg = str(exc)
            rate_limited = "HTTP 429" in msg
            key = "429" if rate_limited else msg
            now = time.time()
            day = now_ist("%Y-%m-%d")
            if HB["err_day"] != day:
                HB["err_day"], HB["err"] = day, 0
            HB["err"] += 1
            if not HB["in_error"]:
                HB["in_error"], HB["err_since"] = True, now
            if key != LAST_LOG["key"] or now - LAST_LOG["t"] > 300:
                record("LIVE BOT error: " + msg)
                LAST_LOG["key"], LAST_LOG["t"] = key, now
            STATE["last_error"] = msg
            if rate_limited:
                time.sleep(max(2.0, RATE["until"] - time.time()))
        time.sleep(2.0)


def auth_required():
    if not DASHBOARD_PASSWORD:
        return Response("Set DASHBOARD_PASSWORD in Render Environment before using this app.", 503)
    auth = request.authorization
    if (
        not auth
        or not hmac.compare_digest(auth.username or "", DASHBOARD_USER)
        or not hmac.compare_digest(auth.password or "", DASHBOARD_PASSWORD)
    ):
        return Response("Login required", 401, {"WWW-Authenticate": "Basic realm=FutureV2LiveBot"})
    return None


@app.before_request
def protect_dashboard():
    ensure_worker()
    if request.path == "/healthz":
        return None
    return auth_required()


HTML = """
<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>LIVE Futures V2 Bot — Body-to-Body Chain</title>
<style>
body{font-family:Arial,sans-serif;text-align:center;padding:8px;background:#0f172a;color:#f1f5f9;margin:0}
button{padding:9px 14px;margin:3px;font-size:13px;border-radius:8px;border:1px solid #334155;background:#1e293b;color:#f8fafc;cursor:pointer;font-weight:600}
button:hover{background:#334155}
.long{background:#16a34a;color:#fff;border-color:#15803d}
.long:hover{background:#15803d}
.short{background:#dc2626;color:#fff;border-color:#b91c1c}
.short:hover{background:#b91c1c}
.close{background:#334155;color:#fff;border-color:#475569}
.tf{background:#1e293b;color:#cbd5e1}.tf.active{background:#3b82f6;color:#fff;border-color:#2563eb}
.box{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:12px;margin:10px auto;max-width:900px;text-align:left;box-shadow:0 4px 14px rgba(0,0,0,0.25)}
input,select{padding:7px;margin:4px;font-size:13px;width:105px;border:1px solid #475569;border-radius:6px;background:#0f172a;color:#f8fafc}
.hlbox{background:#0f172a;border:1px solid #3b82f6;border-radius:8px;padding:10px;margin-top:8px}
.tpbox{background:#052e16;border:1px solid #22c55e;border-radius:8px;padding:8px;margin-top:8px;color:#dcfce7}
.slbox{background:#450a0a;border:1px solid #ef4444;border-radius:8px;padding:8px;margin-top:6px;color:#fee2e2}
.liqbox{background:#27272a;border:1px solid #f59e0b;border-radius:8px;padding:8px;margin-top:6px;color:#fef3c7}
.posbox{background:#172554;border:1px solid #60a5fa;border-radius:8px;padding:10px;margin-top:8px}
.today-pnl{padding:8px 10px;border-radius:8px;background:#0f172a;border:1px solid #475569;margin-bottom:8px;font-size:13px}
</style>
</head>
<body>
<h2 style="margin:8px 0">CoinSwitch Futures V2 — LIVE BOT</h2>
<div id="modeBanner" style="background:#7f1d1d;border:1px solid #f87171;border-radius:8px;padding:7px;max-width:900px;margin:6px auto;font-weight:bold;color:#fecaca;font-size:13px">
  🔴 LIVE TRADING MODE: REAL orders, REAL money. Exit: Completed Reversal Candle + Prev Candle High/Low % Break. SL/TP exchange par lagte hain.
</div>
<div>
  <button onclick="load('BTC')">BTC</button>
  <button onclick="load('ETH')">ETH</button>
  <button onclick="load('SOL')">SOL</button>
  <button onclick="load('DOGE')">DOGE</button>
  <button onclick="load('XRP')">XRP</button>
  <button onclick="load('ADA')">ADA</button>
  <button onclick="load('BNB')">BNB</button>
</div>

<h1 id="p" style="margin:8px 0;color:#38bdf8">Loading...</h1>
<div id="rangeBox" class="box" style="font-size:13px;margin:6px auto">🕯️ Live Body-Chain: loading...</div>

<div class="box" style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px;align-items:center">
  <div id="bal" style="color:#34d399;font-weight:bold">💰 Available: --</div>
  <div id="locked" style="color:#fbbf24;font-weight:bold">🔒 Locked: -- | Total: --</div>
  <div id="fx" style="font-size:12px;color:#94a3b8">USDT/INR: loading...</div>
</div>
<div id="hb" style="font-size:12px;margin:4px 0;color:#cbd5e1">🫀 Bot status: loading...</div>

<div class="box">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
    <b>🧾 Recent Closed Trades (Latest 20)</b>
    <span id="todayPnlBadge" class="today-pnl" style="margin:0">Aaj ka Total P&L: --</span>
  </div>
  <div id="tradesBody" style="max-height:180px;overflow:auto;font-family:monospace;font-size:12px;background:#0f172a;padding:8px;border-radius:6px">Abhi koi closed trade nahi</div>
</div>

<div class="box">
  <div id="pos" style="font-weight:bold;font-size:15px">No Position</div>
  <div id="trailInfo" style="color:#c4b5fd;margin-top:4px;font-size:13px">Net TP / Hard SL: -</div>
  <div id="pnl" style="color:#38bdf8;font-weight:bold;margin-top:4px;font-size:14px">Unrealised PnL: USDT 0</div>

  <div id="openTpSlBox" class="posbox" style="display:none">
    <b>🎯 Open Position TP / SL Update (INR ↔ % Sync)</b><br>
    SL %: <input id="pos_sl_pct" type="number" step="0.05" oninput="syncPosFromPct('sl')">
    SL ₹: <input id="pos_sl_inr" type="number" step="1" oninput="syncPosFromInr('sl')"> &nbsp;|&nbsp;
    TP %: <input id="pos_tp_pct" type="number" step="0.05" oninput="syncPosFromPct('tp')">
    TP ₹: <input id="pos_tp_inr" type="number" step="1" oninput="syncPosFromInr('tp')">
    <button class="long" onclick="updateOpenTpSl()">💾 Reset / Apply TP & SL</button>
  </div>

  <div style="margin-top:10px">
    <button class="long" onclick="trade('LONG')">🟢 LONG</button>
    <button class="short" onclick="trade('SHORT')">🔴 SHORT</button>
    <button class="close" onclick="trade('CLOSE')">❌ Close Position</button>
    <button onclick="resyncLive()">🔄 Resync Exchange</button>
  </div>
</div>

<div class="box">
  <b>⚙️ STRATEGY, MARGIN/LEVERAGE & TP/SL SETTINGS</b><br>
  Coin: <select id="auto_coin" onchange="saveSet()">
    <option>BTC</option><option>ETH</option><option selected>SOL</option><option>DOGE</option><option>XRP</option><option>ADA</option><option>BNB</option>
  </select>
  Lev (__MIN_LEV__–__MAX_LEV__x): <input id="lev" type="number" value="__DEF_LEV__" min="__MIN_LEV__" max="__MAX_LEV__" oninput="onMarginLevInput()" onchange="saveSet()">
  Margin USDT (__MIN_MARGIN__–__MAX_MARGIN__): <input id="amt" type="number" value="__DEF_MARGIN__" min="__MIN_MARGIN__" max="__MAX_MARGIN__" step="0.1" oninput="onMarginLevInput()" onchange="saveSet()">
  <br>
  <b>SL %:</b> <input id="sl" type="number" value="1.0" step="0.05" oninput="syncSetFromPct('sl')" onchange="saveSet()">
  <b>SL ₹:</b> <input id="sl_inr" type="number" step="1" oninput="syncSetFromInr('sl')" onchange="saveSet()">
  <b>TP Net %:</b> <input id="tp_net_pct" type="number" value="0.8" step="0.05" oninput="syncSetFromPct('tp')" onchange="saveSet()">
  <b>TP ₹:</b> <input id="tp_inr" type="number" step="1" oninput="syncSetFromInr('tp')" onchange="saveSet()">

  <div class="hlbox">
    <b>🕯️ BODY-TO-BODY CHAIN ENTRY + COMPLETED REVERSAL % BREAK EXIT</b><br>
    TF: <select id="strategy_tf" onchange="stratChanged()"><option value="1m" selected>1m</option><option value="5m">5m</option><option value="15m">15m</option></select>
    Body Tol %: <input id="body_tol_pct" type="number" value="0.05" step="0.01" onchange="stratChanged()">
    Rev Break %: <input id="rev_break_pct" type="number" value="__DEF_REV_BREAK__" step="0.01" min="0" onchange="stratChanged()">
    1 Trade/Candle: <select id="one_trade" onchange="saveSet()"><option value="1" selected>YES</option><option value="0">NO</option></select>
    <div style="font-size:12px;color:#94a3b8;margin-top:4px">
      • Entry: 2 same-side body-to-body candles ke baad 3rd open par.<br>
      • Exit: Jab reversal candle complete ho aur price pichhle candle ke high/low ko <b>Rev Break %</b> se break kare.
    </div>
  </div>

  <div style="margin-top:10px">
    <b>🤖 AUTO LIVE TRADING:</b>
    <select id="auto" onchange="saveSet()">
      <option value="0" selected>OFF</option>
      <option value="1">ON (LIVE)</option>
    </select>
    <span id="autoTxt" style="font-weight:bold;color:#38bdf8">AUTO OFF</span>
    <button class="close" onclick="fetch('/api/kill?close=1',{method:'POST'}).then(()=>{document.getElementById('auto').value='0';document.getElementById('autoTxt').innerText='AUTO OFF';fetchData();})">🛑 STOP + CLOSE</button>
    <button onclick="fetch('/api/auto/resume',{method:'POST'}).then(r=>r.json()).then(d=>{alert(d.ok?'AUTO halt reset ho gaya':'Error');loadSettings();})">♻️ Reset Halt</button>
  </div>
  <div id="tpPreview"></div>
</div>

<div style="margin-top:10px">
  <b>⏱️ CHART TIMEFRAME:</b>
  <button class="tf active" id="tf-1m" onclick="setTF('1m')">1m</button>
  <button class="tf" id="tf-5m" onclick="setTF('5m')">5m</button>
  <button class="tf" id="tf-15m" onclick="setTF('15m')">15m</button>
  <button class="tf" id="tf-1h" onclick="setTF('1h')">1h</button>
</div>

<canvas id="c" width="900" height="360" style="border:1px solid #334155;border-radius:10px;background:#090d16;width:100%;max-width:900px;margin-top:8px"></canvas>

<div class="box">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
    <b>📜 Live Trade & Bot Logs</b>
    <button class="close" onclick="clearLogs()">🗑️ Clear Logs</button>
  </div>
  <div id="h" style="max-height:240px;overflow-y:auto;font-family:monospace;font-size:12px;background:#0f172a;padding:8px;border-radius:6px"></div>
</div>

<script>
let FEE_RT=0.0012, MAINT_PCT=0.5, FX=0, NET_MOVE={long:0,short:0}, STRAT_TF=null, cur='SOL', tf='1m', lastCandles=[], lastPriceUsdt=0, curPos=null, posSyncedFor='';

function setTF(t){
  tf=t;
  document.querySelectorAll('.tf').forEach(b=>b.classList.remove('active'));
  let el=document.getElementById('tf-'+t); if(el) el.classList.add('active');
  fetchData();
}
function load(coin){ cur=coin; posSyncedFor=''; fetchData(); }

function fmtINR(n,d){d=(d==null)?2:d;return '₹'+Number(n).toLocaleString('en-IN',{minimumFractionDigits:d,maximumFractionDigits:d});}
function fmtUSDT(n){return 'USDT '+Number(n).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:4});}
function fmtPUsdt(u){return FX>0?fmtINR(u*FX,2):fmtUSDT(u);}

function getRefUsdt(){
  if(curPos && Number(curPos.entry)>0) return Number(curPos.entry);
  return Number(lastPriceUsdt)||0;
}

function estLiqUsdt(side, entryUsdt, lev){
  if(!entryUsdt || entryUsdt<=0) return 0;
  let L=Math.max(1, Number(lev)||1);
  let m=(MAINT_PCT||0.5)/100;
  return side==='LONG' ? entryUsdt*(1-(1/L)+m) : entryUsdt*(1+(1/L)-m);
}

function syncSetFromPct(kind){
  let ref=getRefUsdt();
  if(!ref || FX<=0) return;
  let side=(curPos&&curPos.side)?curPos.side:'LONG';
  if(kind==='sl'){
    let pct=parseFloat(document.getElementById('sl').value)||0;
    let pxU=side==='LONG'?ref*(1-pct/100):ref*(1+pct/100);
    document.getElementById('sl_inr').value=(pxU*FX).toFixed(2);
  } else {
    let pct=parseFloat(document.getElementById('tp_net_pct').value)||0;
    let mv=(side==='LONG'?Number(NET_MOVE.long):Number(NET_MOVE.short))||pct;
    let pxU=side==='LONG'?ref*(1+mv/100):ref*(1-mv/100);
    document.getElementById('tp_inr').value=(pxU*FX).toFixed(2);
  }
  updateTpSlPreview();
}

function syncSetFromInr(kind){
  let ref=getRefUsdt();
  if(!ref || FX<=0) return;
  let side=(curPos&&curPos.side)?curPos.side:'LONG';
  if(kind==='sl'){
    let inr=parseFloat(document.getElementById('sl_inr').value)||0;
    let pxU=inr/FX;
    let pct=side==='LONG'?((ref-pxU)/ref*100):((pxU-ref)/ref*100);
    document.getElementById('sl').value=Math.max(0.01,pct).toFixed(3);
  } else {
    let inr=parseFloat(document.getElementById('tp_inr').value)||0;
    let pxU=inr/FX;
    let pct=side==='LONG'?((pxU-ref)/ref*100):((ref-pxU)/ref*100);
    document.getElementById('tp_net_pct').value=Math.max(0.01,pct).toFixed(3);
  }
  updateTpSlPreview();
}

function onMarginLevInput(){
  syncSetFromPct('sl');
  syncSetFromPct('tp');
  updateTpSlPreview();
}

function syncPosInputsIfNeeded(){
  let box=document.getElementById('openTpSlBox');
  if(!curPos){ box.style.display='none'; posSyncedFor=''; return; }
  box.style.display='block';
  let key=cur+'_'+curPos.side+'_'+curPos.entry+'_'+curPos.sl+'_'+curPos.tp;
  if(posSyncedFor===key) return;
  posSyncedFor=key;
  let entry=Number(curPos.entry)||0, sl=Number(curPos.sl)||0, tp=Number(curPos.tp)||0;
  let slPct=entry>0 ? Math.abs((entry-sl)/entry*100) : 0;
  let tpPct=entry>0 ? Math.abs((tp-entry)/entry*100) : 0;
  document.getElementById('pos_sl_pct').value=slPct.toFixed(3);
  document.getElementById('pos_tp_pct').value=tpPct.toFixed(3);
  if(FX>0){
    document.getElementById('pos_sl_inr').value=(sl*FX).toFixed(2);
    document.getElementById('pos_tp_inr').value=(tp*FX).toFixed(2);
  }
}

function syncPosFromPct(kind){
  if(!curPos) return;
  let entry=Number(curPos.entry)||0, side=curPos.side;
  if(kind==='sl'){
    let pct=parseFloat(document.getElementById('pos_sl_pct').value)||0;
    let pxU=side==='LONG'?entry*(1-pct/100):entry*(1+pct/100);
    if(FX>0) document.getElementById('pos_sl_inr').value=(pxU*FX).toFixed(2);
  } else {
    let pct=parseFloat(document.getElementById('pos_tp_pct').value)||0;
    let pxU=side==='LONG'?entry*(1+pct/100):entry*(1-pct/100);
    if(FX>0) document.getElementById('pos_tp_inr').value=(pxU*FX).toFixed(2);
  }
}

function syncPosFromInr(kind){
  if(!curPos || FX<=0) return;
  let entry=Number(curPos.entry)||0, side=curPos.side;
  if(kind==='sl'){
    let inr=parseFloat(document.getElementById('pos_sl_inr').value)||0;
    let pxU=inr/FX;
    let pct=side==='LONG'?((entry-pxU)/entry*100):((pxU-entry)/entry*100);
    document.getElementById('pos_sl_pct').value=Math.max(0.01,pct).toFixed(3);
  } else {
    let inr=parseFloat(document.getElementById('pos_tp_inr').value)||0;
    let pxU=inr/FX;
    let pct=side==='LONG'?((pxU-entry)/entry*100):((entry-pxU)/entry*100);
    document.getElementById('pos_tp_pct').value=Math.max(0.01,pct).toFixed(3);
  }
}

async function updateOpenTpSl(){
  if(!curPos) return;
  let slPriceUsdt = (FX>0 && parseFloat(document.getElementById('pos_sl_inr').value)>0)
    ? (parseFloat(document.getElementById('pos_sl_inr').value)/FX)
    : null;
  let tpPriceUsdt = (FX>0 && parseFloat(document.getElementById('pos_tp_inr').value)>0)
    ? (parseFloat(document.getElementById('pos_tp_inr').value)/FX)
    : null;
  let payload={
    coin: cur,
    sl_pct: parseFloat(document.getElementById('pos_sl_pct').value),
    tp_pct: parseFloat(document.getElementById('pos_tp_pct').value),
    sl_price: slPriceUsdt,
    tp_price: tpPriceUsdt
  };
  let r=await fetch('/api/position/tpsl',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  let d=await r.json();
  if(!r.ok||!d.ok){ alert(d.msg||'TP/SL update failed'); return; }
  posSyncedFor='';
  fetchData();
}

async function clearLogs(){
  let r=await fetch('/api/history/clear',{method:'POST'});
  let d=await r.json();
  if(d.ok) fetchData();
}

async function saveSet(){
  let autoVal = document.getElementById('auto').value;
  let payload={
    leverage: document.getElementById('lev').value,
    amount: document.getElementById('amt').value,
    sl: document.getElementById('sl').value,
    auto: autoVal,
    auto_coin: document.getElementById('auto_coin').value,
    strategy_tf: document.getElementById('strategy_tf').value,
    body_tol_pct: document.getElementById('body_tol_pct').value,
    rev_break_pct: document.getElementById('rev_break_pct').value,
    one_trade_per_candle: document.getElementById('one_trade').value === '1',
    tp_net_pct: document.getElementById('tp_net_pct').value
  };
  let r=await fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  let d=await r.json();
  if(!r.ok||!d.ok){alert(d.msg||'Invalid setting'); loadSettings(); return;}
  document.getElementById('autoTxt').innerText = payload.auto=='1' ? ('AUTO ON ('+payload.auto_coin+' | '+payload.strategy_tf+')') : 'AUTO OFF';
  if(STRAT_TF!==payload.strategy_tf){STRAT_TF=payload.strategy_tf; if(tf!==STRAT_TF) setTF(STRAT_TF);}
  syncSetFromPct('sl'); syncSetFromPct('tp'); updateTpSlPreview();
}
async function stratChanged(){ await saveSet(); }
async function trade(side){
  let r=await fetch('/api/trade',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({coin:cur,side:side})});
  let d=await r.json();
  if(!r.ok||!d.ok) alert(d.msg||'Error');
  posSyncedFor='';
  fetchData();
}
async function resyncLive(){
  let r=await fetch('/api/live/resync',{method:'POST'});
  let d=await r.json();
  if(!d.ok) alert(d.msg||'Resync error');
  posSyncedFor='';
  fetchData();
}

function updateTpSlPreview(){
  let sl=parseFloat(document.getElementById('sl').value)||0;
  let lev=parseFloat(document.getElementById('lev').value)||10;
  let amt=parseFloat(document.getElementById('amt').value)||10;
  let netp=parseFloat(document.getElementById('tp_net_pct').value)||0;
  let brk=parseFloat(document.getElementById('rev_break_pct').value)||0;
  let fee=amt*lev*FEE_RT;
  let slGross=amt*lev*sl/100;
  let baseUsdt=getRefUsdt();
  let side=(curPos&&curPos.side)?curPos.side:'LONG';
  let slPriceUsdt=side=='LONG'?baseUsdt*(1-sl/100):baseUsdt*(1+sl/100);
  let mv=Number(side=='LONG'?NET_MOVE.long:NET_MOVE.short)||0;
  let tpPriceUsdt=side=='LONG'?baseUsdt*(1+mv/100):baseUsdt*(1-mv/100);
  let liqUsdt=curPos ? Number(curPos.liq||0) : estLiqUsdt(side, baseUsdt, lev);
  let net=amt*lev*netp/100;

  document.getElementById('tpPreview').innerHTML=
    '<div class="liqbox"><b>⚠️ Est. Liquidation ('+lev+'x | Margin '+amt+' USDT)</b> → Price <b>'+fmtPUsdt(liqUsdt)+'</b>'+(FX>0?' ('+liqUsdt.toFixed(4)+' USDT)':'')+' | Exit Rule: Completed Reversal + <b>'+brk+'%</b> Prev High/Low Break</div>'+
    '<div class="tpbox"><b>🎯 NET TP (+'+netp+'% of pos size)</b> → Price <b>'+fmtPUsdt(tpPriceUsdt)+'</b> | Est Net: <b>+'+net.toFixed(3)+' USDT</b>'+(FX>0?' ('+fmtINR(net*FX)+')':'')+'</div>'+
    '<div class="slbox"><b>🛑 SL ('+sl+'%)</b> → Price <b>'+fmtPUsdt(slPriceUsdt)+'</b> | Est Net: <b>-'+(slGross+fee).toFixed(3)+' USDT</b>'+(FX>0?' ('+fmtINR(-(slGross+fee)*FX)+')':'')+'</div>';
}

function drawChart(){
  let cv=document.getElementById('c'), x=cv.getContext('2d');
  let W=cv.width, H=cv.height;
  x.clearRect(0,0,W,H);
  x.fillStyle='#090d16'; x.fillRect(0,0,W,H);
  if(!lastCandles.length || lastPriceUsdt<=0) return;

  let K=FX>0?FX:1;
  let dispPrice=lastPriceUsdt*K;
  let dispCandles=lastCandles.map(c=>({
    time:c.time, open:c.open*K, high:c.high*K, low:c.low*K, close:c.close*K
  }));

  let priceAxisW=130, padTop=16, padBot=24, plotW=W-priceAxisW, plotH=H-padTop-padBot;
  let vals=[...dispCandles.flatMap(a=>[a.low,a.high]), dispPrice];
  if(curPos){
    if(curPos.entry) vals.push(Number(curPos.entry)*K);
    if(curPos.tp) vals.push(Number(curPos.tp)*K);
    if(curPos.sl) vals.push(Number(curPos.sl)*K);
    if(curPos.liq) vals.push(Number(curPos.liq)*K);
  }
  let lo=Math.min(...vals), hi=Math.max(...vals), rg=(hi-lo)||1;
  lo-=rg*0.06; hi+=rg*0.06; rg=hi-lo;

  let yOf=p=>padTop+((hi-p)/rg)*plotH;
  x.font='11px monospace';
  for(let i=0;i<=6;i++){
    let p=lo+(rg*i/6), y=yOf(p);
    x.strokeStyle='#1e293b'; x.lineWidth=1;
    x.beginPath(); x.moveTo(0,y); x.lineTo(plotW,y); x.stroke();
    x.fillStyle='#94a3b8';
    x.fillText(FX>0?fmtINR(p,2):fmtUSDT(p), plotW+6, y+4);
  }

  const drawLevel=(valUsdt, color, label)=>{
    if(!valUsdt || valUsdt<=0) return;
    let y=yOf(valUsdt*K);
    if(y<padTop || y>padTop+plotH) return;
    x.save();
    x.strokeStyle=color; x.setLineDash([5,4]); x.lineWidth=1.2;
    x.beginPath(); x.moveTo(0,y); x.lineTo(plotW,y); x.stroke();
    x.restore();
    x.fillStyle=color; x.font='bold 10px sans-serif';
    x.fillText(label+' '+(FX>0?fmtINR(valUsdt*K,2):valUsdt.toFixed(2)), 8, y-3);
  };
  if(curPos){
    drawLevel(curPos.entry, '#60a5fa', 'ENTRY');
    drawLevel(curPos.tp, '#22c55e', 'TP');
    drawLevel(curPos.sl, '#ef4444', 'SL');
    drawLevel(curPos.liq, '#f59e0b', 'LIQ');
  }

  let n=dispCandles.length;
  let slots=Math.max(n+1.5, 14);
  let stepW=plotW/slots;
  let candleW=Math.max(6, Math.min(16, stepW*0.64));
  let lastLabelX=-999;

  dispCandles.forEach((c,i)=>{
    let cx=(i+0.5)*stepW;
    let yH=yOf(c.high), yL=yOf(c.low), yO=yOf(c.open), yC=yOf(c.close);
    let isLive=(i===dispCandles.length-1);
    let bull=c.close>=c.open;
    let col=bull?'#22c55e':'#ef4444';

    if(isLive){
      x.fillStyle='rgba(56,189,248,0.08)';
      x.fillRect(cx-stepW*0.48, padTop, stepW*0.96, plotH);
    }

    x.strokeStyle=col; x.lineWidth=isLive?2:1.4;
    x.beginPath(); x.moveTo(cx,yH); x.lineTo(cx,yL); x.stroke();

    let top=Math.min(yO,yC), h=Math.max(2.5, Math.abs(yC-yO));
    x.fillStyle=col;
    x.fillRect(cx-candleW/2, top, candleW, h);
    if(isLive){
      x.strokeStyle='#e0f2fe'; x.lineWidth=1.4;
      x.strokeRect(cx-candleW/2, top, candleW, h);
    }

    if(cx - lastLabelX >= 58 || isLive){
      let dt=new Date((c.time+19800)*1000);
      let lbl=dt.toISOString().substr(11,5)+(isLive?'*':'');
      x.fillStyle=isLive?'#38bdf8':'#64748b';
      x.font='10px monospace';
      x.fillText(lbl, cx-14, H-6);
      lastLabelX=cx;
    }
  });

  let yL=yOf(dispPrice);
  x.strokeStyle='#38bdf8'; x.setLineDash([4,3]); x.lineWidth=1.3;
  x.beginPath(); x.moveTo(0,yL); x.lineTo(plotW,yL); x.stroke();
  x.setLineDash([]);
  x.fillStyle='#0284c7'; x.fillRect(plotW+2, yL-11, priceAxisW-4, 22);
  x.fillStyle='#ffffff'; x.font='bold 11px monospace';
  x.fillText(FX>0?fmtINR(dispPrice,2):fmtUSDT(dispPrice), plotW+6, yL+4);
}

async function fetchData(){
  try{
    let r=await fetch('/api/data?coin='+cur+'&interval='+tf,{cache:'no-store'});
    let d=await r.json();
    FX=(d.usdt_inr&&d.usdt_inr>0)?d.usdt_inr:0;
    if(Array.isArray(d.candles)&&d.candles.length) lastCandles=d.candles;
    if(typeof d.price_usdt==='number'&&d.price_usdt>0) lastPriceUsdt=d.price_usdt;
    curPos=d.pos_obj||null;
    if(d.fee_roundtrip_pct) FEE_RT=d.fee_roundtrip_pct/100;
    if(d.maint_margin_pct) MAINT_PCT=d.maint_margin_pct;
    {let mb=document.getElementById('modeBanner'); if(mb){ if(d.live_armed){mb.innerText='🔴 LIVE TRADING MODE: REAL orders, REAL money. Exit: Completed Reversal Candle + Prev Candle High/Low % Break. SL/TP exchange par lagte hain.'; mb.style.background='#7f1d1d';} else {mb.innerText='🧪 DRY-RUN: exchange data read ho raha hai, ORDER NAHI JAYEGA (Render me LIVE_ORDERS=1 + LIVE_CONFIRM set karein).'; mb.style.background='#78350f';}}}
    if(d.net_tp_move_pct) NET_MOVE=d.net_tp_move_pct;

    let dispP=lastPriceUsdt*(FX>0?FX:1);
    document.getElementById('p').innerText=cur+' : '+(FX>0?fmtINR(dispP,2)+' ('+Number(lastPriceUsdt).toFixed(2)+' USDT)':fmtUSDT(lastPriceUsdt))+' | 24h '+(d.change||0)+'%';
    document.getElementById('bal').innerText='💰 Available: '+Number(d.balance||0).toFixed(4)+' USDT | ₹ '+(d.balance_inr==null?'--':Number(d.balance_inr).toLocaleString('en-IN',{maximumFractionDigits:2}));
    document.getElementById('locked').innerText='🔒 Locked: '+Number(d.locked||0).toFixed(4)+' USDT | Total: '+Number(d.total||0).toFixed(4)+' USDT';
    document.getElementById('fx').innerText='1 USDT = ₹ '+(d.usdt_inr||'Unavailable')+' | '+(d.fx_source||'')+(d.error?(' | ⚠️ '+d.error):'');
    document.getElementById('pos').innerText=d.pos_msg||'No Position';
    document.getElementById('trailInfo').innerText=d.trail_msg||'Net TP / Hard SL: -';

    let p=document.getElementById('pnl');
    let pnlVal=Number(d.live_pnl||0);
    let pnlInrStr=(FX>0 && typeof d.live_pnl_inr==='number')?(' | '+fmtINR(d.live_pnl_inr)):'';
    p.innerText='Unrealised PnL: '+pnlVal.toFixed(4)+' USDT'+pnlInrStr+' ('+(d.live_pct||0)+'% on margin / '+(d.pos_size_pct||0)+'% of pos size)';
    p.style.color=pnlVal>=0?'#22c55e':'#ef4444';

    let tPnl=Number(d.today_pnl||0);
    let tPnlInr=(FX>0 && typeof d.today_pnl_inr==='number')?(' ('+fmtINR(d.today_pnl_inr)+')'):'';
    let badge=document.getElementById('todayPnlBadge');
    badge.innerText='Aaj ka Total P&L: '+(tPnl>=0?'+':'')+tPnl.toFixed(4)+' USDT'+tPnlInr;
    badge.style.color=tPnl>=0?'#22c55e':'#ef4444';

    if(Array.isArray(d.history)) document.getElementById('h').innerHTML=d.history.map(x=>'<div>'+x+'</div>').join('')||'No logs';
    if(Array.isArray(d.trades)){
      let K=FX>0?FX:1;
      document.getElementById('tradesBody').innerHTML=d.trades.map(t=>
        '<div style="color:'+(t.net>=0?'#4ade80':'#f87171')+';margin-bottom:2px">'+t.closed+' | '+t.coin+' '+t.side+' '+(FX>0?fmtINR(t.entry*K,2)+' → '+fmtINR(t.exit*K,2):t.entry+' → '+t.exit)+' | '+t.reason+' | net '+Number(t.net).toFixed(4)+' USDT</div>'
      ).join('')||'Abhi koi closed trade nahi';
    }

    syncPosInputsIfNeeded();
    drawChart();
    updateTpSlPreview();
    renderRange(d);
    document.getElementById('hb').innerText='🫀 Bot: '+(d.bot_running?'✅ Running':'❌ Stopped')+' | Aaj ka Risk/Realised PnL: '+Number(d.risk_pnl||0).toFixed(4)+' USDT'+(d.halted?(' | ⛔ HALTED: '+d.halted):'');
  }catch(e){
    document.getElementById('fx').innerText='⚠️ Fetch error: '+e.message;
  }
}

function renderRange(d){
  let el=document.getElementById('rangeBox'), lr=d.live_range||{}, m=lr.strat, K=FX>0?FX:1;
  if(!m){el.innerHTML='🕯️ Live Body-Chain: --';return;}
  let mny=v=>FX>0?fmtINR(v*K,2):fmtUSDT(v);
  let sig=m.signal?('<span style="color:#4ade80;font-weight:bold">→ '+m.signal+'</span>'):'<span style="color:#94a3b8">→ wait</span>';
  el.innerHTML='🕯️ <b>'+m.interval+' Body-Chain</b> | C1: <b>'+m.d1+'</b> (end '+mny(m.c1_end)+') → C2: <b>'+m.d2+'</b> (start '+mny(m.c2_start)+', end '+mny(m.c2_end)+') '+sig+
    '<br><span style="color:#cbd5e1">C3 Open: <b>'+mny(m.c3_open)+'</b> | Tol: '+lr.body_tol_pct+'% | Exit Rule: <b>'+(m.rev_status||'')+'</b></span>';
}

async function loadSettings(){
  try{
    let r=await fetch('/api/settings',{cache:'no-store'}); let d=await r.json(); if(!d.ok||!d.settings) return;
    let s=d.settings, set=(id,v)=>{let e=document.getElementById(id); if(e&&v!==undefined) e.value=v;};
    set('lev',s.leverage); set('amt',s.amount); set('sl',s.sl);
    set('auto',s.auto?'1':'0'); set('auto_coin',s.auto_coin);
    set('strategy_tf',s.strategy_tf); set('body_tol_pct',s.body_tol_pct);
    set('rev_break_pct',s.rev_break_pct);
    set('one_trade',s.one_trade_per_candle?'1':'0'); set('tp_net_pct',s.tp_net_pct);
    STRAT_TF=s.strategy_tf; if(s.strategy_tf&&tf!==s.strategy_tf) setTF(s.strategy_tf);
    document.getElementById('autoTxt').innerText=s.auto?('AUTO ON ('+s.auto_coin+' | '+s.strategy_tf+')'):'AUTO OFF';
  }catch(e){}
}
setInterval(fetchData, 2000);
loadSettings().then(fetchData);
</script>
</body>
</html>
"""


@app.route("/")
def home():
    page = (
        HTML.replace("__START_BAL__", "0")
        .replace("__MIN_MARGIN__", str(MIN_MARGIN_USDT))
        .replace("__MAX_MARGIN__", str(MAX_MARGIN_USDT))
        .replace("__DEF_MARGIN__", str(STATE["settings"]["amount"]))
        .replace("__MIN_LEV__", str(MIN_LEVERAGE))
        .replace("__MAX_LEV__", str(MAX_LEVERAGE))
        .replace("__DEF_LEV__", str(STATE["settings"]["leverage"]))
        .replace("__DEF_REV_BREAK__", str(STATE["settings"]["rev_break_pct"]))
    )
    return render_template_string(page)


@app.route("/api/settings", methods=["GET", "POST"])
def settings():
    s = STATE["settings"]
    backup = dict(s)
    try:
        data = request.get_json(silent=True) or request.args
        if "leverage" in data:
            s["leverage"] = int(data["leverage"])
        if "amount" in data:
            s["amount"] = float(data["amount"])
        if "sl" in data:
            s["sl"] = float(data["sl"])
        if "auto" in data:
            s["auto"] = str(data["auto"]).lower() in ("1", "true", "on", "yes")
        if "auto_coin" in data and str(data["auto_coin"]).upper() in COINS:
            s["auto_coin"] = str(data["auto_coin"]).upper()
        if "strategy_tf" in data:
            t = str(data["strategy_tf"]).lower()
            if t not in STRATEGY_TFS:
                raise ValueError("Strategy candle 1m, 5m ya 15m hona chahiye.")
            s["strategy_tf"] = t
        if "body_tol_pct" in data:
            s["body_tol_pct"] = float(data["body_tol_pct"])
        if "rev_break_pct" in data:
            s["rev_break_pct"] = float(data["rev_break_pct"])
        if "one_trade_per_candle" in data:
            s["one_trade_per_candle"] = str(data["one_trade_per_candle"]).lower() in ("1", "true", "yes")
        if "tp_net_pct" in data:
            s["tp_net_pct"] = float(data["tp_net_pct"])

        if s["amount"] <= 0 or s["sl"] <= 0 or s["tp_net_pct"] <= 0 or s["body_tol_pct"] < 0 or s["rev_break_pct"] < 0:
            raise ValueError("Amount, SL%, Net Profit% positive aur Tolerance/Break% >= 0 hone chahiye.")
        if not (MIN_LEVERAGE <= s["leverage"] <= MAX_LEVERAGE):
            raise ValueError(f"Leverage {MIN_LEVERAGE}–{MAX_LEVERAGE}x ke beech honi chahiye.")
        if not (D(MIN_MARGIN_USDT) <= D(str(s["amount"])) <= D(MAX_MARGIN_USDT)):
            raise ValueError(f"Margin {MIN_MARGIN_USDT}–{MAX_MARGIN_USDT} USDT ke beech hona chahiye.")
    except Exception as exc:
        s.clear()
        s.update(backup)
        return jsonify({"ok": False, "msg": str(exc)}), 400
    live_save()
    return jsonify({"ok": True, "settings": s, "mode": "live" if LIVE_ARMED else "dry-run"})


@app.route("/api/position/tpsl", methods=["POST"])
def update_position_tpsl():
    data = request.get_json(silent=True) or {}
    coin = str(data.get("coin", "SOL")).upper()
    with LOCK:
        pos = STATE["positions"].get(coin)
        if not pos:
            return jsonify({"ok": False, "msg": f"{coin} par koi open position nahi hai."}), 400
        info = get_instrument(coin + "USDT")
        entry = float(pos["entry"])
        side = pos["side"]

        new_sl = None
        new_tp = None
        if data.get("sl_price") is not None and float(data["sl_price"]) > 0:
            new_sl = to_tick(float(data["sl_price"]), info)
        elif data.get("sl_pct") is not None and float(data["sl_pct"]) > 0:
            p = float(data["sl_pct"]) / 100.0
            new_sl = to_tick(entry * (1.0 - p) if side == "LONG" else entry * (1.0 + p), info)

        if data.get("tp_price") is not None and float(data["tp_price"]) > 0:
            new_tp = tp_to_tick(side, float(data["tp_price"]), info)
        elif data.get("tp_pct") is not None and float(data["tp_pct"]) > 0:
            p = float(data["tp_pct"]) / 100.0
            new_tp = tp_to_tick(side, entry * (1.0 + p) if side == "LONG" else entry * (1.0 - p), info)

        try:
            replace_protection(coin, new_sl, new_tp)
        except Exception as exc:
            return jsonify({"ok": False, "msg": f"Exchange par TP/SL update nahi hua: {exc}"}), 400
        record(f"🎯 {coin} {side} TP/SL reset -> SL {px_both(pos['sl'])} | TP {px_both(pos['tp'])}")
        return jsonify({"ok": True, "position": pos})


@app.route("/api/history/clear", methods=["POST"])
def clear_history():
    with LOCK:
        STATE["history"] = []
        record("🗑️ Log history cleared")
    return jsonify({"ok": True})


@app.route("/healthz")
def healthz():
    return jsonify({
        "ok": True,
        "engine": "live_futures_v2",
        "bot_running": bool(BG_THREAD is not None and BG_THREAD.is_alive()),
    })


@app.route("/api/live/resync", methods=["POST"])
def live_resync():
    try:
        with LOCK:
            reconcile_startup()
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "msg": str(exc)}), 400


@app.route("/api/kill", methods=["POST"])
def kill_switch():
    halt_auto("Manual kill switch")
    out = {"ok": True, "auto": False}
    if request.args.get("close") == "1":
        closed, errs = [], []
        for coin in list(STATE["positions"].keys()):
            try:
                close_live_position(coin, "KILL SWITCH")
                closed.append(coin)
            except Exception as exc:
                errs.append(f"{coin}: {exc}")
        out["closed"] = closed
        if errs:
            out["ok"], out["errors"] = False, errs
    return jsonify(out)


@app.route("/api/auto/resume", methods=["POST"])
def auto_resume():
    STATE["risk"]["halted"] = None
    STATE["settings"]["auto"] = True
    record("AUTO resumed manually")
    return jsonify({"ok": True})


@app.route("/api/trade", methods=["POST"])
def trade_api():
    data = request.get_json(silent=True) or {}
    coin = str(data.get("coin", "SOL")).upper()
    side = str(data.get("side", "")).upper()
    if coin not in COINS:
        return jsonify({"ok": False, "msg": "Unsupported coin"}), 400
    try:
        if side == "CLOSE":
            result = close_live_position(coin, "MANUAL CLOSE")
        elif side in ("LONG", "SHORT"):
            price_now, _ = price_cached(coin, 1.5)
            candles = live_candles(coin, STATE["settings"].get("strategy_tf", "1m"), price_now)
            c_low = candles[-1]["low"] if candles else 0.0
            c_high = candles[-1]["high"] if candles else 0.0
            c_ts = candles[-1]["time"] if candles else None
            result = open_live_position(
                coin, side, STATE["settings"]["amount"], STATE["settings"]["leverage"],
                False, c_low, c_high, c_ts,
            )
        else:
            raise CoinSwitchError("Side LONG, SHORT ya CLOSE hona chahiye.")
        return jsonify({"ok": True, "msg": f"LIVE {coin} {side} execute ho gaya.", "result": result})
    except Exception as exc:
        record(f"LIVE ORDER ERROR {coin} {side}: {exc}")
        return jsonify({"ok": False, "msg": str(exc)}), 400


@app.route("/api/data")
def api_data():
    coin = request.args.get("coin", "SOL").upper()
    interval = request.args.get("interval", "1m")
    if coin not in COINS:
        coin = "SOL"

    price, change = 0.0, 0.0
    candles = []
    errors = []

    try:
        price, change = price_cached(coin, 1.5, 300.0)
    except Exception as exc:
        errors.append(f"Price: {exc}")

    try:
        candles = live_candles(coin, interval, price, 300.0)
        if candles and price == 0:
            price = float(candles[-1]["close"])
    except Exception as exc:
        errors.append(f"Candles: {exc}")

    usdt_inr, fx_source = 0.0, "unavailable"
    try:
        usdt_inr, fx_source = cached_call("fx", 60.0, get_usdt_inr_rate, 3600.0)
    except Exception as exc:
        errors.append(f"FX: {exc}")

    _lag = FEED_LAG.get((coin, interval), 0)
    if _lag > 0:
        errors.append(f"Feed: {interval} klines {_lag} candle peeche hai (auto entry paused)")

    pos = get_position(coin)
    try:
        wallet = wallet_info()
    except Exception as exc:
        errors.append(f"Wallet: {exc}")
        wallet = {"available": 0.0, "blocked": 0.0, "total": 0.0, "source": "unavailable"}
    pos_msg, trail_msg, pos_obj, entry, live_pct, pos_size_pct, live_pnl = (
        "No Position", "Net TP / Hard SL: -", None, 0.0, 0.0, 0.0, 0.0
    )
    if pos:
        side = pos["side"]
        entry = float(pos["entry"])
        live_pnl = calc_unrealised(pos, price) if price > 0 else 0.0
        margin = float(pos["margin"])
        notional_val = float(pos["qty"]) * entry
        live_pct = (live_pnl / margin * 100) if margin else 0.0
        pos_size_pct = (live_pnl / notional_val * 100) if notional_val else 0.0
        net_tgt_usdt = notional_val * STATE["settings"]["tp_net_pct"] / 100.0
        trail_msg = (
            f"Net TP: {px_both(pos['tp'])} (Target: {money(net_tgt_usdt)} = +{STATE['settings']['tp_net_pct']}% pos size) | "
            f"Hard SL: {px_both(pos['sl'])}"
        )
        pos_msg = (
            f"LIVE Open: {coin} {side} @ {px_both(entry)} | Size {pos['qty']} | "
            f"Lev {pos['leverage']}x | Liq {px(pos['liq'])} | SL {px(pos['sl'])} | TP {px(pos['tp'])}"
        )
        pos_obj = {
            "side": side,
            "coin": coin,
            "entry": entry,
            "sl": float(pos.get("sl", 0)),
            "tp": float(pos.get("tp", 0)),
            "liq": float(pos.get("liq", 0)),
        }
    elif STATE["settings"]["auto"]:
        dg = STATE.get("auto_diag")
        if dg and dg.get("coin") == coin and time.time() - dg.get("t", 0) < 20:
            trail_msg = dg["text"]

    stf = STATE["settings"].get("strategy_tf", "1m")
    tol_pct = float(STATE["settings"].get("body_tol_pct", DEFAULT_BODY_TOL_PCT))
    live_range = {"strategy_tf": stf, "body_tol_pct": tol_pct}
    try:
        cs = candles if interval == stf else live_candles(coin, stf, price, 300.0)
        if cs and len(cs) >= 3 and price > 0:
            ev = _evaluate_body_chain(cs, price, tol_pct)
            live_range["strat"] = {
                "interval": stf,
                "d1": ev.get("d1"),
                "d2": ev.get("d2"),
                "c1_end": ev.get("c1_end"),
                "c2_start": ev.get("c2_start"),
                "c2_end": ev.get("c2_end"),
                "c3_open": ev.get("c3_open"),
                "signal": ev.get("signal"),
                "rev_status": ev.get("rev_status"),
            }
    except Exception:
        pass

    today_str = now_ist("%Y-%m-%d")
    today_pnl = sum(float(t.get("net", 0.0)) for t in STATE["trades"] if (t.get("day") or str(t.get("closed", ""))[:10]) == today_str)

    bot_running = bool(BG_THREAD is not None and BG_THREAD.is_alive())
    err_text = " | ".join(errors) if errors else STATE.get("last_error")
    return jsonify({
        "live_range": live_range,
        "net_tp_move_pct": net_tp_move_pct(STATE["settings"]["tp_net_pct"]),
        "price_usdt": price,
        "change": change,
        "candles": candles,
        "history": STATE["history"][:100],
        "trades": list(reversed(STATE["trades"][-20:])),
        "today_pnl": round(today_pnl, 6),
        "today_pnl_inr": round(today_pnl * usdt_inr, 2) if usdt_inr else None,
        "balance": wallet["available"],
        "locked": wallet["blocked"],
        "total": wallet["total"],
        "pos_msg": pos_msg,
        "trail_msg": trail_msg,
        "live_pnl": round(live_pnl, 6),
        "live_pct": round(live_pct, 3),
        "pos_size_pct": round(pos_size_pct, 4),
        "pos_obj": pos_obj,
        "entry_usdt": entry,
        "usdt_inr": usdt_inr,
        "fx_source": fx_source,
        "balance_inr": round(wallet["available"] * usdt_inr, 2) if usdt_inr else None,
        "locked_inr": round(wallet["blocked"] * usdt_inr, 2) if usdt_inr else None,
        "total_inr": round(wallet["total"] * usdt_inr, 2) if usdt_inr else None,
        "live_pnl_inr": round(live_pnl * usdt_inr, 2) if usdt_inr else None,
        "fee_roundtrip_pct": TAKER_FEE_PCT * 2,
        "maint_margin_pct": PAPER_MAINT_MARGIN_PCT,
        "bot_running": bot_running,
        "live_armed": LIVE_ARMED,
        "risk_pnl": _risk_roll()["pnl"],
        "halted": _risk_roll()["halted"],
        "error": err_text,
    })


live_load()
if CLIENT is not None and DASHBOARD_PASSWORD:
    ensure_worker()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 10000)), debug=False)
"""CoinSwitch PRO Futures V2 Dashboard & Auto Trading Bot (Render-Ready).

All HFT (dma.coinswitch.co) classes, endpoints, and UI blocks have been removed.
Uses CoinSwitch Futures V2 (/trade/api/v2/futures/*) exclusively.
Safety defaults: LIVE_TRADING and AUTO_TRADING_ALLOWED are OFF unless set to YES
in Render environment variables.
"""
import os
import time
import threading
import uuid
import urllib.parse
import hmac
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
from flask import Flask, jsonify, render_template_string, request, Response
import requests
from cryptography.hazmat.primitives.asymmetric import ed25519

BASE_URL = "https://coinswitch.co"
API_KEY = os.getenv("COINSWITCH_API_KEY", "").strip()
SECRET_KEY = os.getenv("COINSWITCH_SECRET_KEY", "").strip()

LIVE_TRADING = os.getenv("LIVE_TRADING", "NO").strip().upper() == "YES"
AUTO_TRADING_ALLOWED = os.getenv("AUTO_TRADING_ALLOWED", "NO").strip().upper() == "YES"

# Risk guards for auto mode (tunable from Render env)
MAX_DAILY_LOSS_USDT = float(os.getenv("MAX_DAILY_LOSS_USDT", "5"))
MAX_TRADES_PER_DAY = int(os.getenv("MAX_TRADES_PER_DAY", "20"))
MAX_CONSEC_LOSSES = int(os.getenv("MAX_CONSEC_LOSSES", "3"))
AUTO_COOLDOWN_SEC = int(os.getenv("AUTO_COOLDOWN_SEC", "15"))
MAX_MARGIN_USDT = os.getenv("MAX_MARGIN_USDT", "50")
MIN_MARGIN_USDT = os.getenv("MIN_MARGIN_USDT", "1")
MIN_LEVERAGE = int(os.getenv("MIN_LEVERAGE", "1"))
MAX_LEVERAGE = int(os.getenv("MAX_LEVERAGE", "100"))
DEFAULT_LEVERAGE = int(os.getenv("DEFAULT_LEVERAGE", "10"))
DEFAULT_MARGIN_USDT = os.getenv("DEFAULT_MARGIN_USDT", "").strip() or MIN_MARGIN_USDT
USDT_INR_RATE_FALLBACK = os.getenv("USDT_INR_RATE", "").strip()

DASHBOARD_USER = os.getenv("DASHBOARD_USER", "admin")
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")

app = Flask(__name__)
HTTP = requests.Session()
COINS = ["BTC", "ETH", "SOL", "DOGE", "XRP", "ADA", "BNB"]
INTERVALS = {"1m": "1", "5m": "5", "15m": "15", "1h": "60", "4h": "240", "1d": "1440"}
LOCK = threading.RLock()
RATE = {"until": 0.0, "wait": 15.0}   # CoinSwitch 429 backoff state (polling calls only)
INTERVAL_SECS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
TRADE_LOCK_FILE = os.getenv("TRADE_LOCK_FILE", "/tmp/futures_bot_trade.lock")
TZ_OFFSET_MIN = int(os.getenv("TZ_OFFSET_MIN", "330"))   # 330 = IST (UTC+5:30)
TZ_LABEL = os.getenv("TZ_LABEL", "IST")


def now_ist(fmt="%Y-%m-%d %H:%M:%S"):
    return time.strftime(fmt, time.gmtime(time.time() + TZ_OFFSET_MIN * 60))


# heartbeat / error counters shown on the dashboard, and keys of cached data that was served stale
HB = {"loop": 0.0, "ok": 0.0, "err": 0, "err_day": "", "last_err": "", "last_err_t": 0.0,
      "in_error": False, "err_since": 0.0}
STALE = {}

STATE = {
    "settings": {
        "auto": False,
        "leverage": max(MIN_LEVERAGE, min(MAX_LEVERAGE, DEFAULT_LEVERAGE)),
        "amount": float(DEFAULT_MARGIN_USDT),
        "tp": 10.0,            # 10% Take Profit
        "sl": 0.5,             # 0.5% Stop Loss
        "trail": 0.2,          # 0.2% Trailing Stop
        "close_pct": 0.05,     # Long: high - 0.05%, Short: low + 0.05%
        "min_range_pct": 0.40, # 1m candle min range 0.40%
        "auto_coin": "BTC",
        "one_trade_per_candle": True,
    },
    "history": [],
    "last_price": 0.0,
    "last_time": 0.0,
    "last_close_time": 0.0,
    "traded_candle_ts": None,
    "last_error": None,
    "fx_error": None,
    "pos_meta": None,
    "risk": {"day": "", "trades": 0, "pnl": 0.0, "consec_losses": 0, "halted": None},
}


class CoinSwitchError(RuntimeError):
    pass


class CoinSwitchFutures:
    """CoinSwitch PRO Futures V2 REST Client (EXCHANGE_2)."""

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

    def request(self, method, path, params=None, body=None):
        method = method.upper()
        if params:
            query = urllib.parse.urlencode(params)
            path += ("&" if "?" in path else "?") + query
        signed_path = urllib.parse.unquote_plus(path)
        epoch = str(int(time.time() * 1000))
        message = (method + signed_path + epoch).encode("utf-8")
        signature = self.private_key.sign(message).hex()
        headers = {
            "Content-Type": "application/json",
            "X-AUTH-APIKEY": self.api_key,
            "X-AUTH-SIGNATURE": signature,
            "X-AUTH-EPOCH": epoch,
        }
        # Only idempotent READS (GET) are retried. Orders / leverage / cancel (POST, DELETE) are sent
        # exactly once: a retry after a timeout could create a duplicate real order.
        is_read = (method == "GET")
        resp = None
        for attempt in range(2 if is_read else 1):
            try:
                resp = HTTP.request(
                    method,
                    BASE_URL + signed_path,
                    headers=headers,
                    json=body if body is not None else None,
                    timeout=(3.5, 7) if is_read else 15,
                )
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
                if is_read and attempt == 0:
                    time.sleep(0.5)
                    continue
                raise
            if is_read and attempt == 0 and resp.status_code in (500, 502, 503, 504, 520, 521, 522, 523, 524):
                time.sleep(0.5)
                continue
            break
        try:
            data = resp.json()
        except Exception:
            data = {"raw": resp.text[:1000]}
        if resp.status_code == 429 and time.time() >= RATE["until"]:
            RATE["until"] = time.time() + RATE["wait"]
            RATE["wait"] = min(RATE["wait"] * 2, 120.0)
        if not resp.ok:
            raise CoinSwitchError(f"CoinSwitch HTTP {resp.status_code}: {data}")
        if isinstance(data, dict) and data.get("error"):
            raise CoinSwitchError(str(data["error"]))
        RATE["wait"] = 15.0
        return data

    def wallet(self):
        return self.request("GET", "/trade/api/v2/futures/wallet_balance")

    def spot_portfolio(self):
        return self.request("GET", "/trade/api/v2/user/portfolio")

    def usdt_inr_ticker(self):
        return self.request(
            "GET",
            "/trade/api/v2/24hr/ticker",
            {"exchange": "coinswitchx", "symbol": "USDT/INR"},
        )

    def ticker(self, symbol):
        return self.request(
            "GET",
            "/trade/api/v2/futures/ticker",
            {"exchange": "EXCHANGE_2", "symbol": symbol},
        )

    def positions(self, symbol):
        return self.request(
            "GET",
            "/trade/api/v2/futures/positions",
            {"exchange": "EXCHANGE_2", "symbol": symbol},
        )

    def klines(self, symbol, interval):
        return self.request(
            "GET",
            "/trade/api/v2/futures/klines",
            {"exchange": "EXCHANGE_2", "symbol": symbol, "interval": interval, "limit": 50},
        )

    def instruments(self):
        return self.request(
            "GET",
            "/trade/api/v2/futures/instrument_info",
            {"exchange": "EXCHANGE_2"},
        )

    def set_leverage(self, symbol, leverage):
        return self.request(
            "POST",
            "/trade/api/v2/futures/leverage",
            body={"exchange": "EXCHANGE_2", "symbol": symbol, "leverage": int(leverage)},
        )

    def order(self, symbol, side, order_type, quantity, **extra):
        body = {
            "exchange": "EXCHANGE_2",
            "symbol": symbol,
            "side": side,
            "order_type": order_type,
            "quantity": float(quantity),
            "client_order_id": str(uuid.uuid4()),
        }
        body.update(extra)
        return self.request("POST", "/trade/api/v2/futures/order", body=body)

    def cancel_all_open_orders(self, symbol=None):
        body = {"exchange": "EXCHANGE_2"}
        if symbol:
            body["symbol"] = symbol
        return self.request("POST", "/trade/api/v2/futures/cancel-all", body=body)

    def open_orders(self, symbol=None, limit=None):
        body = {"exchange": "EXCHANGE_2"}
        if symbol:
            body["symbol"] = symbol
        if limit is not None:
            body["limit"] = limit
        return self.request("POST", "/trade/api/v2/futures/orders/open", body=body)


CLIENT = None
CLIENT_ERROR = None
try:
    CLIENT = CoinSwitchFutures(API_KEY, SECRET_KEY)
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
        raise CoinSwitchError(CLIENT_ERROR or "CoinSwitch API client unavailable")
    return CLIENT


def get_instrument(symbol):
    data = unwrap(cached_call("instruments", 600.0, lambda: require_client().instruments(), 86400.0))
    if isinstance(data, dict):
        item = data.get(symbol) or data.get(symbol.lower()) or data.get(symbol.upper())
        if item:
            return item
    raise CoinSwitchError(f"{symbol} ke liye CoinSwitch Futures V2 instrument info nahi mila.")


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


def get_candles(coin, interval="1m"):
    symbol = coin + "USDT"
    data = unwrap(require_client().klines(symbol, INTERVALS.get(interval, "1")))
    if isinstance(data, dict):
        data = data.get("candles", data.get("list", []))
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


def get_position(coin):
    raw = unwrap(require_client().positions(coin + "USDT"))
    if isinstance(raw, dict):
        raw = raw.get("positions", raw.get("list", []))
    for p in raw if isinstance(raw, list) else []:
        if str(p.get("symbol", "")).upper() == coin + "USDT" and str(p.get("status", "OPEN")).upper() == "OPEN":
            try:
                if Decimal(str(p.get("position_size", "0"))) > 0:
                    return p
            except Exception:
                pass
    return None


def record(msg):
    STATE["history"].insert(0, now_ist() + " " + TZ_LABEL + " | " + str(msg)[:700])
    del STATE["history"][100:]


def round_step(value, step):
    value, step = D(value), D(step)
    if step <= 0:
        raise CoinSwitchError("Exchange quantity/price step invalid")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def tick_step(info):
    precision = int(info.get("price_precision", 2))
    tick = D(info.get("tick_size", "1"))
    return tick * (Decimal(10) ** (-precision))


def wallet_balances():
    response = require_client().wallet()
    raw = unwrap(response)
    node = raw
    for _ in range(3):
        if isinstance(node, dict) and "base_asset_balances" in node:
            break
        if isinstance(node, dict) and isinstance(node.get("data"), (dict, list)):
            node = node["data"]
        else:
            break
    base = node.get("base_asset_balances", []) if isinstance(node, dict) else []
    if not isinstance(base, list):
        raise CoinSwitchError(f"Futures wallet response unexpected: {str(response)[:500]}")
    for item in base:
        if isinstance(item, dict) and str(item.get("base_asset", "")).upper() == "USDT":
            b = item.get("balances", {})
            if not isinstance(b, dict):
                raise CoinSwitchError("Futures wallet me USDT balances object nahi mila.")
            return {
                "total": float(D(b["total_balance"])),
                "available": float(D(b["total_available_balance"])),
                "blocked": float(D(b["total_blocked_balance"])),
                "source": "CoinSwitch Futures V2 wallet_balance",
            }
    raise CoinSwitchError(f"USDT balance row not found in Futures wallet: {str(response)[:500]}")


def protective_orders(coin, side, entry, info):
    symbol = coin + "USDT"
    s = STATE["settings"]
    tp_pct, sl_pct = D(str(s["tp"])) / 100, D(str(s["sl"])) / 100
    tick = tick_step(info)
    if side == "LONG":
        exit_side = "SELL"
        sl = entry * (1 - sl_pct)
        tp = entry * (1 + tp_pct)
    else:
        exit_side = "BUY"
        sl = entry * (1 + sl_pct)
        tp = entry * (1 - tp_pct)
    sl = (sl / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick
    tp = (tp / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick
    sl_result = require_client().order(
        symbol, exit_side, "STOP_MARKET", 0, trigger_price=float(sl), reduce_only=True
    )
    tp_result = require_client().order(
        symbol, exit_side, "TAKE_PROFIT_MARKET", 0, trigger_price=float(tp), reduce_only=True
    )
    return {"stop_loss": sl_result, "take_profit": tp_result, "sl_trigger": str(sl), "tp_trigger": str(tp)}


def open_live(coin, side, margin, leverage, auto=False, candle_low=0.0, candle_high=0.0, candle_ts=None):
    margin = D(margin)
    min_margin = D(MIN_MARGIN_USDT)
    if margin < min_margin:
        raise CoinSwitchError(f"Margin kam se kam {min_margin} USDT hona chahiye.")
    if margin > D(MAX_MARGIN_USDT):
        raise CoinSwitchError(f"Per-trade margin {D(MAX_MARGIN_USDT)} USDT cap se zyada hai.")
    if not LIVE_TRADING:
        raise CoinSwitchError("LIVE_TRADING=YES set nahi hai. Live order locked hai.")

    symbol = coin + "USDT"
    if get_position(coin):
        raise CoinSwitchError(f"{symbol} par pehle se position khuli hai.")

    price, _ = get_price(coin)
    info = get_instrument(symbol)
    if str(info.get("status", "TRADING")).upper() != "TRADING":
        raise CoinSwitchError(f"{symbol} abhi trading status me nahi hai.")

    lev_min, lev_max = D(info.get("min_leverage", 1)), D(info.get("max_leverage", 1))
    if D(leverage) < lev_min or D(leverage) > lev_max:
        raise CoinSwitchError(f"Leverage allowed range {lev_min}-{lev_max}x hai.")

    wallet = wallet_balances()
    if D(margin) > D(wallet["available"]):
        raise CoinSwitchError(f"Available wallet sirf {wallet['available']:.4f} USDT hai.")

    notional = D(margin) * D(leverage)
    qty_step = D(info.get("base_quantity_step_size", info.get("lot_size", "0.000001")))
    qty = round_step(notional / D(price), qty_step)
    min_qty = D(info.get("min_base_quantity", "0"))
    max_qty = D(info.get("max_market_base_quantity", "0"))
    if qty < min_qty:
        raise CoinSwitchError(f"{symbol}: margin {margin} x {leverage}x = {notional:.2f} USDT se quantity {qty} bani, minimum {min_qty} chahiye (~{min_qty * D(price):.2f} USDT notional). Margin/leverage badhayein ya sasta coin chunein.")
    if max_qty > 0 and qty > max_qty:
        raise CoinSwitchError(f"Calculated quantity {qty} maximum {max_qty} se zyada hai.")

    require_client().set_leverage(symbol, leverage)
    order_result = require_client().order(symbol, "BUY" if side == "LONG" else "SELL", "MARKET", qty)

    pos = None
    for _ in range(8):
        time.sleep(1)
        pos = get_position(coin)
        if pos:
            break
    if not pos:
        raise CoinSwitchError("Order bheja gaya, lekin position confirm nahi hui. CoinSwitch app me check karein.")

    entry = D(pos.get("avg_entry_price", price))
    try:
        protections = protective_orders(coin, side, entry, info)
    except Exception as exc:
        record(f"CRITICAL: position open but TP/SL failed: {exc}")
        try:
            size = D(pos.get("position_size", qty))
            require_client().order(symbol, "SELL" if side == "LONG" else "BUY", "MARKET", size, reduce_only=True)
        except Exception as close_exc:
            record(f"CRITICAL: emergency close failed: {close_exc}")
        STATE["last_close_time"] = time.time()
        halt_auto("TP/SL setup failed after entry")
        raise CoinSwitchError(f"Position open hui par TP/SL fail hone se emergency close kiya: {exc}")

    _CACHE.pop("pos:" + coin, None)
    STATE["pos_meta"] = {
        "coin": coin,
        "side": side,
        "entry": float(entry),
        "peak": float(entry),
        "trough": float(entry),
        "candle_low": float(candle_low) if candle_low else float(entry),
        "candle_high": float(candle_high) if candle_high else float(entry),
        "candle_ts": candle_ts,
        "auto": bool(auto),
    }
    if auto:
        STATE["risk"]["trades"] += 1
        if candle_ts is not None:
            STATE["traded_candle_ts"] = candle_ts

    record(
        f"{coin} {side} {'AUTO' if auto else 'MANUAL'} OPEN @ {px_both(float(entry))} | "
        f"Qty {qty} | Lev {leverage}x | SL {px(float(protections['sl_trigger']))} | TP {px(float(protections['tp_trigger']))}"
    )
    return {"order": order_result, "position": pos, "protection": protections}


def close_live(coin, reason="MANUAL CLOSE"):
    if not LIVE_TRADING:
        raise CoinSwitchError("LIVE_TRADING=YES set nahi hai. Live close locked hai.")
    pos = get_position(coin)
    if not pos:
        STATE["pos_meta"] = None
        return {"message": "Is coin par open position nahi mili."}
    size = D(pos.get("position_size", "0"))
    side = str(pos.get("position_side", "")).upper()
    if size <= 0 or side not in ("LONG", "SHORT"):
        raise CoinSwitchError(f"Invalid position data: {pos}")

    try:
        upnl = float(D(pos.get("unrealised_pnl", 0)))
    except Exception:
        upnl = 0.0

    result = require_client().order(
        coin + "USDT", "SELL" if side == "LONG" else "BUY", "MARKET", size, reduce_only=True
    )
    record_trade_result(upnl)
    try:
        require_client().cancel_all_open_orders(coin + "USDT")
    except Exception as exc:
        record(f"WARN: orphan TP/SL cancel failed: {exc}")

    _CACHE.pop("pos:" + coin, None)
    record(f"{coin} {side} CLOSE ({reason}) | Est PnL: {money(upnl)}")
    STATE["pos_meta"] = None
    STATE["last_close_time"] = time.time()
    return result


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


def risk_allows_new_trade():
    r = _risk_roll()
    if r["halted"]:
        return False
    if r["pnl"] <= -abs(MAX_DAILY_LOSS_USDT):
        halt_auto(f"Daily loss limit {MAX_DAILY_LOSS_USDT} USDT hit")
        return False
    if r["trades"] >= MAX_TRADES_PER_DAY:
        halt_auto("Max trades/day reached")
        return False
    if r["consec_losses"] >= MAX_CONSEC_LOSSES:
        halt_auto(f"{MAX_CONSEC_LOSSES} consecutive losses hit")
        return False
    if time.time() - STATE["last_close_time"] < AUTO_COOLDOWN_SEC:
        return False
    return True


def record_trade_result(pnl):
    r = _risk_roll()
    r["pnl"] += float(pnl)
    r["consec_losses"] = (r["consec_losses"] + 1) if pnl < 0 else 0


_CACHE = {}
_TICKS = {}
LAST_LOG = {"key": None, "t": 0.0}
_LOCK_FD = None


def cached_call(key, ttl, fn, max_stale=0.0):
    """Polling-call cache. During a 429 backoff only POLLING calls wait; orders / position checks
    never go through here, so a rate limit can never block opening, closing or protecting a trade.
    Data served stale (after an error) is marked in STALE so the dashboard can warn."""
    now = time.time()
    hit = _CACHE.get(key)
    if hit and now - hit[0] <= ttl:
        return hit[1]
    if now < RATE["until"]:
        if hit and now - hit[0] <= ttl + max_stale:
            STALE[key] = time.time()
            return hit[1]
        raise CoinSwitchError(f"CoinSwitch HTTP 429: rate-limit backoff, {int(RATE['until'] - now) + 1}s baad dobara koshish")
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


def price_cached(coin, ttl=2.0, max_stale=0.0):
    return cached_call("price:" + coin, ttl, lambda: get_price(coin), max_stale)


def candles_cached(coin, interval="1m", max_stale=0.0):
    """Klines are re-fetched every 20s, and immediately when a new candle period starts."""
    step = INTERVAL_SECS.get(interval, 60)
    key = "candles:" + coin + ":" + interval
    now = time.time()
    bucket = int(now // step)
    hit = _CACHE.get(key)
    if hit and now - hit[0] <= 20.0 and hit[2] == bucket:
        return [dict(c) for c in hit[1]]
    if now < RATE["until"]:
        if hit and now - hit[0] <= 20.0 + max_stale:
            STALE[key] = time.time()
            return [dict(c) for c in hit[1]]
        raise CoinSwitchError(f"CoinSwitch HTTP 429: rate-limit backoff, {int(RATE['until'] - now) + 1}s baad dobara koshish")
    try:
        candles = get_candles(coin, interval)
    except Exception:
        if hit and now - hit[0] <= 20.0 + max_stale:
            STALE[key] = time.time()
            return [dict(c) for c in hit[1]]
        raise
    _CACHE[key] = (time.time(), candles, bucket)
    STALE.pop(key, None)
    return [dict(c) for c in candles]


def live_candles(coin, interval, price, max_stale=0.0):
    """Cached klines with the live price merged in. For 1m we also track our own tick high/low, so the
    current candle's range is not lost between two kline refreshes."""
    candles = candles_cached(coin, interval, max_stale)
    if price <= 0:
        return candles
    step = INTERVAL_SECS.get(interval, 60)
    now = time.time()
    tk = None
    if interval == "1m":
        bucket_start = int(now // step) * step
        tk = _TICKS.get((coin, interval))
        if not tk or tk["start"] != bucket_start:
            tk = {"start": bucket_start, "open": price, "high": price, "low": price}
            _TICKS[(coin, interval)] = tk
        tk["high"] = max(tk["high"], price)
        tk["low"] = min(tk["low"], price)
    if candles and now < candles[-1]["time"] + step:
        last = candles[-1]
        last["close"] = price
        last["high"] = max(last["high"], tk["high"] if tk else price)
        last["low"] = min(last["low"], tk["low"] if tk else price)
    elif tk:
        candles.append({"time": tk["start"], "open": tk["open"], "high": tk["high"], "low": tk["low"], "close": price})
    return candles


def fx_cached():
    """Last known USDT/INR rate without any network call (0.0 if unknown)."""
    hit = _CACHE.get("fx")
    try:
        return float(hit[1][0]) if hit else 0.0
    except Exception:
        return 0.0


def fx_rate():
    """USDT/INR rate, refreshed at most once a minute."""
    try:
        rate, _src = cached_call("fx", 60.0, get_usdt_inr_rate, 3600.0)
        return float(rate or 0.0)
    except Exception:
        return 0.0


def inr_fmt(x, dec=2):
    """Indian digit grouping: 6173401.2 -> ₹61,73,401.20"""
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


def dist(usdt):
    r = fx_cached()
    return inr_fmt(float(usdt) * r) if r > 0 else f"{float(usdt):.2f} USDT"


def money(usdt):
    r = fx_cached()
    return f"{inr_fmt(float(usdt) * r)} ({float(usdt):+.4f} USDT)" if r > 0 else f"{float(usdt):+.4f} USDT"


def set_diag(coin, text):
    STATE["auto_diag"] = {"coin": coin, "t": time.time(), "text": text}


def have_trade_lock():
    """Cross-process guard: only ONE process on this machine may place AUTO orders (prevents duplicate
    real orders if gunicorn is ever run with more than one worker)."""
    global _LOCK_FD
    if _LOCK_FD is not None:
        return True
    try:
        import fcntl
    except ImportError:
        return True
    try:
        fd = os.open(TRADE_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    try:
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
    except OSError:
        pass
    _LOCK_FD = fd
    return True


def _drop_lock_in_child():
    global _LOCK_FD
    if _LOCK_FD is not None:
        try:
            os.close(_LOCK_FD)
        except OSError:
            pass
        _LOCK_FD = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_drop_lock_in_child)


def position_for_strategy(coin):
    """Managing an open trade: fresh exchange read on every poll. Scanning for entries: every 8s only
    (open_live always re-checks with a fresh read before any order)."""
    meta = STATE.get("pos_meta")
    if meta and meta.get("coin") == coin:
        return get_position(coin)
    return cached_call("pos:" + coin, 8.0, lambda: get_position(coin))


def handle_exchange_close(coin, meta):
    """The position vanished while the bot thought it was open (exchange-side SL/TP hit, or closed in the
    app). Confirm twice, then count the result in the risk guards and remove leftover TP/SL orders.
    Returns True once handled."""
    now = time.time()
    first = meta.get("gone_since")
    if not first:
        meta["gone_since"] = now
        STATE["pos_meta"] = meta
        return False
    if now - first < 3.0:
        return False
    if get_position(coin):            # fresh re-check before touching any order
        meta.pop("gone_since", None)
        return False
    try:
        est = float(meta.get("last_upnl", 0.0))
    except Exception:
        est = 0.0
    record_trade_result(est)
    record(f"{coin} {meta.get('side', '?')} position exchange par band ho gayi (SL/TP/app) | Est PnL: {money(est)}")
    try:
        require_client().cancel_all_open_orders(coin + "USDT")
    except Exception as exc:
        record(f"WARN: orphan TP/SL cancel failed: {exc}")
    STATE["pos_meta"] = None
    STATE["last_close_time"] = now
    _CACHE.pop("pos:" + coin, None)
    return True


def check_auto_strategy(coin, price, candles):
    """1m Live Candle High/Low Scalping Strategy (Futures V2).

    Open Logic:
      - 1m candle range >= min_range_pct (default 0.40%)
      - Price touches/exceeds 1m live High -> SHORT
      - Price touches/drops below 1m live Low -> LONG
    Close Logic:
      - LONG closes when price >= candle_high * (1 - close_pct/100) [default high - 0.05%]
      - SHORT closes when price <= candle_low * (1 + close_pct/100) [default low + 0.05%]
      - Hard SL (0.5%), Hard TP (10%), Trailing SL (0.2%)
    """
    s = STATE["settings"]
    if not (s["auto"] and LIVE_TRADING and AUTO_TRADING_ALLOWED):
        return
    if not candles:
        return

    live_c = candles[-1]
    c_ts = live_c["time"]
    c_low = min(live_c["low"], price)
    c_high = max(live_c["high"], price)

    pos = position_for_strategy(coin)
    if not pos:
        meta0 = STATE.get("pos_meta")
        if meta0 and meta0.get("coin") == coin:
            if not handle_exchange_close(coin, meta0):
                return
        if not risk_allows_new_trade():
            _r = STATE["risk"]
            set_diag(coin, "AUTO ruka hua: " + (str(_r["halted"]) if _r["halted"] else "cooldown / risk guard"))
            return
        if s.get("one_trade_per_candle", True) and STATE.get("traded_candle_ts") == c_ts:
            set_diag(coin, "AUTO: is candle mein trade ho chuka, agli candle ka wait")
            return
        if c_low <= 0:
            return

        range_pct = ((c_high - c_low) / c_low) * 100.0
        tol = price * 0.0001  # 0.01% execution tolerance for live high/low touch
        set_diag(coin, (
            f"AUTO scan {coin}: 1m range {range_pct:.3f}% (chahiye >= {s['min_range_pct']}%) | "
            f"high se {dist(c_high - price)} neeche, low se {dist(price - c_low)} upar (touch tolerance {dist(tol)})"
            + (" -> range kam, wait" if range_pct < s["min_range_pct"] else " -> range theek, high/low touch ka wait")
        ))
        if range_pct < s["min_range_pct"]:
            return

        if price >= (c_high - tol):
            sig = "SHORT"
        elif price <= (c_low + tol):
            sig = "LONG"
        else:
            return
        if not have_trade_lock():
            set_diag(coin, "AUTO roka gaya: trade lock dusre process ke paas hai (Start Command mein --workers 1 rakhein)")
            return
        _CACHE.pop("pos:" + coin, None)   # next poll re-reads the position fresh
        open_live(coin, sig, s["amount"], s["leverage"], True, c_low, c_high, c_ts)
        return

    # Manage open position
    side = str(pos.get("position_side", "")).upper()
    entry = float(D(pos.get("avg_entry_price", price)))
    meta = STATE.get("pos_meta") or {
        "coin": coin,
        "side": side,
        "entry": entry,
        "peak": entry,
        "trough": entry,
        "candle_low": c_low,
        "candle_high": c_high,
        "candle_ts": c_ts,
        "auto": True,
    }

    # Update live extremes & expanding candle bounds
    if meta.get("candle_ts") == c_ts:
        meta["candle_high"] = max(meta.get("candle_high", c_high), c_high)
        meta["candle_low"] = min(meta.get("candle_low", c_low), c_low)

    if side == "LONG":
        meta["peak"] = max(meta.get("peak", entry), price)
    else:
        meta["trough"] = min(meta.get("trough", entry), price)
    STATE["pos_meta"] = meta
    meta.pop("gone_since", None)
    try:
        meta["last_upnl"] = float(D(pos.get("unrealised_pnl", 0)))
    except Exception:
        pass

    close_pct = s["close_pct"] / 100.0
    sl_pct = s["sl"] / 100.0
    tp_pct = s["tp"] / 100.0
    trail_pct = s["trail"] / 100.0

    if side == "LONG":
        candle_target = meta["candle_high"] * (1.0 - close_pct)
        trail_stop = meta["peak"] * (1.0 - trail_pct)
        hard_sl = entry * (1.0 - sl_pct)
        hard_tp = entry * (1.0 + tp_pct)

        if price <= hard_sl:
            close_live(coin, f"HARD SL ({s['sl']}%)")
        elif price <= trail_stop and trail_stop > entry:
            close_live(coin, f"TRAILING SL ({s['trail']}%)")
        elif price >= hard_tp:
            close_live(coin, f"HARD TP ({s['tp']}%)")
        elif meta["candle_high"] > entry and price >= candle_target and price > entry:
            close_live(coin, f"CANDLE EXIT (High - {s['close_pct']}%)")

    elif side == "SHORT":
        candle_target = meta["candle_low"] * (1.0 + close_pct)
        trail_stop = meta["trough"] * (1.0 + trail_pct)
        hard_sl = entry * (1.0 + sl_pct)
        hard_tp = entry * (1.0 - tp_pct)

        if price >= hard_sl:
            close_live(coin, f"HARD SL ({s['sl']}%)")
        elif price >= trail_stop and trail_stop < entry:
            close_live(coin, f"TRAILING SL ({s['trail']}%)")
        elif price <= hard_tp:
            close_live(coin, f"HARD TP ({s['tp']}%)")
        elif meta["candle_low"] < entry and price <= candle_target and price < entry:
            close_live(coin, f"CANDLE EXIT (Low + {s['close_pct']}%)")


BG_THREAD = None
BG_PID = None
BOT_STATUS = "not started"
START_LOCK = threading.Lock()


def background_bot():
    while True:
        HB["loop"] = time.time()
        try:
            s = STATE["settings"]
            if not (s["auto"] and AUTO_TRADING_ALLOWED and LIVE_TRADING):
                time.sleep(2)
                continue
            fx_rate()      # keeps the USDT/INR cache warm for INR log lines (at most 1 call/min)
            coin = s.get("auto_coin", "BTC")
            price, _ = price_cached(coin, 1.5)
            candles = live_candles(coin, "1m", price)
            with LOCK:
                if price > 0:
                    STATE["last_price"] = price
                    STATE["last_time"] = time.time()
                    check_auto_strategy(coin, price, candles)
            STATE["last_error"] = None
            now = time.time()
            if HB["in_error"]:
                record(f"✅ Data wapas aa gaya (recovered) | error {int(now - HB['err_since'])}s raha")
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
            HB["last_err"], HB["last_err_t"] = msg[:160], now
            if not HB["in_error"]:
                HB["in_error"], HB["err_since"] = True, now
            if key != LAST_LOG["key"] or now - LAST_LOG["t"] > 300:
                if rate_limited:
                    record("AUTO: CoinSwitch rate limit (429), bot kuch der ruk kar dobara koshish karega")
                else:
                    record("AUTO error: " + msg)
                LAST_LOG["key"], LAST_LOG["t"] = key, now
            STATE["last_error"] = msg
            if rate_limited:
                time.sleep(max(2.0, RATE["until"] - time.time()))
        time.sleep(2.0)


def background_guard():
    """Runs the worker loop and records the reason if it ever dies."""
    try:
        background_bot()
    except BaseException as exc:
        import traceback
        traceback.print_exc()
        STATE["worker_death"] = repr(exc)[:300]
        record("WORKER DIED: " + repr(exc)[:200])


def bot_status_text():
    if BG_THREAD is not None and BG_THREAD.is_alive():
        return "running"
    if BG_THREAD is not None:
        return "worker thread stopped (Render logs dekhein)"
    return BOT_STATUS


def ensure_worker():
    """Start (or restart) the background worker in THIS process. Called at import and on every request,
    so it also recovers when gunicorn forked after import (threads do not survive a fork)."""
    global BG_THREAD, BG_PID, BOT_STATUS
    if not (LIVE_TRADING and AUTO_TRADING_ALLOWED):
        BOT_STATUS = "auto trading locked: LIVE_TRADING / AUTO_TRADING_ALLOWED env YES nahi hain"
        return
    if CLIENT is None:
        BOT_STATUS = "API client nahi bana: " + (CLIENT_ERROR or "COINSWITCH_API_KEY / COINSWITCH_SECRET_KEY set nahi hain")
        return
    if not DASHBOARD_PASSWORD:
        BOT_STATUS = "DASHBOARD_PASSWORD set nahi hai"
        return
    if BG_THREAD is not None and BG_THREAD.is_alive():
        return
    with START_LOCK:
        if BG_THREAD is not None and BG_THREAD.is_alive():
            return
        restarted = BG_THREAD is not None
        why = ""
        if restarted:
            if BG_PID != os.getpid():
                why = "process fork ke baad (gunicorn preload/fork)"
            else:
                why = "thread mar gaya: " + str(STATE.get("worker_death"))
        BG_THREAD = threading.Thread(target=background_guard, daemon=True, name="futures-v2-bot-worker")
        BG_THREAD.start()
        BG_PID = os.getpid()
        BOT_STATUS = "running"
        if restarted:
            record("Background worker restart hua - " + why)
            print("[live-bot] worker restarted:", why, flush=True)


def auth_required():
    if not DASHBOARD_PASSWORD:
        return Response("Set DASHBOARD_PASSWORD in Render Environment before using this app.", 503)
    auth = request.authorization
    if (
        not auth
        or not hmac.compare_digest(auth.username or "", DASHBOARD_USER)
        or not hmac.compare_digest(auth.password or "", DASHBOARD_PASSWORD)
    ):
        return Response("Login required", 401, {"WWW-Authenticate": "Basic realm=FutureV2Bot"})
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
<title>CoinSwitch Futures V2 Bot</title>
<style>
body{font-family:Arial,sans-serif;text-align:center;padding:8px;background:#fafafa;color:#111}
button{padding:9px 14px;margin:3px;font-size:14px;border-radius:8px;border:1px solid #222;cursor:pointer}
.long{background:#16a34a;color:#fff;border-color:#15803d}
.short{background:#dc2626;color:#fff;border-color:#b91c1c}
.close{background:#111;color:#fff}
.tf{background:#e5e7eb}.tf.active{background:#111;color:#fff}
.tool{background:#fff;border:2px solid #7c3aed}.tool.active{background:#7c3aed;color:#fff}
.box{background:#fff;border:1px solid #d1d5db;border-radius:10px;padding:12px;margin:10px auto;max-width:860px;text-align:left}
input,select{padding:7px;margin:4px;font-size:14px;width:95px;border:1px solid #9ca3af;border-radius:6px}
.hlbox{background:#fffbeb;border:1px solid #f59e0b;border-radius:8px;padding:9px;margin-top:8px}
.tpbox{background:#f0fdf4;border:1px solid #22c55e;border-radius:8px;padding:8px;margin-top:8px}
.slbox{background:#fef2f2;border:1px solid #ef4444;border-radius:8px;padding:8px;margin-top:6px}
</style>
</head>
<body>
<h2>CoinSwitch PRO — Futures V2 Live Bot</h2>
<div>
  <button onclick="load('BTC')">BTC</button>
  <button onclick="load('ETH')">ETH</button>
  <button onclick="load('SOL')">SOL</button>
  <button onclick="load('DOGE')">DOGE</button>
  <button onclick="load('XRP')">XRP</button>
  <button onclick="load('ADA')">ADA</button>
  <button onclick="load('BNB')">BNB</button>
</div>

<h1 id="p">Loading...</h1>
<div id="rangeBox" class="box" style="font-size:14px;max-width:860px;margin:6px auto">📏 Live candle range: loading...</div>
<div>
  <b style="color:#15803d">● FUTURES V2 ONLY (EXCHANGE_2)</b> |
  <span style="font-size:13px">1m High pe SHORT · 1m Low pe LONG · Min Range <span id="minRangeTxt">0.40</span>%</span>
</div>

<h2 id="bal" style="color:#0a7">💰 Futures V2 Wallet: Available USDT -- | ₹ --</h2>
<h3 id="locked" style="color:#d97706">🔒 Locked USDT -- | Total USDT --</h3>
<h4 id="fx">USDT/INR rate: loading...</h4>
<div id="hb" style="font-size:13px;margin:4px 0">🫀 Bot status: loading...</div>
<div style="font-size:12px;margin-bottom:6px"><a href="/api/diag" target="_blank">🔧 API connection check</a></div>

<div class="box" id="mainWallet">
  Main CoinSwitch Spot Portfolio (read-only): <button onclick="checkMainWallet()">Check Main INR Wallet</button>
</div>

<h3 id="pos">No Position</h3>
<h3 id="trailInfo" style="color:#7c3aed">Trailing / Candle Target: -</h3>
<h3 id="pnl" style="color:blue">Live Unrealised PnL: USDT 0</h3>

<div style="margin:10px 0">
  <button class="long" onclick="trade('LONG')">🟢 Manual LONG</button>
  <button class="short" onclick="trade('SHORT')">🔴 Manual SHORT</button>
  <button class="close" onclick="trade('CLOSE')">❌ Close Position</button>
  <button onclick="refreshWallet()">🔄 Refresh Wallet</button>
</div>

<div class="box">
  <b>⚙️ STRATEGY & RISK SETTINGS (Futures V2)</b><br>
  Coin: <select id="auto_coin" onchange="saveSet()">
    <option selected>BTC</option><option>ETH</option><option>SOL</option><option>DOGE</option><option>XRP</option><option>ADA</option><option>BNB</option>
  </select> &nbsp;
  Leverage (__MIN_LEV__–__MAX_LEV__x): <input id="lev" type="number" value="__DEF_LEV__" min="__MIN_LEV__" max="__MAX_LEV__" onchange="saveSet()"> &nbsp;
  Margin USDT (__MIN_MARGIN__–__MAX_MARGIN__): <input id="amt" type="number" value="__DEF_MARGIN__" min="__MIN_MARGIN__" max="__MAX_MARGIN__" step="0.1" onchange="saveSet()"><br>
  TP %: <input id="tp" type="number" value="10.0" step="0.5" onchange="saveSet()"> &nbsp;
  SL %: <input id="sl" type="number" value="0.5" step="0.1" onchange="saveSet()"> &nbsp;
  Trail %: <input id="trail" type="number" value="0.2" step="0.05" onchange="saveSet()"><br>

  <div class="hlbox">
    <b>⚡ 1m Live Candle Entry / Exit Parameters</b><br>
    Min Candle Range %: <input id="min_range_pct" type="number" value="0.40" step="0.05" onchange="saveSet()"> % &nbsp;
    Candle Close Offset %: <input id="close_pct" type="number" value="0.05" step="0.01" onchange="saveSet()"> % &nbsp;
    1 Trade / Candle: <select id="one_trade" onchange="saveSet()"><option value="1" selected>YES</option><option value="0">NO</option></select><br>
    <small>SHORT @ 1m High → Close @ Low + Close% | LONG @ 1m Low → Close @ High - Close%</small>
  </div>

  <div style="margin-top:10px">
    <b>🤖 AUTO TRADING:</b>
    <select id="auto" onchange="if(this.value=='1'&&!confirm('AUTO LIVE ON karein? Real Futures V2 orders lagेंगे.')){this.value='0';return;}saveSet()">
      <option value="0" selected>OFF</option>
      <option value="1">ON (Live)</option>
    </select>
    <span id="autoTxt" style="font-weight:bold">AUTO OFF</span>
    <button class="close" onclick="fetch('/api/kill?close=1',{method:'POST'}).then(()=>{document.getElementById('auto').value='0';document.getElementById('autoTxt').innerText='AUTO OFF';alert('KILL SWITCH: Auto stopped & close requested');})">🛑 KILL + CLOSE</button>
  </div>
  <div id="tpPreview"></div>
</div>

<div style="margin-top:10px">
  <b>⏱️ TIMEFRAME:</b>
  <button class="tf active" id="tf-1m" onclick="setTF('1m')">1m</button>
  <button class="tf" id="tf-5m" onclick="setTF('5m')">5m</button>
  <button class="tf" id="tf-15m" onclick="setTF('15m')">15m</button>
  <button class="tf" id="tf-1h" onclick="setTF('1h')">1h</button>
  <button class="tf" id="tf-4h" onclick="setTF('4h')">4h</button>
  <button class="tf" id="tf-1d" onclick="setTF('1d')">1D</button>
</div>

<div style="margin-top:8px">
  <b>📐 CHART LINES:</b>
  <button class="tool active" id="tool-none" onclick="setTool('none')">🖱️ Normal</button>
  <button class="tool" id="tool-h" onclick="setTool('h')">➖ H-Line</button>
  <button class="tool" id="tool-v" onclick="setTool('v')">➡️ V-Line</button>
  <button class="tool" onclick="clearLines()">🗑️ Clear</button>
</div>

<canvas id="c" width="860" height="340" style="border:1px solid #222;background:#fff;width:100%;max-width:860px;margin-top:10px;cursor:crosshair"></canvas>

<h3>📜 Trade & Bot Logs</h3>
<div class="box" id="h" style="max-height:260px;overflow-y:auto;font-family:monospace;font-size:12px"></div>

<script>
let FX=0, cur='BTC', tf='1m', tool='none', hLines=[], vLines=[], lastCandles=[], lastPrice=0, curPos=null, curEntry=0;

function setTF(t){
  tf=t;
  document.querySelectorAll('.tf').forEach(b=>b.classList.remove('active'));
  document.getElementById('tf-'+t).classList.add('active');
  fetchData();
}
function setTool(t){
  tool=t;
  document.querySelectorAll('.tool').forEach(b=>b.classList.remove('active'));
  document.getElementById('tool-'+t).classList.add('active');
}
function clearLines(){hLines=[];vLines=[];drawChart();}
async function load(coin){
  cur=coin;            // only changes the chart / manual-trade coin; the AUTO coin has its own dropdown
  fetchData();
}
async function saveSet(){
  let payload={
    leverage: document.getElementById('lev').value,
    amount: document.getElementById('amt').value,
    tp: document.getElementById('tp').value,
    sl: document.getElementById('sl').value,
    trail: document.getElementById('trail').value,
    auto: document.getElementById('auto').value,
    auto_coin: document.getElementById('auto_coin').value,
    close_pct: document.getElementById('close_pct').value,
    min_range_pct: document.getElementById('min_range_pct').value,
    one_trade_per_candle: document.getElementById('one_trade').value === '1'
  };
  let r=await fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  let d=await r.json();
  if(!r.ok||!d.ok){alert(d.msg||'Invalid setting');return;}
  document.getElementById('autoTxt').innerText = payload.auto=='1'
    ? ('AUTO ON ('+payload.auto_coin+' | Range >= '+payload.min_range_pct+'%)')
    : 'AUTO OFF';
  let mr=document.getElementById('minRangeTxt'); if(mr) mr.innerText=payload.min_range_pct;
  updateTpSlPreview();
}
async function trade(side){
  if(side!=='CLOSE' && !confirm('REAL CoinSwitch Futures V2 order: '+side+' '+cur+'?')) return;
  let r=await fetch('/api/trade',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({coin:cur,side:side})});
  let d=await r.json();
  alert(d.msg||JSON.stringify(d));
  fetchData();
}
async function refreshWallet(){
  try{
    let r=await fetch('/api/wallet',{cache:'no-store'});
    let d=await r.json();
    if(!r.ok||!d.ok) throw new Error(d.error||'Wallet error');
    alert('Futures V2 Wallet\\nAvailable: '+d.available+' USDT\\nTotal: '+d.total+' USDT');
    fetchData();
  }catch(e){alert('Wallet error: '+e.message);}
}
async function checkMainWallet(){
  let box=document.getElementById('mainWallet');
  box.innerText='Checking main CoinSwitch INR portfolio...';
  try{
    let r=await fetch('/api/main-wallet',{cache:'no-store'});
    let d=await r.json();
    if(!r.ok||!d.ok) throw new Error(d.error||'Error');
    box.innerText='Main Spot Wallet (Read-only): Available ₹'+Number(d.available_inr).toLocaleString('en-IN',{minimumFractionDigits:2})+' | Total ₹'+Number(d.total_inr).toLocaleString('en-IN',{minimumFractionDigits:2});
  }catch(e){box.innerText='Main INR check failed: '+e.message;}
}
function fmtINR(n,d){d=(d==null)?2:d;return '₹'+Number(n).toLocaleString('en-IN',{minimumFractionDigits:d,maximumFractionDigits:d});}
function fmtUSDT(n){return 'USDT '+Number(n).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:4});}
function fmtP(n){return FX>0?fmtINR(n,2):fmtUSDT(n);}
function fmtPrice(n){return fmtP(n);}

function updateTpSlPreview(){
  let tp=parseFloat(document.getElementById('tp').value)||0;
  let sl=parseFloat(document.getElementById('sl').value)||0;
  let lev=parseFloat(document.getElementById('lev').value)||10;
  let amt=parseFloat(document.getElementById('amt').value)||1;
  let fee=amt*lev*0.0012;
  let tpGross=amt*lev*tp/100;
  let slGross=amt*lev*sl/100;
  let basePrice=(curPos&&curEntry>0)?curEntry:lastPrice;
  let side=(curPos&&curPos.side)?curPos.side:'LONG';
  let tpPrice=side=='LONG'?basePrice*(1+tp/100):basePrice*(1-tp/100);
  let slPrice=side=='LONG'?basePrice*(1-sl/100):basePrice*(1+sl/100);
  document.getElementById('tpPreview').innerHTML=
    '<div class="tpbox"><b>🎯 TP ('+tp+'%)</b> → Price <b>'+fmtPrice(tpPrice)+'</b> | Est Net: <b style="color:green">+'+(tpGross-fee).toFixed(3)+' USDT'+(FX>0?' (₹'+((tpGross-fee)*FX).toFixed(2)+')':'')+'</b></div>'+
    '<div class="slbox"><b>🛑 SL ('+sl+'%)</b> → Price <b>'+fmtPrice(slPrice)+'</b> | Est Net: <b style="color:red">-'+ (slGross+fee).toFixed(3)+' USDT'+(FX>0?' (₹'+((slGross+fee)*FX).toFixed(2)+')':'')+'</b></div>';
}

function drawChart(){
  let cv=document.getElementById('c'), x=cv.getContext('2d');
  x.clearRect(0,0,860,340);
  if(!lastCandles.length) return;
  let allLow=[...lastCandles.map(a=>a.low),lastPrice];
  let allHigh=[...lastCandles.map(a=>a.high),lastPrice];
  let lo=Math.min(...allLow), hi=Math.max(...allHigh), rg=(hi-lo)||1;
  lo-=rg*0.08; hi+=rg*0.08; rg=hi-lo;
  let chartW=700, w=chartW/lastCandles.length;
  let yOf=p=>10+((hi-p)/rg)*300;
  let xOf=i=>i*w+w/2;

  x.font='11px Arial'; x.fillStyle='#555'; x.strokeStyle='#eee';
  for(let i=0;i<=5;i++){
    let p=lo+(rg*i/5), y=yOf(p);
    x.beginPath(); x.moveTo(0,y); x.lineTo(chartW,y); x.stroke();
    x.fillText(fmtP(p),706,y+4);
  }
  let yL=yOf(lastPrice);
  x.strokeStyle='#2563eb'; x.setLineDash([4,3]);
  x.beginPath(); x.moveTo(0,yL); x.lineTo(chartW,yL); x.stroke();
  x.setLineDash([]);

  hLines.forEach(p=>{let y=yOf(p);x.strokeStyle='#7c3aed';x.setLineDash([6,4]);x.beginPath();x.moveTo(0,y);x.lineTo(chartW,y);x.stroke();x.setLineDash([]);});
  vLines.forEach(idx=>{let px=xOf(idx);x.strokeStyle='#f59e0b';x.setLineDash([6,4]);x.beginPath();x.moveTo(px,0);x.lineTo(px,310);x.stroke();x.setLineDash([]);});

  lastCandles.forEach((c,i)=>{
    let px=xOf(i), yH=yOf(c.high), yL2=yOf(c.low), yO=yOf(c.open), yC=yOf(c.close);
    let g=c.close>=c.open;
    x.strokeStyle=g?'#16a34a':'#dc2626'; x.fillStyle=g?'#16a34a':'#dc2626';
    x.beginPath(); x.moveTo(px,yH); x.lineTo(px,yL2); x.stroke();
    let bw=(i==lastCandles.length-1)?10:7;
    x.fillRect(px-bw/2,Math.min(yO,yC),bw,Math.max(3,Math.abs(yC-yO)));
  });

  x.fillStyle='#2563eb'; x.fillRect(706,yL-10,146,20);
  x.fillStyle='#fff'; x.fillText(fmtP(lastPrice),710,yL+4);
}

document.getElementById('c').addEventListener('click',function(e){
  if(tool=='none'||!lastCandles.length) return;
  let rect=this.getBoundingClientRect();
  let cx=(e.clientX-rect.left)*(860/rect.width);
  let cy=(e.clientY-rect.top)*(340/rect.height);
  let lo=Math.min(...lastCandles.map(a=>a.low)), hi=Math.max(...lastCandles.map(a=>a.high)), rg=(hi-lo)||1;
  lo-=rg*0.08; hi+=rg*0.08; rg=hi-lo;
  if(tool=='h') hLines.push(hi-((cy-10)/300)*rg);
  if(tool=='v') vLines.push(Math.floor(cx/(700/lastCandles.length)));
  drawChart();
});

async function fetchData(){
  try{
    let r=await fetch('/api/data?coin='+cur+'&interval='+tf,{cache:'no-store'});
    let d=await r.json();
    FX=(d.usdt_inr&&d.usdt_inr>0)?d.usdt_inr:0;
    let K=FX>0?FX:1;
    if(Array.isArray(d.candles) && d.candles.length) lastCandles=d.candles.map(function(c){return {time:c.time,open:c.open*K,high:c.high*K,low:c.low*K,close:c.close*K};});
    let pUsdt=(typeof d.price_usdt==='number' && d.price_usdt>0)?d.price_usdt:(lastPrice/K);
    if(typeof d.price_usdt==='number' && d.price_usdt>0) lastPrice=d.price_usdt*K;
    curPos=d.pos_obj||null;
    curEntry=(d.entry_usdt||0)*K;
    document.getElementById('p').innerText=cur+' : '+fmtP(lastPrice)+(FX>0?(' ('+Number(pUsdt).toFixed(2)+' USDT)'):'')+' | '+(d.position||'')+' | 24h '+(d.change||0)+'%';
    document.getElementById('bal').innerText='💰 Futures V2 Available: '+Number(d.balance||0).toFixed(4)+' USDT | ₹ '+(d.balance_inr==null?'--':Number(d.balance_inr).toLocaleString('en-IN',{maximumFractionDigits:2}));
    document.getElementById('locked').innerText='🔒 Locked: '+Number(d.locked||0).toFixed(4)+' USDT | Total: '+Number(d.total||0).toFixed(4)+' USDT';
    document.getElementById('fx').innerText='1 USDT = ₹ '+(d.usdt_inr||'Unavailable')+' | '+(d.fx_source||'')+(d.error?(' | ⚠️ '+d.error):'');
    document.getElementById('pos').innerText=d.pos_msg||'No Position';
    document.getElementById('trailInfo').innerText=d.trail_msg||'Trailing / Candle Target: -';
    let p=document.getElementById('pnl');
    p.innerText='Live Unrealised PnL: '+(d.live_pnl||0)+' USDT ('+(d.live_pct||0)+'%) | ₹ '+(d.live_pnl_inr==null?'--':d.live_pnl_inr);
    p.style.color=(d.live_pnl||0)>=0?'green':'red';
    if(Array.isArray(d.history)) document.getElementById('h').innerHTML=d.history.map(x=>'<div>'+x+'</div>').join('');
    drawChart();
    updateTpSlPreview();
    renderRange(d);
    renderHB(d);
  }catch(e){
    document.getElementById('fx').innerText='⚠️ Fetch error: '+e.message;
  }
}
function renderRange(d){
  let el=document.getElementById('rangeBox'), lr=d.live_range||{}, m=lr.m1, t=lr.tf, K=FX>0?FX:1, min=Number(lr.min_pct)||0;
  if(!m){el.innerHTML='📏 Live candle range: --';return;}
  let ok=m.pct>=min, col=ok?'#15803d':'#b45309';
  let w=Math.max(2,Math.min(100,min>0?m.pct/min*100:100));
  let mny=function(v){return FX>0?fmtINR(v*K,2):fmtUSDT(v);};
  el.innerHTML='📏 <b>Live 1m candle range: <span style="color:'+col+'">'+m.pct.toFixed(3)+'%</span></b> (chahiye &ge; '+min+'%) '+(ok?'✅':'⏳')
    +'<div style="background:#e5e7eb;height:8px;border-radius:4px;margin:4px 0"><div style="width:'+w+'%;height:8px;border-radius:4px;background:'+col+'"></div></div>'
    +'High '+mny(m.high)+' | Low '+mny(m.low)+' | Range '+mny(m.high-m.low)+' | ⏱ '+m.secs_left+'s me candle band'
    +((t&&t.interval!=='1m')?('<br>'+t.interval+' candle range: <b>'+t.pct.toFixed(3)+'%</b>'):'');
}
function renderHB(d){
  let h=d.hb||{}, el=document.getElementById('hb'), s=[], col='#15803d';
  let mode=d.live_enabled?'🔴 LIVE orders ON':'🔒 LIVE locked';
  if(!h.running && h.active){s.push('❌ Background bot band hai'); col='#b91c1c';}
  else if(!h.active){s.push((d.live_enabled&&d.auto_allowed)?'😴 Bot idle (AUTO OFF)':'🔒 Auto trading locked (LIVE_TRADING / AUTO_TRADING_ALLOWED env YES nahi)'); col='#475569';}
  else if(h.ok_age!=null && h.ok_age>20){s.push('⚠️ Bot chal raha par data '+h.ok_age+'s se purana'); col='#b45309';}
  else s.push('✅ Bot chal raha');
  if(h.loop_age!=null) s.push('loop '+h.loop_age+'s pehle');
  if(h.active && h.ok_age!=null) s.push('last data '+h.ok_age+'s pehle');
  s.push('errors aaj: '+(h.errors_today||0));
  let txt='🫀 '+mode+' | '+s.join(' | ');
  if(h.stale_age!=null) txt+='<br>⚠️ Exchange error: dashboard par '+h.stale_age+'s purana data dikh raha hai';
  if(h.last_error && h.last_error_age!=null && h.last_error_age<1800) txt+='<br><small>Last error ('+Math.round(h.last_error_age/60)+' min pehle): '+String(h.last_error).replace(/</g,'&lt;')+(h.in_error?' (abhi bhi chal raha)':' (theek ho gaya)')+'</small>';
  el.style.color=col; el.innerHTML=txt;
}
async function loadSettings(){
  try{
    let r=await fetch('/api/settings',{cache:'no-store'}); let d=await r.json(); if(!d.ok||!d.settings) return;
    let s=d.settings, set=function(id,v){let e=document.getElementById(id); if(e&&v!==undefined&&v!==null) e.value=v;};
    set('lev',s.leverage); set('amt',s.amount); set('tp',s.tp); set('sl',s.sl); set('trail',s.trail);
    set('auto',s.auto?'1':'0'); set('auto_coin',s.auto_coin); set('close_pct',s.close_pct); set('min_range_pct',s.min_range_pct);
    set('one_trade',s.one_trade_per_candle?'1':'0');
    document.getElementById('autoTxt').innerText=s.auto?('AUTO ON ('+s.auto_coin+' | Range >= '+s.min_range_pct+'%)'):'AUTO OFF';
    let mr=document.getElementById('minRangeTxt'); if(mr) mr.innerText=s.min_range_pct;
  }catch(e){}
}
setInterval(fetchData, 4000);
loadSettings().then(fetchData);
</script>
</body>
</html>
"""


@app.route("/")
def home():
    page = (
        HTML.replace("__MIN_MARGIN__", str(MIN_MARGIN_USDT))
        .replace("__MAX_MARGIN__", str(MAX_MARGIN_USDT))
        .replace("__DEF_MARGIN__", str(STATE["settings"]["amount"]))
        .replace("__MIN_LEV__", str(MIN_LEVERAGE))
        .replace("__MAX_LEV__", str(MAX_LEVERAGE))
        .replace("__DEF_LEV__", str(STATE["settings"]["leverage"]))
    )
    return render_template_string(page)


@app.route("/healthz")
def healthz():
    return jsonify({
        "ok": True,
        "engine": "futures_v2_only",
        "live_trading": LIVE_TRADING,
        "auto_allowed": AUTO_TRADING_ALLOWED,
        "bot_running": bool(BG_THREAD is not None and BG_THREAD.is_alive()),
        "bot_status": bot_status_text(),
        "worker_death": STATE.get("worker_death"),
        "pid": os.getpid(),
        "worker_pid": BG_PID,
    })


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
        if "tp" in data:
            s["tp"] = float(data["tp"])
        if "sl" in data:
            s["sl"] = float(data["sl"])
        if "trail" in data:
            s["trail"] = float(data["trail"])
        if "auto" in data:
            s["auto"] = str(data["auto"]).lower() in ("1", "true", "on", "yes")
        if "auto_coin" in data and str(data["auto_coin"]).upper() in COINS:
            s["auto_coin"] = str(data["auto_coin"]).upper()
        if "close_pct" in data:
            s["close_pct"] = float(data["close_pct"])
        if "min_range_pct" in data:
            s["min_range_pct"] = float(data["min_range_pct"])
        if "one_trade_per_candle" in data:
            s["one_trade_per_candle"] = str(data["one_trade_per_candle"]).lower() in ("1", "true", "yes")

        if s["amount"] <= 0 or min(s["tp"], s["sl"], s["trail"], s["close_pct"], s["min_range_pct"]) <= 0:
            raise ValueError("Amount, TP, SL, Trail, Close% aur Min Range% positive hone chahiye.")
        if not (MIN_LEVERAGE <= s["leverage"] <= MAX_LEVERAGE):
            raise ValueError(f"Leverage {MIN_LEVERAGE}–{MAX_LEVERAGE}x ke beech honi chahiye.")
        lo, hi = D(MIN_MARGIN_USDT), D(MAX_MARGIN_USDT)
        if not (lo <= D(str(s["amount"])) <= hi):
            raise ValueError(f"Margin {lo}–{hi} USDT ke beech hona chahiye.")
    except Exception as exc:
        s.clear()
        s.update(backup)
        return jsonify({"ok": False, "msg": str(exc)}), 400
    return jsonify({"ok": True, "settings": s, "live_trading": LIVE_TRADING, "auto_allowed": AUTO_TRADING_ALLOWED})


@app.route("/api/diag")
def diag_api():
    """Tests each CoinSwitch endpoint separately, so a 401 can be traced to its exact cause."""
    checks = []

    def add(name, fn):
        t0 = time.time()
        try:
            res = fn()
            checks.append({"name": name, "ok": True, "ms": int((time.time() - t0) * 1000), "detail": str(res)[:160]})
        except Exception as exc:
            checks.append({"name": name, "ok": False, "ms": int((time.time() - t0) * 1000), "detail": str(exc)[:300]})

    add("server time (public)", lambda: requests.get(BASE_URL + "/trade/api/v2/time", timeout=6).json())
    add("outbound IP of this server", lambda: requests.get("https://api.ipify.org?format=json", timeout=5).json())
    if CLIENT is not None:
        add("validate keys", lambda: CLIENT.request("GET", "/trade/api/v2/validate/keys"))
        add("spot ticker USDT/INR", CLIENT.usdt_inr_ticker)
        add("futures ticker BTCUSDT", lambda: CLIENT.ticker("BTCUSDT"))
        add("futures klines BTCUSDT 1m", lambda: CLIENT.klines("BTCUSDT", "1"))
        add("futures instrument_info", CLIENT.instruments)
        add("futures wallet_balance", CLIENT.wallet)
    ok = {c["name"]: c["ok"] for c in checks}
    fut = [ok.get(n) for n in ("futures ticker BTCUSDT", "futures klines BTCUSDT 1m", "futures instrument_info",
                               "futures wallet_balance")]
    spot_ok = bool(ok.get("spot ticker USDT/INR"))
    if CLIENT is None:
        verdict = "API client nahi bana: " + (CLIENT_ERROR or "COINSWITCH_API_KEY / COINSWITCH_SECRET_KEY set nahi hain")
    elif all(fut):
        verdict = "Sab futures endpoints theek hain."
    elif spot_ok and not any(fut):
        verdict = ("Key aur signature theek hain (spot chal raha hai), par saare futures endpoints reject ho rahe hain. "
                   "Sambhavna: is API key ko futures access nahi hai ya futures access band ho gaya. "
                   "CoinSwitch support (api@coinswitch.co) se poochhein ya nayi key banakar Render env update karein.")
    elif not spot_ok and not any(fut):
        verdict = ("Spot aur futures dono reject ho rahe hain: API key/secret galat ya badli hui hai, "
                   "ya server ka clock 60s se zyada aage-peeche hai. Nayi key banakar Render env update karein.")
    else:
        verdict = "Kuch endpoints chal rahe hain aur kuch nahi: neeche ki list dekhein."
    return jsonify({
        "a_verdict": verdict,
        "checks": checks,
        "live_trading": LIVE_TRADING,
        "auto_allowed": AUTO_TRADING_ALLOWED,
        "api_key_length": len(API_KEY),
        "api_key_last4": API_KEY[-4:] if API_KEY else "",
        "secret_set": bool(SECRET_KEY),
        "local_epoch_ms": int(time.time() * 1000),
        "time_ist": now_ist(),
    })


@app.route("/api/main-wallet")
def main_wallet_api():
    try:
        response = require_client().spot_portfolio()
        raw = unwrap(response)
        if isinstance(raw, dict):
            raw = raw.get("portfolio", raw.get("balances", raw.get("data", raw)))
        if not isinstance(raw, list):
            raise CoinSwitchError("Portfolio format unexpected")
        inr_row = next((x for x in raw if isinstance(x, dict) and str(x.get("currency", "")).upper() == "INR"), None)
        if inr_row is None:
            raise CoinSwitchError("INR row not found in portfolio")
        available = D(inr_row.get("main_balance", 0))
        blocked = D(inr_row.get("blocked_balance_order", 0))
        return jsonify({
            "ok": True,
            "available_inr": float(available),
            "blocked_inr": float(blocked),
            "total_inr": float(available + blocked),
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502


@app.route("/api/wallet")
def wallet_api():
    try:
        wallet = wallet_balances()
        rate, fx_source = get_usdt_inr_rate()
        return jsonify({
            "ok": True,
            **wallet,
            "usdt_inr": rate or None,
            "available_inr": round(wallet["available"] * rate, 2) if rate else None,
            "total_inr": round(wallet["total"] * rate, 2) if rate else None,
            "fx_source": fx_source,
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502


@app.route("/api/kill", methods=["POST"])
def kill_switch():
    halt_auto("Manual kill switch")
    out = {"ok": True, "auto": False}
    if request.args.get("close") == "1":
        try:
            with LOCK:
                out["close"] = close_live(STATE["settings"].get("auto_coin", "SOL"), "KILL SWITCH")
        except Exception as exc:
            out["close_error"] = str(exc)
    return jsonify(out)


@app.route("/api/auto/resume", methods=["POST"])
def auto_resume():
    if not (LIVE_TRADING and AUTO_TRADING_ALLOWED):
        return jsonify({"ok": False, "msg": "LIVE_TRADING / AUTO_TRADING_ALLOWED env YES nahi hai"}), 403
    STATE["risk"]["halted"] = None
    STATE["settings"]["auto"] = True
    record("AUTO resumed manually")
    return jsonify({"ok": True})


@app.route("/api/risk")
def risk_status():
    return jsonify({
        "live": LIVE_TRADING,
        "auto_allowed": AUTO_TRADING_ALLOWED,
        "auto_on": STATE["settings"]["auto"],
        "risk": _risk_roll(),
        "limits": {
            "daily_loss": MAX_DAILY_LOSS_USDT,
            "trades_per_day": MAX_TRADES_PER_DAY,
            "consec_losses": MAX_CONSEC_LOSSES,
            "cooldown_sec": AUTO_COOLDOWN_SEC,
        },
    })


@app.route("/api/trade", methods=["POST"])
def trade_api():
    if not LIVE_TRADING:
        return jsonify({"ok": False, "msg": "LIVE_TRADING=YES set nahi hai; live orders locked hain."}), 403
    data = request.get_json(silent=True) or {}
    coin = str(data.get("coin", "SOL")).upper()
    side = str(data.get("side", "")).upper()
    if coin not in COINS:
        return jsonify({"ok": False, "msg": "Unsupported coin"}), 400
    try:
        with LOCK:
            if side == "CLOSE":
                result = close_live(coin, "MANUAL CLOSE")
            elif side in ("LONG", "SHORT"):
                price_now, _ = price_cached(coin, 1.5)
                candles = live_candles(coin, "1m", price_now)
                c_low = candles[-1]["low"] if candles else 0.0
                c_high = candles[-1]["high"] if candles else 0.0
                c_ts = candles[-1]["time"] if candles else None
                result = open_live(
                    coin,
                    side,
                    STATE["settings"]["amount"],
                    STATE["settings"]["leverage"],
                    False,
                    c_low,
                    c_high,
                    c_ts,
                )
            else:
                raise CoinSwitchError("Side LONG, SHORT ya CLOSE hona chahiye.")
        return jsonify({"ok": True, "msg": f"{coin} {side} order Futures V2 par bhej diya gaya.", "result": result})
    except Exception as exc:
        record(f"ORDER ERROR {coin} {side}: {exc}")
        return jsonify({"ok": False, "msg": str(exc)}), 400


@app.route("/api/data")
def api_data():
    coin = request.args.get("coin", "BTC").upper()
    interval = request.args.get("interval", "1m")
    if coin not in COINS:
        coin = "BTC"

    price, change = 0.0, 0.0
    candles = []
    errors = []

    try:
        price, change = price_cached(coin, 2.0, 300.0)
    except Exception as exc:
        errors.append(f"Price: {exc}")

    try:
        candles = live_candles(coin, interval, price, 300.0)
        if candles and price == 0:
            price = float(candles[-1]["close"])
    except Exception as exc:
        errors.append(f"Candles: {exc}")

    wallet = {"available": 0.0, "blocked": 0.0, "total": 0.0}
    try:
        wallet = cached_call("wallet", 10.0, wallet_balances, 600.0)
    except Exception as exc:
        errors.append(f"Wallet: {exc}")

    usdt_inr, fx_source = 0.0, "unavailable"
    try:
        usdt_inr, fx_source = cached_call("fx", 60.0, get_usdt_inr_rate, 3600.0)
    except Exception as exc:
        errors.append(f"FX: {exc}")

    pos = None
    try:
        pos = cached_call("pos:" + coin, 3.0, lambda: get_position(coin), 60.0)
    except Exception as exc:
        errors.append(f"Position: {exc}")

    pos_msg, trail_msg, pos_obj, entry, live_pct, live_gross, live_pnl = (
        "No Position",
        "Trailing / Candle Target: -",
        None,
        0.0,
        0.0,
        0.0,
        0.0,
    )
    if pos:
        side = str(pos.get("position_side", "?")).upper()
        entry = float(D(pos.get("avg_entry_price", 0)))
        live_pnl = float(D(pos.get("unrealised_pnl", 0)))
        margin = float(D(pos.get("position_margin", 0)))
        live_pct = (live_pnl / margin * 100) if margin else 0.0
        live_gross = live_pnl
        meta = STATE.get("pos_meta") or {}
        c_pct = STATE["settings"]["close_pct"] / 100.0
        if side == "LONG":
            c_tgt = meta.get("candle_high", entry) * (1.0 - c_pct)
            trail_msg = f"Peak: {px(meta.get('peak', entry))} | Candle Target (High-{STATE['settings']['close_pct']}%): {px(c_tgt)}"
        else:
            c_tgt = meta.get("candle_low", entry) * (1.0 + c_pct)
            trail_msg = f"Trough: {px(meta.get('trough', entry))} | Candle Target (Low+{STATE['settings']['close_pct']}%): {px(c_tgt)}"
        try:
            liq_txt = px(float(D(pos.get("liquidation_price", 0))))
        except Exception:
            liq_txt = str(pos.get("liquidation_price"))
        pos_msg = f"Open: {coin} {side} @ {px(entry)} | Size {pos.get('position_size')} | Lev {pos.get('leverage')}x | Liq {liq_txt}"
        pos_obj = {"side": side, "coin": coin}

    if not pos and STATE["settings"]["auto"]:
        dg = STATE.get("auto_diag")
        if dg and dg.get("coin") == coin and time.time() - dg.get("t", 0) < 15:
            trail_msg = dg["text"]
    if STATE["settings"]["auto"] and LIVE_TRADING and AUTO_TRADING_ALLOWED and bot_status_text() != "running":
        errors.append("Auto ke liye background bot band hai: " + bot_status_text())
    pos_sig = "LONG 🟢" if change >= 0 else "SHORT 🔴"
    if any("HTTP 401" in e for e in errors):
        errors.append("➡️ 401: CoinSwitch ne access nahi diya. /api/diag kholkar dekhein kaun sa endpoint reject kar raha hai")
    err_text = " | ".join(errors) if errors else STATE.get("last_error")

    now_t = time.time()
    bot_running = bool(BG_THREAD is not None and BG_THREAD.is_alive())
    stale_age = None
    for k in ("price:" + coin, "candles:" + coin + ":" + interval, "pos:" + coin, "wallet"):
        if k in _CACHE and now_t - STALE.get(k, 0.0) < 15.0:
            stale_age = max(stale_age or 0, int(now_t - _CACHE[k][0]))
    hb_info = {
        "running": bot_running,
        "active": bool(STATE["settings"]["auto"] and LIVE_TRADING and AUTO_TRADING_ALLOWED),
        "loop_age": int(now_t - HB["loop"]) if HB["loop"] else None,
        "ok_age": int(now_t - HB["ok"]) if HB["ok"] else None,
        "errors_today": HB["err"] if HB["err_day"] == now_ist("%Y-%m-%d") else 0,
        "last_error": HB["last_err"],
        "last_error_age": int(now_t - HB["last_err_t"]) if HB["last_err_t"] else None,
        "in_error": HB["in_error"],
        "stale_age": stale_age,
    }

    live_range = {"min_pct": STATE["settings"]["min_range_pct"]}

    def _rng(cs, step):
        lc = cs[-1]
        lo, hi = float(lc["low"]), float(lc["high"])
        return {"high": hi, "low": lo, "pct": ((hi - lo) / lo * 100.0) if lo > 0 else 0.0,
                "secs_left": int(step - (time.time() % step))}

    try:
        if candles:
            live_range["tf"] = dict(_rng(candles, INTERVAL_SECS.get(interval, 60)), interval=interval)
        c1 = candles if interval == "1m" else live_candles(coin, "1m", price, 300.0)
        if c1:
            live_range["m1"] = _rng(c1, 60)
    except Exception:
        pass

    return jsonify({
        "hb": hb_info,
        "live_range": live_range,
        "price_usdt": price,
        "change": change,
        "position": pos_sig,
        "candles": candles,
        "history": STATE["history"][:60],
        "balance": wallet["available"],
        "locked": wallet["blocked"],
        "total": wallet["total"],
        "pos_msg": pos_msg,
        "trail_msg": trail_msg,
        "live_pnl": round(live_pnl, 6),
        "live_gross": round(live_gross, 6),
        "live_pct": round(live_pct, 3),
        "pos_obj": pos_obj,
        "entry_usdt": entry,
        "usdt_inr": usdt_inr,
        "fx_source": fx_source,
        "balance_inr": round(wallet["available"] * usdt_inr, 2) if usdt_inr else None,
        "locked_inr": round(wallet["blocked"] * usdt_inr, 2) if usdt_inr else None,
        "total_inr": round(wallet["total"] * usdt_inr, 2) if usdt_inr else None,
        "live_pnl_inr": round(live_pnl * usdt_inr, 2) if usdt_inr else None,
        "live_enabled": LIVE_TRADING,
        "auto_allowed": AUTO_TRADING_ALLOWED,
        "error": err_text,
    })


ensure_worker()
print("[live-bot] background worker:", bot_status_text(), flush=True)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 10000)), debug=False)

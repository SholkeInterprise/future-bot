# CoinSwitch Futures — Body-to-Body Chain Bot (LIVE)

CoinSwitch PRO Futures (EXCHANGE_2) par chalne wala auto-trading bot + Flask dashboard.
Strategy: **Body-to-Body 2-Candle Chain** (dono side) + **Completed Reversal Candle % Break** exit.

> ⚠️ **REAL MONEY.** Ye financial advice nahi hai. Paper results live me repeat hone ki guarantee nahi.
> Sirf utna daalein jitna khone ka afsos na ho. Pehle DRY-RUN, phir bahut chhota size.

## Files
| File | Kaam |
|---|---|
| `bot_live1.py` | Poora bot + dashboard (Flask app: `bot_live1:app`) |
| `requirements.txt` | Python dependencies |
| `render.yaml` | Render.com deploy blueprint |
| `.env.example` | Saare environment variables ka template |
| `tests/test_live_mock.py` | Fake exchange par live flows ka test (koi real call nahi) |
| `.github/workflows/test.yml` | GitHub Actions: push par test chalata hai |

## Strategy (short)
- **Entry:** 2 same-colour closed candles, `C2 open ≈ C1 close` aur live `C3 open ≈ C2 close` (tolerance `BODY_TOL_PCT`). BULL chain → LONG, BEAR chain → SHORT.
- **SL / Net TP:** entry ke turant baad exchange par `STOP_MARKET` aur `TAKE_PROFIT_MARKET` (reduce-only) lagte hain.
- **Exit:** completed reversal candle ke baad pichli candle ke high/low ko `REV_BREAK_PCT` se todne par bot SL/TP cancel karke MARKET reduce-only close karta hai.
- **Stale feed guard:** klines peeche hon toh entry skip.

## Safety design
- **Default DRY-RUN.** Real orders tabhi jayenge jab `LIVE_ORDERS=1` **aur** `LIVE_CONFIRM=I_ACCEPT_REAL_MONEY_RISK`.
- Restart ke baad **AUTO hamesha OFF**.
- Exchange source of truth hai (startup par resync, har ~8s sync).
- Risk limits: `MAX_MARGIN_USDT`, `MAX_DAILY_LOSS_USDT`, `MAX_CONSEC_LOSSES`, `MAX_TRADES_PER_DAY`, cooldown.
- 3 baar order fail → auto halt. Close fail → SL/TP dobara lagte hain + halt.
- Kill switch: `POST /api/kill?close=1` (auto band + positions close).
- **`--workers 1` zaroori hai.** Zyada workers = bot ki multiple copies = duplicate real orders.

## Local chalana
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # keys bharein
set -a && source .env && set +a
python bot_live1.py          # http://localhost:10000  (user/pass = DASHBOARD_USER / DASHBOARD_PASSWORD)
python tests/test_live_mock.py
```

## Render par deploy
1. Repo GitHub par push karein (`.env` commit **na** karein).
2. Render → **New → Blueprint** → repo select (`render.yaml` apne aap padh leta hai).
3. Environment me `COINSWITCH_API_KEY`, `COINSWITCH_SECRET_KEY`, `DASHBOARD_PASSWORD` daalein.
4. Deploy ke baad dashboard kholein; banner **🧪 DRY-RUN** dikhna chahiye.
5. Free plan 15 min idle par sleep hota hai (bot band) — live ke liye paid plan rakhein. Exchange par lagi SL/TP orders bot band hone par bhi active rehti hain.

## Live jaane ka checklist
1. DRY-RUN me 1–2 ghante: wallet balance asli dikhe, logs me `WOULD OPEN` sahi aayein.
2. `MAX_MARGIN_USDT=5`, kam leverage; `LIVE_ORDERS=1` + `LIVE_CONFIRM=I_ACCEPT_REAL_MONEY_RISK` set karein.
3. Dashboard se **manual** LONG/SHORT lagayein → CoinSwitch app me SL aur TP orders dikhne chahiye → Close button se band karein.
4. Tabhi AUTO ON karein, shuru me nazar rakhein.

## Dhyan rakhein
- 20x par round-trip fee (0.06% × 2) ≈ margin ka 2.4%. Slippage alag.
- CoinSwitch rate limits (order/positions/wallet 20 per 60s) — bot ka apna limiter hai.
- SL/TP ka trigger last price par hai ya mark price par, CoinSwitch doc me saaf nahi; app me check karein.
- API key me sirf zaroori permissions rakhein, withdrawal nahi.

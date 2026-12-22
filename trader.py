"""Live/paper trader: same pick rule as bot.py (fast_side — side favoured by both
the market and the price model), but enters ~7 minutes before settlement — the
band a 24h backtest of settled markets found profitable (78.9% win at ~76c avg
cost, ~+2.6c/contract before fees) — and places real orders on Kalshi.

Modes:
  --paper   prod market data, simulated fills at the ask, PnL tracked on settle.
            The honest test: does the strategy make money?
  --demo    Kalshi demo env end-to-end (fake money, real plumbing: auth+orders).
  --live    prod API, REAL MONEY. Requires --live AND PAPER=false in .env.

Each trade is also posted to Discord when DISCORD_WEBHOOK_URL is set —
the picks channel gets the same picks the bot actually bought.

Config (.env / env vars):
  KALSHI_API_KEY_ID / KALSHI_PRIVATE_KEY_PATH    live credentials
  KALSHI_DEMO_KEY_ID / KALSHI_DEMO_KEY_PATH      demo credentials
  ORDER_USDT=10        dollars per trade
  MAX_TRADES_PER_WINDOW=3
  MAX_DAILY_SPEND=100  dollars of new entries per UTC day, all modes
  ENTRY_MIN_LEFT=7     minutes before settlement to evaluate entries (+/-1)
  DISCORD_WEBHOOK_URL  optional — post each trade as a pick

Run:  python trader.py --paper          # watch it work with fake fills
      python trader.py --demo           # fake money on Kalshi's demo site
      python trader.py --live           # real orders (PAPER=false in .env too)
"""
import argparse
import base64
import json
import logging
import os
import sys
import time
import uuid
from datetime import datetime, timezone

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from dotenv import load_dotenv

import bot  # pick rule + Discord posting + state helpers

load_dotenv()
log = logging.getLogger("trader")
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s %(message)s",
                    handlers=[logging.StreamHandler(),
                              logging.FileHandler("trader.log", encoding="utf-8")])

env = bot.env
DEMO_BASE = "https://demo-api.kalshi.co"
PROD_BASE = "https://api.elections.kalshi.com"

ORDER_USDT = float(env("ORDER_USDT", "10"))
MAX_TRADES_PER_WINDOW = int(env("MAX_TRADES_PER_WINDOW", "3"))
MAX_DAILY_SPEND = float(env("MAX_DAILY_SPEND", "100"))
ENTRY_MIN_LEFT = float(env("ENTRY_MIN_LEFT", "7"))          # minutes before settle
ENTRY_BAND = float(env("ENTRY_BAND", "1.0"))                # evaluate +-1 min
MIN_COST = float(env("MIN_COST", "0.62"))                   # skip entries outside the
MAX_COST = float(env("MAX_COST", "0.86"))                   # profitable cost band
STATE_FILE = env("TRADER_STATE_FILE", "trader-state.json")
LOCK_FILE = env("TRADER_LOCK_FILE", "trader.lock")
POLL_SECONDS = int(env("TRADER_POLL_SECONDS", "20"))


def _acquire_lock():
    """OS-level file lock so only one trader instance can run at a time."""
    fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd

# crypto 15-min series only — the backtest covered these; commodities need a
# different settlement-feed sanity check before trading
TRADE_CATEGORIES = ("Crypto",)


# ---------- Kalshi authenticated client (RSA-PSS / Ed25519, same scheme as v7) ----------

class KalshiClient:
    def __init__(self, base: str, key_id: str, key_file: str):
        self.base = base
        self.key_id = key_id
        with open(key_file, "rb") as fh:
            self.private_key = serialization.load_pem_private_key(fh.read(), password=None)

    def _sign(self, method: str, path: str) -> dict:
        ts = str(int(time.time() * 1000))
        msg = ts + method + path.split("?")[0]
        if isinstance(self.private_key, Ed25519PrivateKey):
            sig = self.private_key.sign(msg.encode())
        else:
            sig = self.private_key.sign(
                msg.encode(), padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                          salt_length=padding.PSS.DIGEST_LENGTH),
                hashes.SHA256())
        return {"Content-Type": "application/json",
                "KALSHI-ACCESS-KEY": self.key_id,
                "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}

    def request(self, method: str, path: str, body: dict = None,
                params: dict = None, retries: int = 4) -> dict:
        delay = 1.5
        for attempt in range(retries):
            try:
                r = HTTP.request(method, self.base + path,
                                 headers=self._sign(method, path),
                                 params=params, json=body, timeout=15)
                if r.status_code == 429 or r.status_code >= 500:
                    time.sleep(delay)
                    delay *= 2
                    continue
                if r.status_code >= 400:
                    raise RuntimeError(f"{r.status_code} {path}: {r.text[:200]}")
                return r.json()
            except RuntimeError:
                raise
            except requests.RequestException:
                if attempt + 1 >= retries:
                    raise
                time.sleep(delay)
                delay *= 2
        raise RuntimeError(f"{method} {path} failed after {retries} tries")

    def get(self, path, params=None):
        return self.request("GET", path, params=params)

    def post(self, path, body):
        return self.request("POST", path, body=body)

    def balance(self) -> float:
        """Shard-2 (15-min markets) balance in dollars when the breakdown is present."""
        data = self.get("/trade-api/v2/portfolio/balance")
        for part in data.get("balance_breakdown", []):
            if part.get("exchange_index") == 2:
                return float(part.get("balance", 0))
        return float(data.get("balance", 0)) / 100.0

    def buy(self, ticker: str, side: str, contracts: int, cost: float) -> dict:
        """Take the ask: v2 has no market orders — aggressive limit fills immediately.

        Everything is quoted in YES terms: buying NO is an ask-side order at
        the YES-equivalent price (1 - no_ask)."""
        price = cost if side == "yes" else 1 - cost
        v2_side = "bid" if side == "yes" else "ask"
        body = {"ticker": ticker, "side": v2_side,
                "count": f"{contracts:.2f}", "price": f"{price:.4f}",
                "time_in_force": "good_till_canceled",
                "self_trade_prevention_type": "taker_at_cross",
                "client_order_id": str(uuid.uuid4())}
        raw = self.post("/trade-api/v2/portfolio/events/orders", body)
        fill = float(raw.get("fill_count") or 0)
        remaining = float(raw.get("remaining_count") or 0)
        return {"order_id": raw.get("order_id", ""), "fill_count": fill,
                "status": "executed" if remaining <= 0 else "resting"}


HTTP = requests.Session()
HTTP.headers["User-Agent"] = "Mozilla/5.0 (kalshi-picks-trader)"
bot.HTTP = HTTP  # share the session


# ---------- state ----------

def load_state():
    try:
        with open(STATE_FILE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"open": [], "record": {}, "traded": {}, "spent": {}}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, STATE_FILE)


def daily_spent(state) -> float:
    today = time.strftime("%Y-%m-%d", time.gmtime())
    return float(state.get("spent", {}).get(today, 0))


def add_spend(state, usd):
    today = time.strftime("%Y-%m-%d", time.gmtime())
    spent = state.setdefault("spent", {})
    spent[today] = spent.get(today, 0) + usd
    for d in list(spent):
        if d != today:
            del spent[d]


# ---------- market scan + trade ----------

def open_fast_markets():
    """Currently open 15-min crypto markets (public data — always prod prices)."""
    out = []
    now = time.time()
    for cat in TRADE_CATEGORIES:
        for s in bot.get_json(f"{bot.KALSHI}/series", {"category": cat})["series"]:
            if s.get("frequency") != "fifteen_min":
                continue
            data = bot.get_json(f"{bot.KALSHI}/markets",
                                {"series_ticker": s["ticker"], "status": "open", "limit": 20})
            time.sleep(0.1)
            for m in data.get("markets", []):
                c = bot.fast_candidate(m, s["ticker"], bot.fast_label(s["title"]),
                                       cat, 0, now)
                if c:
                    out.append(c)
    return out


def to_pick(c, side, cost, chance):
    """Shape a traded candidate into the dict bot.describe/post_discord expect."""
    rel = "at or above" if side == "yes" else "below"
    return {**c, "side": side, "price": cost, "fair": chance,
            "edge": chance - cost, "confidence": "medium",
            "headline": f"{c['asset']} finishes {rel} ${c['target']:,.6g}",
            "win_condition": f"{c['asset']}'s price at the end of this 15-minute "
                             f"window is {rel} ${c['target']:,.6g}.",
            "why": f"{c['asset']} is {abs(c['pct_vs_target']):.2f}% "
                   f"{'above' if c['pct_vs_target'] >= 0 else 'below'} the target "
                   f"with ~{c['minutes_left']:.0f} min left.",
            "risk": "A sharp last-minute move could flip it."}


def post_text(msg):
    wh = env("DISCORD_WEBHOOK_URL")
    if not wh:
        return
    try:
        HTTP.post(wh, json={"content": msg[:1900],
                            "allowed_mentions": {"parse": []}}, timeout=15)
    except Exception as e:
        log.warning("discord settle post failed: %s", e)


def grade(state, mode=""):
    """Settle open trades against Kalshi results; update record + PnL."""
    record, still_open = state.setdefault("record", {}), []
    for p in state.get("open", []):
        try:
            m = bot.get_json(f"{bot.KALSHI}/markets/{p['ticker']}")["market"]
        except Exception as e:
            log.warning("couldn't check %s: %s", p["ticker"], e)
            still_open.append(p)
            continue
        if m.get("result") in ("yes", "no"):
            win = m["result"] == p["side"]
            wl = record.setdefault("trades", [0, 0])
            wl[0 if win else 1] += 1
            pnl = (1 - p["cost"]) * p["count"] if win else -p["cost"] * p["count"]
            record["paper_pnl"] = round(record.get("paper_pnl", 0) + pnl, 4)
            log.info("SETTLED %s %s -> %s (%+.2f usd)", p["side"].upper(),
                     p["ticker"], "WIN" if win else "LOSS", pnl)
            post_text(f"**{p['side'].upper()} "
                      f"{p['ticker'].split('-')[0].removeprefix('KX').removesuffix('15M')}** "
                      f"{'WON' if win else 'LOST'} {pnl:+.2f} usd "
                      f"— {mode} record {wl[0]}-{wl[1]}, pnl {record['paper_pnl']:+.2f}")
        elif m.get("status") not in ("finalized", "settled") and \
                time.time() - p["ts"] < 3 * 86400:
            still_open.append(p)
        time.sleep(0.1)
    state["open"] = still_open


def tick(args, client, state):
    """One scan: grade settled trades, then enter qualifying markets in the band."""
    grade(state, "paper" if args.paper else "live")
    now = time.time()
    win_start = now - now % bot.WINDOW_S
    window_key = str(int(win_start))
    trades_this_window = sum(1 for v in state["traded"].values() if v == window_key)

    for c in open_fast_markets():
        if not (ENTRY_MIN_LEFT - ENTRY_BAND <= c["minutes_left"] <= ENTRY_MIN_LEFT + ENTRY_BAND):
            continue
        if state["traded"].get(c["ticker"]) == window_key or c["ticker"] in state["traded"]:
            continue
        q = bot.fast_side(c)
        if not q:
            continue
        side, chance, cost = q
        if not (MIN_COST <= cost <= MAX_COST):
            continue
        if trades_this_window >= MAX_TRADES_PER_WINDOW:
            log.info("window cap reached (%d)", MAX_TRADES_PER_WINDOW)
            break
        if daily_spent(state) + ORDER_USDT > MAX_DAILY_SPEND:
            log.info("daily spend cap reached ($%.0f)", MAX_DAILY_SPEND)
            break

        count = max(1, int(ORDER_USDT / cost))
        if args.paper:
            order = {"order_id": f"PAPER-{uuid.uuid4().hex[:10]}",
                     "status": "executed", "fill_count": count}
            log.info("[PAPER] %s x%d %s @%.0fc (model %.0f%%)",
                     side.upper(), count, c["ticker"], cost * 100, chance * 100)
        else:
            try:
                order = client.buy(c["ticker"], side, count, cost)
            except Exception as e:
                log.warning("order failed %s: %s", c["ticker"], e)
                state["traded"][c["ticker"]] = window_key
                if "insufficient_balance" in str(e):
                    break
                continue
            log.info("FILLED %s x%d %s: %s", side.upper(), order["fill_count"],
                     c["ticker"], order["status"])
        if order.get("fill_count", 0) <= 0:
            continue

        state["traded"][c["ticker"]] = window_key
        state["open"].append({"ticker": c["ticker"], "side": side, "cost": cost,
                              "count": order["fill_count"], "ts": now})
        trades_this_window += 1
        add_spend(state, ORDER_USDT)
        save_state(state)

        if env("DISCORD_WEBHOOK_URL"):
            try:
                bot.post_discord(env("DISCORD_WEBHOOK_URL"),
                                 [to_pick(c, side, cost, chance)],
                                 "", "live trader" if not args.paper else "paper trader",
                                 False, {"15-min": state.get("record", {}).get("trades", [0, 0])})
            except Exception as e:
                log.warning("discord post failed: %s", e)

    save_state(state)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--paper", action="store_true", help="simulated fills (default)")
    mode.add_argument("--demo", action="store_true", help="Kalshi demo env, real plumbing")
    mode.add_argument("--live", action="store_true", help="REAL MONEY on prod")
    ap.add_argument("--once", action="store_true", help="single scan then exit")
    args = ap.parse_args()
    args.paper = not (args.demo or args.live)
    global STATE_FILE
    if not env("TRADER_STATE_FILE"):
        STATE_FILE = f"trader-{'live' if args.live else 'demo' if args.demo else 'paper'}-state.json"
    if _acquire_lock() is None:
        sys.exit(f"another trader instance is already running (lock: {LOCK_FILE})")

    if args.live and env("PAPER", "true").lower() != "false":
        sys.exit("refusing --live while PAPER!=false in .env (set PAPER=false when ready)")

    client = None
    if not args.paper:
        if args.demo:
            key_id = env("KALSHI_DEMO_KEY_ID")
            key_file = env("KALSHI_DEMO_KEY_PATH")
        else:
            key_id = env("KALSHI_API_KEY_ID")
            key_file = env("KALSHI_PRIVATE_KEY_PATH")
        if not key_id or not key_file or not os.path.exists(key_file):
            sys.exit("missing Kalshi credentials for this mode (check .env)")
        client = KalshiClient(DEMO_BASE if args.demo else PROD_BASE, key_id, key_file)
        log.info("%s balance: $%.2f", "DEMO" if args.demo else "LIVE", client.balance())

    state = load_state()
    log.info("trader starting: mode=%s order=$%.0f entry~%.0fm-left max/day=$%.0f",
             "paper" if args.paper else ("demo" if args.demo else "LIVE"),
             ORDER_USDT, ENTRY_MIN_LEFT, MAX_DAILY_SPEND)
    while True:
        try:
            tick(args, client, state)
        except Exception as e:
            log.error("tick failed: %s", e)
        if args.once:
            break
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()

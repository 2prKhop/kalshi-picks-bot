"""Backtest the picks bot's fast_side rule on settled Kalshi 15-min crypto markets.

Replays each settled market at pick time (~4 min into its 15-min window):
  - underlying price + 1-min vol from KuCoin 1m candles
  - contract cost from Kalshi market candlesticks (yes_ask / 1 - yes_bid close)
  - stat_prob from the same no-drift random-walk formula bot.py uses
A "pick" qualifies when fast_side() returns a side; win = market result matches.

Caveats: KuCoin prices approximate Kalshi's settlement feed, costs are 1-min
candle closes rather than the live book, and the live bot re-validates right
before posting. Directionally representative, not exact.

Usage: python backtest.py [--hours 24] [--min-edge 0.05]
"""
import argparse
import math
import sys
import time
from datetime import datetime, timezone

import requests

import bot  # reuse env() and fast_side()'s rule constants

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
KUCOIN = "https://api.kucoin.com/api/v1/market/candles"
WINDOW_S = 15 * 60
PICK_MIN_INTO_WINDOW = 4.0          # bot posts ~4 min in

SERIES_TO_KUCOIN = {
    "KXBTC15M": "BTC-USDT", "KXETH15M": "ETH-USDT", "KXSOL15M": "SOL-USDT",
    "KXBNB15M": "BNB-USDT", "KXTON15M": "TON-USDT", "KXDOGE15M": "DOGE-USDT",
    "KXXRP15M": "XRP-USDT", "KXNEAR15M": "NEAR-USDT", "KXHYPE15M": "HYPE-USDT",
    "KXADA15M": "ADA-USDT", "KXZEC15M": "ZEC-USDT", "KXBCH15M": "BCH-USDT",
}

HTTP = requests.Session()
HTTP.headers["User-Agent"] = "Mozilla/5.0 (kalshi-picks-backtest)"


def get_json(url, params=None, retries=5):
    for attempt in range(retries):
        r = HTTP.get(url, params=params, timeout=30)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(1.5 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()


def settled_markets(series, min_close_ts):
    out, cursor = [], None
    while True:
        params = {"series_ticker": series, "status": "settled", "limit": 1000,
                  "min_close_ts": min_close_ts}
        if cursor:
            params["cursor"] = cursor
        d = get_json(f"{KALSHI}/markets", params)
        out += d.get("markets", [])
        cursor = d.get("cursor")
        if not cursor:
            return out


def kucoin_1m(symbol, start_s, end_s):
    """{minute_epoch: close} for the range."""
    out = {}
    cursor = start_s
    while cursor < end_s:
        d = get_json(KUCOIN, {"symbol": symbol, "type": "1min",
                              "startAt": cursor, "endAt": min(cursor + 1500 * 60, end_s)})
        rows = d.get("data") or []
        if not rows:
            break
        for r in rows:  # [time, open, close, high, low, vol, turnover]
            out[int(r[0])] = float(r[2])
        newest = max(int(r[0]) for r in rows)
        if newest <= cursor:
            break
        cursor = newest + 60
        time.sleep(0.3)
    return out


def contract_quotes(series, ticker, pick_ts):
    """(yes_ask, yes_bid) close at the pick minute, or (None, None)."""
    q = window_quotes(series, ticker, pick_ts - 60, pick_ts + 60).get(
        pick_ts - pick_ts % 60)
    return q if q else (None, None)


def window_quotes(series, ticker, start_ts, end_ts):
    """{minute_epoch: (yes_ask, yes_bid)} closes across the range."""
    d = get_json(f"{KALSHI}/series/{series}/markets/{ticker}/candlesticks",
                 {"start_ts": start_ts, "end_ts": end_ts, "period_interval": 1})
    out = {}
    close = lambda o: float(o["close_dollars"]) if o.get("close_dollars") else None
    for c in d.get("candlesticks", []):
        ya = close(c.get("yes_ask") or {})
        yb = close(c.get("yes_bid") or {})
        if ya is not None and yb is not None:
            out[c["end_period_ts"] - c["end_period_ts"] % 60] = (ya, yb)
    return out


def fast_side_eval(chance_yes, yes_ask, yes_bid, min_edge):
    """bot.py's fast_side rule with an adjustable edge floor."""
    if chance_yes is None:
        return None
    no_ask = 1 - yes_bid if yes_bid else None
    for side, chance, cost in (("yes", chance_yes, yes_ask), ("no", 1 - chance_yes, no_ask)):
        if (cost and chance >= bot.FAST_LO and bot.FAST_LO <= cost <= bot.FAST_HI
                and chance - cost >= min_edge):
            return side, chance, cost
    return None


def collect_rows(hours, pick_offsets=(PICK_MIN_INTO_WINDOW,)):
    """Replay settled markets; evaluate the rule at each minute-offset into the window.

    Returns rows with "offset" = minutes into the 15-min window the pick was made.
    """
    now = time.time()
    min_close = int(now - hours * 3600)
    rows = []
    for series, ksym in SERIES_TO_KUCOIN.items():
        try:
            markets = [m for m in settled_markets(series, min_close)
                       if m.get("result") in ("yes", "no") and m.get("floor_strike")]
        except Exception as e:
            print(f"{series}: market fetch failed: {e}", file=sys.stderr)
            continue
        if not markets:
            continue
        t0 = min(datetime.fromisoformat(m["close_time"].replace("Z", "+00:00")).timestamp()
                 for m in markets)
        try:
            px = kucoin_1m(ksym, int(t0 - WINDOW_S - 70 * 60), int(now))
        except Exception as e:
            print(f"{series}: kucoin fetch failed: {e}", file=sys.stderr)
            continue
        n_markets = len(markets)
        for m in markets:
            close_ts = datetime.fromisoformat(
                m["close_time"].replace("Z", "+00:00")).timestamp()
            win_start = close_ts - WINDOW_S
            try:
                quotes = window_quotes(series, m["ticker"],
                                       int(win_start - 60), int(close_ts + 60))
            except Exception:
                quotes = {}
            if not quotes:
                continue
            for off in pick_offsets:
                pick_ts = int(win_start + off * 60)
                minutes_left = (close_ts - pick_ts) / 60
                minute = pick_ts - pick_ts % 60
                hist = [v for k, v in sorted(px.items()) if k <= minute]
                if len(hist) < 10:
                    continue
                price = hist[-1]
                rets = [math.log(b / a) for a, b in zip(hist[-61:], hist[-61:][1:]) if a and b]
                if len(rets) < 5:
                    continue
                vol_1m = math.sqrt(sum(r * r for r in rets) / len(rets))
                # nearest quote within 2 minutes of the pick time
                q = min(quotes.items(), key=lambda kv: abs(kv[0] - minute))
                if abs(q[0] - minute) > 120:
                    continue
                ya, yb = q[1]
                sp = bot.up_prob(price, float(m["floor_strike"]), minutes_left, vol_1m)
                if sp is None:
                    continue
                no_ask = 1 - yb
                for side, chance, cost in (("yes", sp, ya), ("no", 1 - sp, no_ask)):
                    if chance >= bot.FAST_LO and bot.FAST_LO <= cost <= bot.FAST_HI:
                        rows.append({"series": series, "ticker": m["ticker"],
                                     "offset": off, "side": side, "chance": chance,
                                     "cost": cost, "edge": chance - cost,
                                     "win": m["result"] == side})
                        break
            time.sleep(0.05)
        print(f"{series}: {n_markets} settled", file=sys.stderr)
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--min-edge", type=float, default=None,
                    help="report only this cutoff (default: table of cutoffs)")
    ap.add_argument("--sweep-timing", action="store_true",
                    help="evaluate picks at several minutes-into-window offsets")
    args = ap.parse_args()

    offsets = (4, 8, 11, 12.5) if args.sweep_timing else (PICK_MIN_INTO_WINDOW,)
    rows = collect_rows(args.hours, offsets)
    if not rows:
        print("no data")
        return
    print(f"{len(rows)} qualifying sides from {args.hours:.0f}h of settled markets\n")

    def report(rs, label):
        wins = sum(1 for r in rs if r["win"])
        pnl = sum((1 - r["cost"]) if r["win"] else -r["cost"] for r in rs)
        print(f"{label:<14} {len(rs):>4} picks {wins:>4} wins "
              f"{wins/len(rs)*100:5.1f}%  pnl ${pnl:+7.2f}  "
              f"avg cost {sum(r['cost'] for r in rs)/len(rs)*100:.0f}c")

    if args.sweep_timing:
        for off in offsets:
            rs = [r for r in rows if r["offset"] == off]
            if rs:
                report(rs, f"{off}min in ({15-off:.0f}m left)")
        print("\nper-series (all offsets):")
        by = {}
        for r in rows:
            by.setdefault(r["series"], []).append(r)
        for s, rs in sorted(by.items(), key=lambda kv: -len(kv[1])):
            report(rs, f"  {s}")
    elif args.min_edge is not None:
        rs = [r for r in rows if r["edge"] >= args.min_edge]
        report(rs, f"edge>={args.min_edge}")
    else:
        for cut in (0.0, 0.02, 0.04, 0.05, 0.06, 0.08, 0.10, 0.15):
            rs = [r for r in rows if r["edge"] >= cut]
            if rs:
                report(rs, f"edge>={cut:.2f}")
        print("\nper-series (all qualifying):")
        by = {}
        for r in rows:
            by.setdefault(r["series"], []).append(r)
        for s, rs in sorted(by.items(), key=lambda kv: -len(kv[1])):
            report(rs, f"  {s}")


if __name__ == "__main__":
    main()

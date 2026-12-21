"""Kalshi AI picks bot: scans crypto, commodities & sports markets, asks an LLM for picks, posts them to Discord."""
import argparse
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone

import requests

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"

# series ticker -> (asset label, Yahoo Finance symbol, Yahoo price tracks the settlement source closely)
# Commodity series settle on Pyth/ICE prices that can sit far from Yahoo futures quotes, so for those the
# price level is taken from the Kalshi strike ladder itself and Yahoo only supplies volatility and trend.
SERIES = {
    "KXBTCD": ("Bitcoin", "BTC-USD", True),
    "KXETHD": ("Ethereum", "ETH-USD", True),
    "KXSOLD": ("Solana", "SOL-USD", True),
    "KXXRPD": ("XRP", "XRP-USD", True),
    "KXDOGED": ("Dogecoin", "DOGE-USD", True),
    "KXGOLDD": ("Gold", "GC=F", False),
    "KXSILVERD": ("Silver", "SI=F", False),
    "KXWTI": ("WTI crude oil", "CL=F", False),
    "KXBRENTD": ("Brent crude oil", "BZ=F", False),
    "KXNATGASD": ("Natural gas", "NG=F", False),
    "KXCOPPERD": ("Copper", "HG=F", False),
}

STATE_FILE = os.environ.get("STATE_FILE") or "state.json"

HTTP = requests.Session()
HTTP.headers["User-Agent"] = "Mozilla/5.0 (kalshi-picks-bot)"


def env(name, default=None):
    v = os.environ.get(name)
    return v if v not in (None, "") else default


def get_json(url, params=None, retries=5):
    for attempt in range(retries):
        r = HTTP.get(url, params=params, timeout=30)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(1.5 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()


def hours_until(iso, now):
    return (datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() - now) / 3600


def load_state():
    try:
        with open(STATE_FILE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(state, posted, keep_h=72):
    now = time.time()
    seen = {t: ts for t, ts in state.get("posted", {}).items() if now - ts < keep_h * 3600}
    seen.update({p["ticker"]: now for p in posted})
    with open(STATE_FILE, "w") as fh:
        json.dump({"posted": seen}, fh)


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def implied_median(markets):
    """Strike where the 'above' ladder crosses 50% YES — the market's own estimate of the settlement price."""
    pts = sorted((m["floor_strike"], (f(m.get("yes_bid_dollars")) + f(m.get("yes_ask_dollars"))) / 2)
                 for m in markets if m.get("strike_type") == "greater" and m.get("floor_strike"))
    for (k1, p1), (k2, p2) in zip(pts, pts[1:]):
        if p1 >= 0.5 >= p2 and p1 != p2:
            return round(k1 + (p1 - 0.5) / (p1 - p2) * (k2 - k1), 6)
    return None


def fetch_candidates(series, horizon_h, min_volume, per_event, exclude=()):
    now = time.time()
    out = []
    for s in series:
        data = get_json(f"{KALSHI}/markets", {"series_ticker": s, "status": "open", "limit": 1000})
        time.sleep(0.25)
        markets = []
        for m in data.get("markets", []):
            close = datetime.fromisoformat(m["close_time"].replace("Z", "+00:00")).timestamp()
            hours_left = (close - now) / 3600
            yes_bid, yes_ask = f(m.get("yes_bid_dollars")), f(m.get("yes_ask_dollars"))
            if not (0.5 <= hours_left <= horizon_h):
                continue
            if yes_ask <= 0 or yes_ask >= 1 or f(m.get("volume_24h_fp")) < min_volume:
                continue
            if not (0.05 <= (yes_bid + yes_ask) / 2 <= 0.95) or m["ticker"] in exclude:
                continue
            markets.append((close, m, hours_left))
        if not markets:
            continue
        # keep only the soonest-closing event in each series, most liquid strikes first
        soonest = min(c for c, _, _ in markets)
        event = [x for x in markets if x[0] == soonest]
        implied = implied_median([m for _, m, _ in event])
        event.sort(key=lambda x: -f(x[1].get("volume_24h_fp")))
        for _, m, hours_left in event[:per_event]:
            out.append({
                "ticker": m["ticker"],
                "event": m["event_ticker"],
                "series": s,
                "sports": False,
                "asset": SERIES.get(s, (s,))[0],
                "implied_median": implied,
                "title": m.get("title"),
                "outcome": m.get("yes_sub_title") or m.get("subtitle"),
                "hours_to_close": round(hours_left, 1),
                "yes_bid": f(m.get("yes_bid_dollars")),
                "yes_ask": f(m.get("yes_ask_dollars")),
                "no_bid": f(m.get("no_bid_dollars")),
                "no_ask": f(m.get("no_ask_dollars")),
                "last_price": f(m.get("last_price_dollars")),
                "volume_24h": int(f(m.get("volume_24h_fp"))),
                "strike_type": m.get("strike_type"),
                "floor": m.get("floor_strike"),
                "cap": m.get("cap_strike"),
            })
    return out


def fetch_sports(top_series, horizon_h, min_volume, per_event, max_rows, min_hours, exclude=()):
    """Open sports markets resolving within the horizon, across the most-traded Kalshi Sports series."""
    allseries = get_json(f"{KALSHI}/series", {"category": "Sports", "include_volume": "true"})["series"]
    allseries.sort(key=lambda s: -f(s.get("volume_fp")))
    now = time.time()
    events = {}
    for s in allseries[:top_series]:
        data = get_json(f"{KALSHI}/markets", {"series_ticker": s["ticker"], "status": "open", "limit": 1000})
        time.sleep(0.1)
        for m in data.get("markets", []):
            # sports markets stay open ~2 days after the game; expected_expiration_time tracks the game itself
            hours_left = hours_until(m.get("expected_expiration_time") or m["close_time"], now)
            yes_bid, yes_ask = f(m.get("yes_bid_dollars")), f(m.get("yes_ask_dollars"))
            if not (min_hours <= hours_left <= horizon_h) or m["ticker"] in exclude:
                continue
            if yes_ask <= 0 or yes_ask >= 1 or f(m.get("volume_24h_fp")) < min_volume:
                continue
            if not (0.08 <= (yes_bid + yes_ask) / 2 <= 0.92):
                continue
            events.setdefault(m["event_ticker"], []).append({
                "ticker": m["ticker"],
                "event": m["event_ticker"],
                "series": s["ticker"],
                "sports": True,
                "asset": s["title"].strip(),
                "implied_median": None,
                "title": m.get("title"),
                "outcome": m.get("yes_sub_title") or m.get("subtitle"),
                "hours_to_close": round(hours_left, 1),
                "yes_bid": yes_bid,
                "yes_ask": yes_ask,
                "no_bid": f(m.get("no_bid_dollars")),
                "no_ask": f(m.get("no_ask_dollars")),
                "last_price": f(m.get("last_price_dollars")),
                "volume_24h": int(f(m.get("volume_24h_fp"))),
                "strike_type": None, "floor": None, "cap": None,
            })
    # most-traded events first, a couple of markets each, so the prompt stays inside free-tier token limits
    ranked = sorted(events.values(), key=lambda ms: -sum(m["volume_24h"] for m in ms))
    out = []
    for ms in ranked:
        ms.sort(key=lambda m: -m["volume_24h"])
        out += ms[:per_event]
        if len(out) >= max_rows:
            break
    return out[:max_rows]


def fetch_underlyings(series):
    out = {}
    for s in series:
        label, sym, proxy_ok = SERIES.get(s, (s, None, False))
        if not sym or label in out:
            continue
        try:
            j = get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}", {"interval": "1h", "range": "5d"})
            res = j["chart"]["result"][0]
            closes = [c for c in res["indicators"]["quote"][0]["close"] if c is not None]
            price = res["meta"]["regularMarketPrice"]

            def chg(n):
                return round((price / closes[-n] - 1) * 100, 2) if len(closes) >= n else None

            rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a and b]
            mean = sum(rets) / len(rets)
            vol_1h = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
            out[label] = {
                "symbol": sym, "price": price, "tracks_settlement": proxy_ok, "vol_1h_pct": round(vol_1h * 100, 3),
                "chg_1h_pct": chg(2), "chg_24h_pct": chg(25), "chg_5d_pct": chg(len(closes)),
                "high_5d": round(max(closes), 4), "low_5d": round(min(closes), 4),
            }
        except Exception as e:  # underlying data is best-effort context
            print(f"warn: no price for {sym}: {e}", file=sys.stderr)
    return out


# key prefix -> (OpenAI-compatible base URL, default model); "" is the OpenAI fallback
OPENAI_COMPATIBLE = {
    "AIza": ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-flash"),
    "gsk_": ("https://api.groq.com/openai/v1", "openai/gpt-oss-120b"),  # fallback below if daily quota is used up
    "sk-or-": ("https://openrouter.ai/api/v1", "deepseek/deepseek-chat-v3-0324:free"),
    "": ("https://api.openai.com/v1", "gpt-4.1"),
}
FALLBACK_MODEL = {"openai/gpt-oss-120b": "openai/gpt-oss-20b"}

def stat_prob(c, und):
    """Driftless lognormal P(YES) from the underlying's realized hourly volatility."""
    if c.get("sports"):
        return None
    u = und.get(c["asset"])
    if not u or not u.get("vol_1h_pct"):
        return None
    ref = u["price"] if u.get("tracks_settlement") else c.get("implied_median")
    if not ref:
        return None
    sd = u["vol_1h_pct"] / 100 * math.sqrt(max(c["hours_to_close"], 0.05))
    above = lambda k: 0.5 * math.erfc(-math.log(ref / k) / (sd * math.sqrt(2)))  # noqa: E731
    lo, hi, t = c.get("floor"), c.get("cap"), c.get("strike_type")
    if t == "greater" and lo:
        return above(lo)
    if t == "less" and hi:
        return 1 - above(hi)
    if t == "between" and lo and hi:
        return above(lo) - above(hi)
    return None


PROMPT = """You are a disciplined prediction-market analyst. Current UTC time: {now}.

Below are open Kalshi binary markets (prices in dollars per $1 contract; NO price = 1 - YES price) on
crypto, commodities and sports, plus recent prices of the crypto/commodity underlyings.
Rank the {n} best trades where you believe the market price is most wrong, best first, giving a mix of
sports and crypto/commodity picks. For each, choose YES or NO and estimate the true probability of YES.

Crypto/commodities: for assets with tracks_settlement=false the Yahoo price is a futures proxy that may
differ from the settlement source, so use its % changes and volatility, not its level; implied_median is the
price level the Kalshi strike ladder implies. stat_prob_yes is a driftless lognormal estimate from recent
realized volatility (vol_1h_pct); treat it as a baseline and deviate only with a concrete reason.
Sports: the market title says what YES means (game winner, spread, total, player prop...); hours_left is
the time until the game is expected to finish. Use team/player strength, home advantage, schedule and
matchup knowledge, but remember sports prices are sharp and you have no live injury news, so prefer
modest, well-reasoned deviations.

UNDERLYING PRICES:
{underlyings}

MARKETS:
{markets}

Respond with ONLY a JSON object of the form:
{{"picks": [{{"ticker": "...", "side": "yes" or "no", "fair_yes_prob": 0.0-1.0,
  "confidence": "low"|"medium"|"high", "reasoning": "1-2 sentences"}}],
  "summary": "one-sentence market overview"}}"""


def ask_llm(candidates, underlyings, n, attempts=3):
    for i in range(attempts):
        try:
            return _ask_llm(candidates, underlyings, n)
        except (json.JSONDecodeError, KeyError, IndexError) as e:
            print(f"warn: unparseable AI response ({e}); retrying", file=sys.stderr)
            time.sleep(10)
    sys.exit("AI returned unparseable output")


def _ask_llm(candidates, underlyings, n):
    key = env("AI_API_KEY") or env("OPENAI_API_KEY") or env("ANTHROPIC_API_KEY")
    if not key:
        sys.exit("Set AI_API_KEY (Gemini, Groq, OpenRouter, OpenAI or Anthropic key)")
    rows = ["ticker|asset_or_league|market|yes_outcome|hours_left|yes_bid|yes_ask|last|vol_24h|implied_median|stat_prob_yes"]
    for c in candidates:
        sp = stat_prob(c, underlyings)
        market = c["title"] if c.get("sports") else ""
        rows.append(f"{c['ticker']}|{c['asset']}|{market}|{c['outcome']}|{c['hours_to_close']}|{c['yes_bid']:.2f}|"
                    f"{c['yes_ask']:.2f}|{c['last_price']:.2f}|{c['volume_24h']}|{c['implied_median'] or ''}|{'' if sp is None else f'{sp:.2f}'}")
    prompt = PROMPT.format(
        now=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), n=n,
        underlyings=json.dumps(underlyings, separators=(",", ":")), markets="\n".join(rows),
    )
    if key.startswith("sk-ant-"):
        model = env("AI_MODEL", "claude-sonnet-4-5")
        r = HTTP.post("https://api.anthropic.com/v1/messages", timeout=180, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json",
        }, json={"model": model, "max_tokens": 2000, "messages": [{"role": "user", "content": prompt}]})
        r.raise_for_status()
        text = "".join(b.get("text", "") for b in r.json()["content"])
    else:
        base, default_model = OPENAI_COMPATIBLE[next(p for p in OPENAI_COMPATIBLE if key.startswith(p))]
        model = env("AI_MODEL", default_model)
        body = {"model": model, "response_format": {"type": "json_object"},
                "messages": [{"role": "user", "content": prompt}]}
        if "gpt-oss" in model:
            body["reasoning_effort"] = "low"  # keeps hourly runs inside Groq's free daily token quota
        for attempt in range(5):
            r = HTTP.post(f"{env('AI_BASE_URL', base)}/chat/completions", timeout=180,
                          headers={"Authorization": f"Bearer {key}"}, json=body)
            if r.status_code == 429:  # free tiers have tight per-minute and per-day limits
                wait = float(r.headers.get("retry-after") or 15)
                if wait > 90 and body["model"] in FALLBACK_MODEL:
                    body["model"] = model = FALLBACK_MODEL[body["model"]]
                    print(f"warn: daily AI quota hit; falling back to {model}", file=sys.stderr)
                    continue
                time.sleep(min(wait, 60) + 1)
            elif r.status_code == 400 and "response_format" in body:  # model produced invalid JSON
                body.pop("response_format")
            else:
                break
        if not r.ok:
            sys.exit(f"AI request failed ({r.status_code}): {r.text[:500]}")
        text = r.json()["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0) if m else text), model


def build_picks(result, candidates):
    by_ticker = {c["ticker"]: c for c in candidates}
    picks = []
    for p in result.get("picks", []):
        c = by_ticker.get(p.get("ticker"))
        side = str(p.get("side", "")).lower()
        if not c or side not in ("yes", "no"):
            continue
        fair_yes = min(max(f(p.get("fair_yes_prob")), 0.0), 1.0)
        price = c["yes_ask"] if side == "yes" else c["no_ask"]
        fair = fair_yes if side == "yes" else 1 - fair_yes
        if price <= 0 or price >= 1:
            continue
        picks.append({**c, "side": side, "price": price, "fair": fair, "edge": fair - price,
                      "confidence": p.get("confidence", "?"), "reasoning": p.get("reasoning", "")})
    return picks


def choose(picks, n, min_each):
    """Top picks by edge, one per event, with at least `min_each` sports and crypto/commodity picks when available."""
    picks = sorted(picks, key=lambda p: -p["edge"])
    chosen, events = [], set()
    for want_sports in (True, False):
        for p in picks:
            if sum(c["sports"] == want_sports for c in chosen) >= min_each:
                break
            if p["sports"] == want_sports and p["event"] not in events:
                chosen.append(p)
                events.add(p["event"])
    for p in picks:
        if len(chosen) >= n:
            break
        if p not in chosen and p["event"] not in events:
            chosen.append(p)
            events.add(p["event"])
    return sorted(chosen[:n], key=lambda p: -p["edge"])


def post_discord(webhook, picks, summary, model, dry_run):
    colors = {"yes": 0x2ECC71, "no": 0xE74C3C}
    embeds = []
    for p in picks[:10]:
        embeds.append({
            "title": (f"{p['asset']}: {p['side'].upper()} — {p['title']}" if p["sports"] and p["title"]
                      else f"{p['asset']}: {p['side'].upper()} — {p['outcome']}")[:256],
            "url": f"https://kalshi.com/markets/{p['series'].lower()}",
            "color": colors[p["side"]],
            "description": p["reasoning"],
            "fields": [
                {"name": "Buy price", "value": f"{p['price'] * 100:.0f}¢", "inline": True},
                {"name": "AI fair value", "value": f"{p['fair'] * 100:.0f}¢", "inline": True},
                {"name": "Edge", "value": f"{p['edge'] * 100:+.0f}¢", "inline": True},
                {"name": "Confidence", "value": str(p["confidence"]).title(), "inline": True},
                {"name": "Game ends in" if p["sports"] else "Closes in", "value": f"~{p['hours_to_close']}h", "inline": True},
                {"name": "Ticker", "value": f"`{p['ticker']}`", "inline": True},
            ],
        })
    payload = {
        "username": "Kalshi AI Picks",
        "content": f"**AI picks — crypto, commodities & sports** ({datetime.now(timezone.utc):%b %d %H:%M} UTC)\n"
                   f"{summary}\n-# Model: {model}. Not financial advice.",
        "embeds": embeds,
    }
    if dry_run:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    if not webhook:
        sys.exit("Set DISCORD_WEBHOOK_URL (or use --dry-run)")
    r = HTTP.post(webhook, json=payload, timeout=30)
    r.raise_for_status()
    print(f"posted {len(embeds)} picks to Discord")
    return True


def run_once(args):
    state = load_state()
    recent = {t for t, ts in state.get("posted", {}).items() if time.time() - ts < args.repeat_hours * 3600}
    series = [s.strip() for s in env("SERIES", ",".join(SERIES)).split(",") if s.strip()]
    candidates = fetch_candidates(series, args.horizon, args.min_volume, args.per_event, recent)
    if args.sports_series > 0:
        sports = fetch_sports(args.sports_series, args.sports_horizon, args.sports_min_volume, 2,
                              args.sports_rows, args.sports_min_hours, recent)
        print(f"{len(sports)} sports candidates", file=sys.stderr)
        candidates += sports
    print(f"{len(candidates)} candidate markets ({len(recent)} recently posted skipped)", file=sys.stderr)
    if not candidates:
        print("no liquid markets in window; skipping", file=sys.stderr)
        return
    underlyings = fetch_underlyings(series)
    result, model = ask_llm(candidates, underlyings, args.picks + 3)
    picks = choose(build_picks(result, candidates), args.picks, args.min_each)
    if not picks:
        print("model returned no valid picks", file=sys.stderr)
        return
    if post_discord(env("DISCORD_WEBHOOK_URL"), picks, result.get("summary", ""), model, args.dry_run):
        save_state(state, picks)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--picks", type=int, default=int(env("NUM_PICKS", 5)))
    ap.add_argument("--horizon", type=float, default=float(env("HORIZON_HOURS", 30)), help="max hours until close")
    ap.add_argument("--min-volume", type=float, default=float(env("MIN_VOLUME_24H", 50)))
    ap.add_argument("--per-event", type=int, default=int(env("STRIKES_PER_EVENT", 3)))
    ap.add_argument("--sports-series", type=int, default=int(env("SPORTS_SERIES", 200)),
                    help="scan this many of the most-traded Kalshi sports series (0 disables sports)")
    ap.add_argument("--sports-horizon", type=float, default=float(env("SPORTS_HORIZON_HOURS", 36)))
    ap.add_argument("--sports-min-hours", type=float, default=float(env("SPORTS_MIN_HOURS", 2.5)),
                    help="skip games ending sooner than this (likely already in progress)")
    ap.add_argument("--sports-min-volume", type=float, default=float(env("SPORTS_MIN_VOLUME_24H", 300)))
    ap.add_argument("--sports-rows", type=int, default=int(env("SPORTS_CANDIDATES", 30)))
    ap.add_argument("--min-each", type=int, default=int(env("MIN_PICKS_PER_GROUP", 2)),
                    help="at least this many sports and crypto/commodity picks per post")
    ap.add_argument("--repeat-hours", type=float, default=float(env("REPEAT_COOLDOWN_HOURS", 24)),
                    help="don't re-post a market picked within this many hours")
    ap.add_argument("--loop", type=float, default=float(env("INTERVAL_MINUTES", 0)), help="repeat every N minutes")
    ap.add_argument("--dry-run", action="store_true", help="print the Discord payload instead of posting")
    args = ap.parse_args()
    while True:
        try:
            run_once(args)
        except Exception as e:
            if not args.loop:
                raise
            print(f"error: {e}", file=sys.stderr)
        if not args.loop:
            break
        time.sleep(args.loop * 60)


if __name__ == "__main__":
    main()

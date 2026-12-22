"""Kalshi AI picks bot: scans 15-minute crypto & commodity markets and sports markets, asks an LLM for picks,
posts them to Discord."""
import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

import requests

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"

FAST_CATEGORIES = ("Crypto", "Commodities")
WINDOW_S = 15 * 60  # 15-minute markets open and close on UTC quarter hours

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
    pending = state.get("open", []) + [
        {"ticker": p["ticker"], "side": p["side"], "group": "Sports" if p["sports"] else "15-min", "ts": now}
        for p in posted]
    with open(STATE_FILE, "w") as fh:
        json.dump({"posted": seen, "open": pending, "record": state.get("record", {})}, fh)


def grade(state, max_age_days=10):
    """Check Kalshi for posted picks that have settled and add them to the win/loss record."""
    record, still_open = state.setdefault("record", {}), []
    for p in state.get("open", []):
        try:
            m = get_json(f"{KALSHI}/markets/{p['ticker']}")["market"]
        except Exception as e:  # noqa: BLE001 - try again next run
            print(f"warn: couldn't check {p['ticker']}: {e}", file=sys.stderr)
            still_open.append(p)
            continue
        if m.get("result") in ("yes", "no"):
            wl = record.setdefault(p["group"], [0, 0])
            wl[0 if m["result"] == p["side"] else 1] += 1
        elif m.get("status") not in ("finalized", "settled") and time.time() - p["ts"] < max_age_days * 86400:
            still_open.append(p)
        time.sleep(0.1)
    state["open"] = still_open


def record_line(record):
    def pct(w, l):
        return f"{w}-{l} ({w / (w + l) * 100:.0f}%)"
    total = [sum(v[0] for v in record.values()), sum(v[1] for v in record.values())]
    if not sum(total):
        return "**Win rate:** tracking starts with these picks."
    parts = [f"**Win rate:** {pct(*total)}"]
    for name, label in (("15-min", "15-min crypto & commodities"), ("Sports", "sports")):
        if sum(record.get(name, [0, 0])):
            parts.append(f"{label} {pct(*record[name])}")
    return " · ".join(parts)


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def fast_label(title):
    return re.sub(r"\s*(15|fifteen)[\s-]*(min(ute)?s?|m)\b.*$", "", title.strip(), flags=re.I).strip() or title


def price_history(event):
    """Per-minute prices from Kalshi's own settlement feed for this 15-minute event (last hour)."""
    d = get_json(f"{KALSHI}/live_data/events/{event}", {"range": "1h"})["live_data"]["details"]
    by_min = {}
    for p in d.get("timeseries") or []:
        by_min[p["t"] // 60000] = p["v"]
    series = [by_min[k] for k in sorted(by_min)]
    bars = (d.get("candlesticks") or {}).get("1M") or []
    candles = [b["close"] for b in bars if b.get("close")]
    return max(series, candles, key=len)


def up_prob(price, target, minutes, vol_1m):
    """No-drift random walk: chance the price ends the window at or above the target."""
    if not (price and target and vol_1m and minutes > 0):
        return None
    sd = vol_1m * math.sqrt(minutes)
    return 0.5 * math.erfc(-math.log(price / target) / (sd * math.sqrt(2)))


def fast_candidate(m, series, asset, cat, min_minutes, now):
    """A 15-minute up/down market plus live prices from Kalshi's settlement feed, or None if not pickable."""
    target = m.get("floor_strike")
    if m.get("strike_type") != "greater_or_equal" or not target:
        return None
    minutes = hours_until(m["close_time"], now) * 60
    yes_bid, yes_ask = f(m.get("yes_bid_dollars")), f(m.get("yes_ask_dollars"))
    if not (min_minutes <= minutes <= 15) or not (0 < yes_ask < 1):
        return None
    try:
        hist = price_history(m["event_ticker"])
    except Exception as e:
        print(f"warn: no live prices for {m['event_ticker']}: {e}", file=sys.stderr)
        return None
    price = hist[-1] if hist else None
    rets = [math.log(b / a) for a, b in zip(hist[-61:], hist[-61:][1:]) if a and b]
    vol_1m = (math.sqrt(sum(r * r for r in rets) / len(rets)) if len(rets) >= 5 else None)

    def chg(n):
        return round((price / hist[-n - 1] - 1) * 100, 3) if price and len(hist) > n else None

    return {
        "ticker": m["ticker"],
        "event": m["event_ticker"],
        "series": series,
        "sports": False,
        "kind": cat,
        "asset": asset,
        "title": m.get("title"),
        "outcome": m.get("yes_sub_title") or m.get("subtitle"),
        "target": target,
        "price_now": price,
        "pct_vs_target": round((price / target - 1) * 100, 3) if price else None,
        "vol_1m_pct": round(vol_1m * 100, 4) if vol_1m else None,
        "chg_15m_pct": chg(15),
        "chg_60m_pct": chg(len(hist) - 1) if hist else None,
        "stat_prob": up_prob(price, target, minutes, vol_1m),
        "minutes_left": round(minutes, 1),
        "hours_to_close": round(minutes / 60, 2),
        "resolve_ts": int(now + minutes * 60),
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "no_bid": f(m.get("no_bid_dollars")),
        "no_ask": f(m.get("no_ask_dollars")),
        "last_price": f(m.get("last_price_dollars")),
        "volume_24h": int(f(m.get("volume_fp"))),
    }


FAST_LO = float(env("FAST_LO", "0.55"))    # only pick sides costing/estimated in this band
FAST_HI = float(env("FAST_HI", "0.92"))
MIN_EDGE = float(env("MIN_EDGE", "0.0"))   # model chance must beat the ask by at least this;
                                         # 24h backtest showed higher cutoffs win LESS often


def fast_side(c, lo=FAST_LO, hi=FAST_HI, min_edge=MIN_EDGE):
    """(side, chance, cost) for the side that both the market price and the price model favour, else None.

    In a backtest of 400+ settled 15-minute markets these won ~80% of the time, while long shots the model
    liked (cost under 50c) won only ~17-32% and lost money.
    """
    sp = c.get("stat_prob")
    if sp is None:
        return None
    for side, chance, cost in (("yes", sp, c["yes_ask"]), ("no", 1 - sp, c["no_ask"])):
        if chance >= lo and lo <= cost <= hi and chance - cost >= min_edge:
            return side, chance, cost
    return None


def fetch_fast(min_minutes, exclude=()):
    """The currently open 15-minute up/down market for every crypto & commodity series on Kalshi."""
    now = time.time()
    out = []
    for cat in FAST_CATEGORIES:
        for s in get_json(f"{KALSHI}/series", {"category": cat})["series"]:
            if s.get("frequency") != "fifteen_min":
                continue
            data = get_json(f"{KALSHI}/markets", {"series_ticker": s["ticker"], "status": "open", "limit": 20})
            time.sleep(0.1)
            for m in data.get("markets", []):
                if m["ticker"] in exclude:
                    continue
                c = fast_candidate(m, s["ticker"], fast_label(s["title"]), cat, min_minutes, now)
                if c and fast_side(c):
                    out.append(c)
                    break
    return out


def refresh(pick, min_minutes):
    """Re-check a 15-minute pick with fresh prices right before posting; None if it no longer holds up."""
    m = get_json(f"{KALSHI}/markets/{pick['ticker']}")["market"]
    c = fast_candidate(m, pick["series"], pick["asset"], pick["kind"], min_minutes, time.time())
    q = c and fast_side(c)
    if not q or q[0] != pick["side"]:
        return None
    return {**pick, **c, "price": q[2], "fair": q[1], "edge": q[1] - q[2]}


ESPN = "https://site.api.espn.com/apis/site/v2/sports"
ESPN_LEAGUES = {  # Kalshi series prefix -> ESPN league, for real records and betting lines
    "KXNFL": "football/nfl", "KXNBA": "basketball/nba", "KXWNBA": "basketball/wnba", "KXNHL": "hockey/nhl",
    "KXMLB": "baseball/mlb", "KXNCAAF": "football/college-football",
    "KXNCAAMB": "basketball/mens-college-basketball", "KXNCAAWB": "basketball/womens-college-basketball",
    "KXEPL": "soccer/eng.1", "KXLALIGA": "soccer/esp.1", "KXSERIEA": "soccer/ita.1", "KXBUNDESLIGA": "soccer/ger.1",
    "KXLIGUE1": "soccer/fra.1", "KXUCL": "soccer/uefa.champions", "KXUEL": "soccer/uefa.europa",
    "KXMLS": "soccer/usa.1", "KXLIGAMX": "soccer/mex.1",
}
_espn_cache = {}


def espn_games(league, now):
    if league not in _espn_cache:
        games = {}
        for d in sorted({time.strftime("%Y%m%d", time.gmtime(now + h * 3600)) for h in (-6, 12, 30)}):
            try:
                r = requests.get(f"{ESPN}/{league}/scoreboard", params={"dates": d}, timeout=20)  # default UA
                r.raise_for_status()
                evs = r.json().get("events", [])
            except Exception as e:
                print(f"warn: ESPN {league} {d}: {e}", file=sys.stderr)
                evs = []
            for e in evs:
                games[e["id"]] = e
        _espn_cache[league] = list(games.values())
    return _espn_cache[league]


def espn_context(league, text, resolve_ts, now):
    """Records, home/away and the sportsbook line for the not-yet-started game whose teams appear in `text`."""
    best, best_score = None, 0
    for e in espn_games(league, now):
        start = datetime.fromisoformat(e["date"].replace("Z", "+00:00")).timestamp()
        if e["status"]["type"].get("state") != "pre" or abs(resolve_ts - start) > 14 * 3600:
            continue
        comp = e["competitions"][0]
        scores = []
        for t in comp["competitors"]:
            names = {t["team"].get(k) for k in ("displayName", "shortDisplayName", "location", "name")} - {None}
            scores.append(max((len(n) for n in names if len(n) >= 3 and
                               re.search(rf"\b{re.escape(n.lower())}\b", text)), default=0))
        if min(scores) and sum(scores) > best_score:
            best, best_score = e, sum(scores)
    if not best:
        return None
    comp = best["competitions"][0]
    teams = []
    for t in sorted(comp["competitors"], key=lambda t: t["homeAway"] != "away"):
        rec = {r.get("type"): r.get("summary") for r in t.get("records", [])}
        where = "home" if t["homeAway"] == "home" else "road"
        extra = f", {where} {rec[where]}" if rec.get(where) else ""
        teams.append(f"{t['team']['displayName']} ({t['homeAway']}, record {rec.get('total', '?')}{extra})")
    odds = (comp.get("odds") or [{}])[0]
    line = "; ".join(x for x in [f"betting line {odds['details']}" if odds.get("details") else "",
                                 f"over/under {odds['overUnder']}" if odds.get("overUnder") else ""] if x)
    return " at ".join(teams) + (f"; {line}" if line else "")


def target_window(hi, now=None):
    """Start time of the 15-minute window this run posts in: the current one if we're at most `hi` minutes in."""
    now = time.time() if now is None else now
    start = now - now % WINDOW_S
    return start if (now - start) / 60 <= hi else start + WINDOW_S


def wait_for_window(start, lo):
    """Post a few minutes into the window so readers have seen it open and still have most of it left."""
    delay = start + lo * 60 - time.time()
    if delay > 0:
        print(f"waiting {delay / 60:.1f} min for the 15-minute window", file=sys.stderr)
        time.sleep(delay)


def fetch_sports(top_series, horizon_h, min_volume, per_event, max_rows, min_hours, exclude=()):
    """Open game/spread/total markets resolving within the horizon, across the most-traded Kalshi Sports series,
    limited to games ESPN has records and betting lines for (so the AI reasons from real data, not memory)."""
    allseries = get_json(f"{KALSHI}/series", {"category": "Sports", "include_volume": "true"})["series"]
    allseries.sort(key=lambda s: -f(s.get("volume_fp")))
    now = time.time()
    events, texts = {}, {}
    for s in allseries[:top_series]:
        league = next((v for k, v in ESPN_LEAGUES.items() if s["ticker"].startswith(k)), None)
        if not league or not s["ticker"].endswith("GAME"):
            continue
        data = get_json(f"{KALSHI}/markets", {"series_ticker": s["ticker"], "status": "open", "limit": 1000})
        time.sleep(0.1)
        for m in data.get("markets", []):
            game = (league, m["event_ticker"].split("-", 1)[-1])  # same game across winner/spread/total series
            texts[game] = texts.get(game, "") + f" {m.get('title')} {m.get('yes_sub_title')}".lower()
            # sports markets stay open ~2 days after the game; expected_expiration_time tracks the game itself
            hours_left = hours_until(m.get("expected_expiration_time") or m["close_time"], now)
            yes_bid, yes_ask = f(m.get("yes_bid_dollars")), f(m.get("yes_ask_dollars"))
            if not (min_hours <= hours_left <= horizon_h) or m["ticker"] in exclude:
                continue
            if yes_ask <= 0 or yes_ask >= 1 or f(m.get("volume_24h_fp")) < min_volume:
                continue
            if not (0.15 <= (yes_bid + yes_ask) / 2 <= 0.85):
                continue
            events.setdefault(m["event_ticker"], []).append({
                "ticker": m["ticker"],
                "event": m["event_ticker"],
                "game": game,
                "series": s["ticker"],
                "sports": True,
                "kind": "Sports",
                "asset": s["title"].strip(),
                "title": m.get("title"),
                "outcome": m.get("yes_sub_title") or m.get("subtitle"),
                "hours_to_close": round(hours_left, 1),
                "resolve_ts": int(now + hours_left * 3600),
                "yes_bid": yes_bid,
                "yes_ask": yes_ask,
                "no_bid": f(m.get("no_bid_dollars")),
                "no_ask": f(m.get("no_ask_dollars")),
                "last_price": f(m.get("last_price_dollars")),
                "volume_24h": int(f(m.get("volume_24h_fp"))),
            })
    # most-traded events first, a couple of markets each, so the prompt stays inside free-tier token limits
    ranked = sorted(events.values(), key=lambda ms: -sum(m["volume_24h"] for m in ms))
    out = []
    for ms in ranked:
        game = ms[0]["game"]
        context = espn_context(game[0], texts[game], ms[0]["resolve_ts"], now)
        if not context:
            continue
        ms.sort(key=lambda m: -m["volume_24h"])
        out += [{**m, "context": context} for m in ms[:per_event]]
        if len(out) >= max_rows:
            break
    return out[:max_rows]


# key prefix -> (OpenAI-compatible base URL, default model); "" is the OpenAI fallback
OPENAI_COMPATIBLE = {
    "AIza": ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-flash"),
    "gsk_": ("https://api.groq.com/openai/v1", "openai/gpt-oss-120b"),  # fallback below if daily quota is used up
    "sk-or-": ("https://openrouter.ai/api/v1", "deepseek/deepseek-chat-v3-0324:free"),
    "": ("https://api.openai.com/v1", "gpt-4.1"),
}
FALLBACK_MODEL = {"openai/gpt-oss-120b": "openai/gpt-oss-20b"}

PROMPT = """You are a disciplined prediction-market analyst. Current UTC time: {now}.

Below are open Kalshi binary markets (prices in dollars per $1 contract; NO price = 1 - YES price).
Rank the {n} best trades where you believe the market price is most wrong, best first, giving a mix of
15-minute crypto/commodity picks and sports picks. For each, choose YES or NO and estimate the true probability of YES.

15-MINUTE CRYPTO & COMMODITY MARKETS: YES wins if the price at the end of the current 15-minute window is at
or above the target (the price when the window opened). price_now and the % changes come from Kalshi's own
settlement feed (all % values are already percentages, e.g. +0.120% means a 0.12% move). The side for each of
these is ALREADY CHOSEN (pick column): it is the side that both the market price and a price model favour, with
pick_chance = the model's chance that side wins. Keep that side and fair_yes_prob consistent with it, and explain
it from the numbers (how far the price is from the target, how much time is left, how much it usually moves).
{fast}

SPORTS MARKETS: the market title says what YES means (game winner, spread or total). The context column has
the real current-season records, who is home/away and the sportsbook betting line from ESPN. Only pick the
team the betting line favours. Your own memory of
teams and players is OUT OF DATE: base your reasoning ONLY on the context column and the prices. Never invent
records, streaks, injuries, stats or player news, and never contradict the context (e.g. who is at home).
How to read the line: "KC -10.5" means Kansas City is favoured by 10.5 points, so "Kansas City wins by over 10.5"
is roughly a 50/50 bet (NOT a likely win); the over/under total is likewise roughly 50/50 at that number, and
moneyline odds like -148 mean that team is the favourite (about 60%). Prefer the side the line favours; sports
prices are sharp, so keep fair_yes_prob within ~8 points of the market price.
{sports}

Your picks are posted to a Discord community of casual bettors, so write in plain, simple English with no
jargon (avoid words like "lognormal", "volatility", "implied", "edge", "spread", "ladder"). Make sure the
headline, win_condition and why all agree with the side you picked and with your fair_yes_prob. Write chances as
percentages and prices with a $ sign, but do NOT put any win chances or odds percentages in "why" (the post shows
the chances next to it, refreshed right before posting).

Respond with ONLY a JSON object of the form:
{{"picks": [{{"ticker": "...", "side": "yes" or "no", "fair_yes_prob": 0.0-1.0,
  "confidence": "low"|"medium"|"high",
  "headline": "short plain-English pick with no dates or times (the post shows them), e.g. 'Bitcoin finishes above $90,120' or 'Chiefs beat the Patriots'",
  "win_condition": "one sentence: exactly what has to happen for this pick to win",
  "why": "2-3 short sentences explaining the reasoning in everyday language, with the key numbers",
  "risk": "one short sentence on what could make this pick lose"}}],
  "summary": "one or two plain-English sentences on what's happening in these markets right now"}}"""


def ask_llm(candidates, n, attempts=3):
    for i in range(attempts):
        try:
            return _ask_llm(candidates, n)
        except (json.JSONDecodeError, KeyError, IndexError, requests.RequestException) as e:
            print(f"warn: unparseable AI response ({e}); retrying", file=sys.stderr)
            time.sleep(10)
    raise RuntimeError("AI returned unparseable output")


def _ask_llm(candidates, n):
    key = env("AI_API_KEY") or env("OPENAI_API_KEY") or env("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("no AI key set (AI_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY)")
    blank = lambda v, fmt="{}": "" if v is None else fmt.format(v)  # noqa: E731
    fast = ["ticker|asset|target|minutes_left|yes_bid|yes_ask|price_now|now_vs_target|typical_1min_move|change_15m|"
            "change_60m|pick|pick_chance"]
    sports = ["ticker|league|market|yes_outcome|hours_until_game_ends|yes_bid|yes_ask|last|vol_24h|context"]
    for c in candidates:
        if c["sports"]:
            sports.append(f"{c['ticker']}|{c['asset']}|{c['title']}|{c['outcome']}|{c['hours_to_close']}|"
                          f"{c['yes_bid']:.2f}|{c['yes_ask']:.2f}|{c['last_price']:.2f}|{c['volume_24h']}|{c['context']}")
        else:
            fast.append(f"{c['ticker']}|{c['asset']}|{c['target']}|{c['minutes_left']}|{c['yes_bid']:.2f}|{c['yes_ask']:.2f}|"
                        f"{blank(c['price_now'])}|{blank(c['pct_vs_target'], '{:+.3f}%')}|{blank(c['vol_1m_pct'], '{:.3f}%')}|"
                        f"{blank(c['chg_15m_pct'], '{:+.3f}%')}|{blank(c['chg_60m_pct'], '{:+.3f}%')}|"
                        "{}|{:.0f}%".format(*(lambda q: (q[0].upper(), q[1] * 100))(fast_side(c))))
    prompt = PROMPT.format(now=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), n=n,
                           fast="\n".join(fast), sports="\n".join(sports))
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
            body["reasoning_effort"] = "low"  # keeps frequent runs inside Groq's free daily token quota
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
            raise RuntimeError(f"AI request failed ({r.status_code}): {r.text[:300]}")
        text = r.json()["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0) if m else text), model


def plain_picks(candidates):
    """Write-ups straight from the numbers, used when the free AI quota is used up (the side is rule-based anyway)."""
    picks = []
    for c in candidates:
        q = None if c["sports"] else fast_side(c)
        if not q:
            continue
        up = q[0] == "yes"
        rel = "at or above" if up else "below"
        where = "above" if c["pct_vs_target"] >= 0 else "below"
        picks.append({"ticker": c["ticker"], "side": q[0], "fair_yes_prob": c["stat_prob"], "confidence": "medium",
                      "headline": f"{c['asset']} finishes {rel} ${c['target']:,.6g}",
                      "win_condition": f"{c['asset']}'s price at the end of this 15-minute window is {rel} "
                                       f"${c['target']:,.6g}.",
                      "why": f"{c['asset']} is already {abs(c['pct_vs_target']):.2f}% {where} the target with about "
                             f"{c['minutes_left']:.0f} minutes left, and it usually moves only about "
                             f"{c['vol_1m_pct']:.3f}% a minute, so it would need an unusually big move to flip.",
                      "risk": "A sudden sharp move in the last few minutes could flip it."})
    return {"picks": picks, "summary": ""}


def build_picks(result, candidates):
    by_ticker = {c["ticker"]: c for c in candidates}
    picks = []
    for p in result.get("picks", []):
        c = by_ticker.get(p.get("ticker"))
        side = str(p.get("side", "")).lower()
        if not c or side not in ("yes", "no"):
            continue
        if c["sports"]:
            mid = (c["yes_bid"] + c["yes_ask"]) / 2
            fair_yes = min(max(f(p.get("fair_yes_prob")), mid - 0.08, 0.0), mid + 0.08, 1.0)
            price = c["yes_ask"] if side == "yes" else c["no_ask"]
            fair = fair_yes if side == "yes" else 1 - fair_yes
            # long shots and coin flips are what made picks look "flat out wrong"; only post favourites (50-85c)
            if not (0.50 <= price <= 0.85) or fair <= price:
                continue
        else:
            q = fast_side(c)
            if not q or q[0] != side:  # the AI's write-up must match the side the numbers support
                continue
            fair, price = q[1], q[2]
        picks.append({**c, "side": side, "price": price, "fair": fair, "edge": fair - price,
                      "confidence": str(p.get("confidence") or "?").lower(),
                      "headline": p.get("headline") or "", "win_condition": p.get("win_condition") or "",
                      "why": p.get("why") or p.get("reasoning") or "", "risk": p.get("risk") or ""})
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


GUIDE = ("-# How to read: each pick is a Kalshi contract that pays **$1** if it wins and $0 if it loses. "
         "**Cost** is what one contract costs now. **AI chance** is how likely the AI thinks it is to win, vs. the "
         "**market chance** implied by the price. Picks are sorted best value first. Not financial advice.")
CONFIDENCE = {"high": "High", "medium": "Medium", "low": "Low"}


def describe(p):
    price = p["price"]
    contracts = int(10 // price)
    now_line = ""
    if not p["sports"] and p.get("price_now"):
        where = "above" if p["price_now"] >= p["target"] else "below"
        now_line = (f"**Right now:** {p['asset']} is at ${p['price_now']:,.6g}, {abs(p['pct_vs_target']):.2f}% {where} "
                    f"the ${p['target']:,.6g} target, with ~{p['minutes_left']:.0f} min left in the window.")
    return "\n\n".join(x for x in [
        f"**The bet:** Buy **{p['side'].upper()}** on *{p['title']}*" + ("" if p["sports"] else f" ({p['outcome']})"),
        now_line,
        f"**You win if:** {p['win_condition']}" if p["win_condition"] else "",
        f"**Why:** {p['why']}" if p["why"] else "",
        f"**Risk:** {p['risk']}" if p["risk"] else "",
        f"**Example:** $10 buys {contracts} contracts at {price * 100:.0f}¢. If it wins they pay "
        f"**${contracts:.2f}** (profit ${contracts - contracts * price:.2f}, before fees).",
    ] if x)[:950]  # Discord caps all embeds in one message at 6000 characters


def post_discord(webhook, picks, summary, model, dry_run, record=None):
    colors = {"yes": 0x2ECC71, "no": 0xE74C3C}
    embeds = []
    for i, p in enumerate(picks[:10], 1):
        kind = p["kind"] if p["sports"] else f"{p['kind']} 15-min"
        headline = p["headline"] or (p["title"] if p["sports"] else p["outcome"])
        embeds.append({
            "author": {"name": f"Pick #{i} • {kind} • {p['asset']}"[:256]},
            "title": f"{p['side'].upper()}: {headline}"[:256],
            "url": f"https://kalshi.com/markets/{p['series'].lower()}",
            "color": colors[p["side"]],
            "description": describe(p),
            "fields": [
                {"name": "Cost", "value": f"{p['price'] * 100:.0f}¢ → pays $1", "inline": True},
                {"name": "AI chance", "value": f"{p['fair'] * 100:.0f}%", "inline": True},
                {"name": "Market chance", "value": f"{p['price'] * 100:.0f}%", "inline": True},
                {"name": "Confidence", "value": CONFIDENCE.get(p["confidence"], "?"), "inline": True},
                {"name": "Game ends" if p["sports"] else "Settles", "value": f"<t:{p['resolve_ts']}:R>", "inline": True},
                {"name": "Ticker", "value": f"`{p['ticker']}`", "inline": True},
            ],
        })
    payload = {
        "username": "Kalshi AI Picks",
        "content": (f"## AI picks — 15-min crypto & commodities{' + sports' if any(p['sports'] for p in picks) else ''}"
                    f"\n{record_line(record or {})}\n{GUIDE}\n-# Model: {model}")[:2000],
        "embeds": embeds,
        "allowed_mentions": {"parse": []},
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
    grade(state)
    if not args.dry_run:
        save_state(state, [])
    recent = {t for t, ts in state.get("posted", {}).items() if time.time() - ts < args.repeat_hours * 3600}
    window = time.time() if args.no_wait else target_window(args.window_end)
    # sports picks join the post on the hour (the :00 window); the other quarter hours are 15-minute markets only
    with_sports = args.sports_series > 0 and (args.sports_every_run or time.gmtime(window).tm_min == 0)
    candidates = []
    if with_sports:
        candidates = fetch_sports(args.sports_series, args.sports_horizon, args.sports_min_volume, 2,
                                  args.sports_rows, args.sports_min_hours, recent)
        print(f"{len(candidates)} sports candidates", file=sys.stderr)
    if not args.no_wait:
        wait_for_window(window, args.window_start)
    fast = fetch_fast(args.min_minutes_left, recent)
    print(f"{len(fast)} 15-minute crypto/commodity candidates", file=sys.stderr)
    candidates += fast
    if not candidates:
        print("no pickable markets right now; skipping", file=sys.stderr)
        return
    try:
        result, model = ask_llm(candidates, args.picks + 4)  # spares, since stale or off-side picks get dropped
    except RuntimeError as e:
        print(f"warn: {e}; posting rule-based write-ups instead", file=sys.stderr)
        result, model = plain_picks(fast), "rule-based"
    picks = []
    for p in build_picks(result, candidates):
        if not p["sports"]:
            p = refresh(p, args.min_minutes_left)
            if not p:
                continue
        picks.append(p)
    have = {p["ticker"] for p in picks}  # rule-passing 15-min markets the AI skipped still get posted
    for p in build_picks(plain_picks([c for c in fast if c["ticker"] not in have]), candidates):
        p = refresh(p, args.min_minutes_left)
        if p:
            picks.append(p)
    picks = choose(picks, args.picks, args.min_each if with_sports else 0)
    if not picks:
        print("no valid picks this time", file=sys.stderr)
        return
    if post_discord(env("DISCORD_WEBHOOK_URL"), picks, result.get("summary", ""), model, args.dry_run,
                    state.get("record")):
        save_state(state, picks)


def code_updated():
    """True when main has moved past the commit this GitHub Actions run started from."""
    sha = os.environ.get("GITHUB_SHA")
    if not sha:
        return False
    try:
        out = subprocess.run(["git", "ls-remote", "origin", "refs/heads/main"], capture_output=True, text=True,
                             timeout=30).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(out) and out[0] != sha


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--picks", type=int, default=int(env("NUM_PICKS", 5)))
    ap.add_argument("--window-start", type=float, default=float(env("WINDOW_START_MIN", 4)),
                    help="post no earlier than N minutes into a 15-minute window")
    ap.add_argument("--window-end", type=float, default=float(env("WINDOW_END_MIN", 8)),
                    help="if later than N minutes into a window, wait for the next one")
    ap.add_argument("--min-minutes-left", type=float, default=float(env("MIN_MINUTES_LEFT", 4)))
    ap.add_argument("--no-wait", action="store_true", help="don't wait for the start of a 15-minute window")
    ap.add_argument("--sports-series", type=int, default=int(env("SPORTS_SERIES", 200)),
                    help="scan this many of the most-traded Kalshi sports series (0 disables sports)")
    ap.add_argument("--sports-every-run", action="store_true",
                    help="include sports in every post (default: only the post for the :00 window)")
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
    ap.add_argument("--for-minutes", type=float, default=0, help="with --loop, stop after about this many minutes")
    ap.add_argument("--dry-run", action="store_true", help="print the Discord payload instead of posting")
    args = ap.parse_args()
    deadline = time.time() + args.for_minutes * 60 if args.for_minutes else math.inf
    while True:
        try:
            run_once(args)
        except Exception as e:
            if not args.loop:
                raise
            print(f"error: {e}", file=sys.stderr)
        if not args.loop:
            break
        period = args.loop * 60
        nxt = time.time() - time.time() % period + period  # next window start, so each window gets one post
        if nxt + (args.window_start + 2) * 60 > deadline:
            break
        if code_updated():
            print("new code pushed; handing over to a fresh run", file=sys.stderr)
            break
        time.sleep(max(0, nxt - time.time()))


if __name__ == "__main__":
    main()

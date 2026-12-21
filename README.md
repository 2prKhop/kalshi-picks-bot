# Kalshi AI Picks Bot

Scans open Kalshi crypto & commodities markets (BTC, ETH, SOL, XRP, DOGE, gold, silver, WTI, Brent, natgas, copper)
and sports markets (games, spreads, totals and props across the 200 most-traded Kalshi sports series: NFL, NBA, NHL,
MLB, college, soccer, tennis, esports, MMA, ...), adds live underlying prices, asks an LLM for the best mispriced
YES/NO picks, and posts 5 of them to a Discord channel every 30 minutes. Markets already picked in the last 24h are skipped,
so each post brings new picks.

Not financial advice. The bot only posts picks; it never trades.

## Setup

```bash
pip install -r requirements.txt
export DISCORD_WEBHOOK_URL=...   # Discord channel → Edit → Integrations → Webhooks
export AI_API_KEY=...            # Gemini (AIza…, free), Groq (gsk_…, free), OpenRouter, OpenAI or Anthropic
python bot.py --dry-run          # print the Discord message instead of posting
python bot.py                    # post once
python bot.py --loop 30          # post every 30 minutes
```

## Options (flag / env var)

| Flag | Env | Default | Meaning |
|---|---|---|---|
| `--picks` | `NUM_PICKS` | 5 | Picks per post |
| `--horizon` | `HORIZON_HOURS` | 30 | Crypto/commodity markets closing within N hours |
| `--min-volume` | `MIN_VOLUME_24H` | 50 | Min 24h contracts traded |
| `--per-event` | `STRIKES_PER_EVENT` | 3 | Strikes per crypto/commodity event sent to the AI |
| `--sports-series` | `SPORTS_SERIES` | 200 | Most-traded sports series to scan (0 = no sports) |
| `--sports-horizon` | `SPORTS_HORIZON_HOURS` | 36 | Games finishing within N hours |
| `--sports-min-hours` | `SPORTS_MIN_HOURS` | 2.5 | Skip games finishing sooner (likely in progress) |
| `--sports-min-volume` | `SPORTS_MIN_VOLUME_24H` | 300 | Min 24h contracts traded for sports markets |
| `--sports-rows` | `SPORTS_CANDIDATES` | 30 | Sports markets sent to the AI (keeps free-tier token limits) |
| `--min-each` | `MIN_PICKS_PER_GROUP` | 2 | At least N sports and N crypto/commodity picks per post |
| `--repeat-hours` | `REPEAT_COOLDOWN_HOURS` | 24 | Don't re-post a market picked within N hours |
| `--loop` | `INTERVAL_MINUTES` | 0 | Repeat every N minutes (0 = once) |
| | `AI_MODEL` | per provider | Override model |
| | `SERIES` | built-in list | Comma-separated Kalshi series tickers |

## Scheduled runs (GitHub Actions)

`.github/workflows/picks.yml` runs every 30 minutes (at :07 and :37) and caches `state.json` between runs so picks don't repeat.
On Groq's free tier it uses `openai/gpt-oss-120b` and falls back to `openai/gpt-oss-20b` if the daily quota runs out. Add repo secrets `DISCORD_WEBHOOK_URL` and `AI_API_KEY`
(Settings → Secrets and variables → Actions). Trigger manually from the Actions tab.

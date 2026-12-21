# Kalshi AI Picks Bot

Scans open Kalshi crypto & commodities markets (BTC, ETH, SOL, XRP, DOGE, gold, silver, WTI, Brent, natgas, copper),
adds live underlying prices, asks an LLM for the best mispriced YES/NO picks, and posts them to a Discord channel.

Not financial advice. The bot only posts picks; it never trades.

## Setup

```bash
pip install -r requirements.txt
export DISCORD_WEBHOOK_URL=...   # Discord channel → Edit → Integrations → Webhooks
export AI_API_KEY=...            # Gemini (AIza…, free), Groq (gsk_…, free), OpenRouter, OpenAI or Anthropic
python bot.py --dry-run          # print the Discord message instead of posting
python bot.py                    # post once
python bot.py --loop 240         # post every 4 hours
```

## Options (flag / env var)

| Flag | Env | Default | Meaning |
|---|---|---|---|
| `--picks` | `NUM_PICKS` | 5 | Max picks per post |
| `--horizon` | `HORIZON_HOURS` | 30 | Only markets closing within N hours |
| `--min-volume` | `MIN_VOLUME_24H` | 50 | Min 24h contracts traded |
| `--min-edge` | `MIN_EDGE` | 0.03 | Min AI edge in dollars ($0.03 = 3¢) |
| `--loop` | `INTERVAL_MINUTES` | 0 | Repeat every N minutes (0 = once) |
| | `AI_MODEL` | per provider | Override model |
| | `SERIES` | built-in list | Comma-separated Kalshi series tickers |

## Scheduled runs (GitHub Actions)

`.github/workflows/picks.yml` runs at 8am & 3pm ET. Add repo secrets `DISCORD_WEBHOOK_URL` and `AI_API_KEY`
(Settings → Secrets and variables → Actions). Trigger manually from the Actions tab.

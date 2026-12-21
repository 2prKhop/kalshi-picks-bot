# Kalshi AI Picks Bot

Every 15 minutes, posts up to 5 plain-English picks to a Discord channel, with the bot's running win rate (graded from Kalshi's settled results), from:

- **15-minute crypto & commodity markets** (BTC, ETH, SOL, XRP, DOGE, gold, silver, oil, natgas, copper, ...,
  discovered automatically). The bot reads the live price from Kalshi's own settlement feed and only picks the side
  that both the market price and a price model favour (in a backtest of 400+ settled windows these won ~80% of the
  time; long shots won 17-32%). Prices are re-checked right before posting, 2-5 minutes into a window.
- **Sports** (in the post on the hour) game-winner markets for NFL, NBA, NHL, MLB, college, WNBA and major soccer leagues, with
  real records, home/away and sportsbook lines from ESPN so the AI doesn't rely on out-of-date memory. Only the
  sportsbook favourite is picked, priced 50-85c.

The AI (free Groq by default) picks and explains them; markets picked in the last 24h are skipped.

Not financial advice. The bot only posts picks; it never trades.

## Setup

```bash
pip install -r requirements.txt
export DISCORD_WEBHOOK_URL=...   # Discord channel → Edit → Integrations → Webhooks
export AI_API_KEY=...            # Gemini (AIza…, free), Groq (gsk_…, free), OpenRouter, OpenAI or Anthropic
python bot.py --dry-run          # print the Discord message instead of posting
python bot.py                    # post once
python bot.py --loop 15          # post every 15 minutes
```

## Options (flag / env var)

| Flag | Env | Default | Meaning |
|---|---|---|---|
| `--picks` | `NUM_PICKS` | 5 | Picks per post |
| `--window-start` | `WINDOW_START_MIN` | 2 | Post no earlier than N min into a 15-minute window |
| `--window-end` | `WINDOW_END_MIN` | 8 | If later than N min into a window, wait for the next one |
| `--min-minutes-left` | `MIN_MINUTES_LEFT` | 4 | Skip 15-minute markets with less time left |
| `--no-wait` | | | Post immediately instead of lining up with a window |
| `--sports-series` | `SPORTS_SERIES` | 200 | Most-traded sports series to scan (0 = no sports) |
| `--sports-horizon` | `SPORTS_HORIZON_HOURS` | 36 | Games finishing within N hours |
| `--sports-min-hours` | `SPORTS_MIN_HOURS` | 2.5 | Skip games finishing sooner (likely in progress) |
| `--sports-min-volume` | `SPORTS_MIN_VOLUME_24H` | 300 | Min 24h contracts traded for sports markets |
| `--sports-rows` | `SPORTS_CANDIDATES` | 30 | Sports markets sent to the AI (keeps free-tier token limits) |
| `--min-each` | `MIN_PICKS_PER_GROUP` | 2 | At least N sports and N crypto/commodity picks per post |
| `--repeat-hours` | `REPEAT_COOLDOWN_HOURS` | 24 | Don't re-post a market picked within N hours |
| `--loop` | `INTERVAL_MINUTES` | 0 | Repeat every N minutes (0 = once) |
| | `AI_MODEL` | per provider | Override model |

## Scheduled runs (GitHub Actions)

`.github/workflows/picks.yml` runs the bot in a loop that posts once per 15-minute window (sports join at :00) for about 5.5 hours, then starts the next run itself, because GitHub's cron scheduler is unreliable. An hourly cron restarts the chain if it ever stops. To stop the bot, disable the workflow on the Actions tab. `state.json` (posted markets and the win/loss record) is cached between runs.
On Groq's free tier it uses `openai/gpt-oss-120b` and falls back to `openai/gpt-oss-20b` if the daily quota runs out. Add repo secrets `DISCORD_WEBHOOK_URL` and `AI_API_KEY`
(Settings → Secrets and variables → Actions). Trigger manually from the Actions tab.

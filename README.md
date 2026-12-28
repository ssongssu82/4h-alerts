# 4H offset engulfing alerts

Phone alerts for Chris's 4h engulfing strategy. Runs on GitHub Actions, so no computer needs to be on.

## What it does
- Every 30 min (Sun–Fri, at :14 and :44 UTC) it downloads 30-minute candles from Yahoo Finance (~10 min delayed).
- Builds 8 versions of the 4h chart, starting 17:00, 17:30, 18:00 ... 20:30 Central.
- Signal rule:
  - **Bullish:** the 4h candle sweeps the prior candle's low and closes above the prior candle's body.
  - **Bearish:** sweeps the prior high and closes below the prior body.
  - Prior candle can be either colour.
- Sends a notification to the **ntfy** app with a chart picture of that 4h version (signal candle outlined, yellow = swept level, blue = prior body) and an "Open Yahoo chart" button.

## Markets
MES, MNQ, M2K, MCL, MGC (Yahoo symbols MES=F, MNQ=F, M2K=F, MCL=F, MGC=F). Edit `MARKETS` in `alert_scanner.py`.

## Accounts
- GitHub: `ssongssu82` (sign in yourself; no passwords are stored in this repo).
- ntfy topic: `chris4h-0abb3d88cc`. Subscribe to it in the ntfy app. The topic name works like a password: anyone who knows it can read or send alerts, so don't share it.

## Files
- `alert_scanner.py`: the scanner. `python3 alert_scanner.py --test` sends the latest real signal as a test.
- `.github/workflows/alerts.yml`: schedule, matplotlib install, test step, saves `state.json`.
- `state.json`: alerts already sent, so nothing is sent twice. Written by the bot.

## How to use
- **Test:** Actions → 4H alerts → Run workflow. Sends the most recent real engulfing with its chart.
- **Pause:** Actions → 4H alerts → ⋯ → Disable workflow.
- **Edit:** open a file on GitHub → pencil icon → Commit changes.

## Notes
- Free TradingView only shows D/W/M for CME futures, so the button opens Yahoo instead.
- ntfy deletes attached pictures after a few hours.
- Uses about 1,300–1,500 of GitHub's 2,000 free Action minutes per month.
- `ALERT_WINDOW_H` (6 h) is how far back a missed signal is still sent.

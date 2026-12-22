# Gold/Silver Ratio Monitor

Zero-dependency Python script + GitHub Actions workflow that checks Yahoo Finance futures (`GC=F` / `SI=F`) every hour and emails you when the gold-to-silver ratio reaches **95.0+**.

## How it works
- Fetches `GC=F` (Gold) and `SI=F` (Silver) from Yahoo Finance (`query1`, with automatic fallback to `query2`).
- Computes `gold_price / silver_price`.
- Uses **hysteresis** stored in `state.json` so you don't get spammed:
  - Sends **one** email when the ratio hits **`>= 95.0`**.
  - Stays silent while it remains elevated.
  - Resets automatically when it drops below **`94.0`**, re-arming alerts for the next spike.
- Commits `state.json` back to the repository **only when the alert state changes**.
- Includes timestamps in both **UTC** and **IST**.

## Setup (GitHub Actions)

### 1. Push this repository to GitHub
Create a GitHub repository (private is recommended) and push these files to the default branch.

### 2. Add Repository Secrets
Go to **Settings → Secrets and variables → Actions → New repository secret** and add:

| Secret | Required | Example / Notes |
| --- | --- | --- |
| `SMTP_USERNAME` | Yes | Your sender email (e.g. `you@gmail.com`) |
| `SMTP_PASSWORD` | Yes | For Gmail, create a 16-character **App Password** (requires 2-Step Verification) |
| `ALERT_EMAIL_TO` | No | Recipient email (comma-separated for multiple). Defaults to `SMTP_USERNAME` |
| `SMTP_HOST` | No | Defaults to `smtp.gmail.com` |
| `SMTP_PORT` | No | Defaults to `465` (SSL). Also supports `587` (STARTTLS) |
| `ALERT_EMAIL_FROM` | No | Custom `From` header. Defaults to `SMTP_USERNAME` |

> **Gmail note:** Use an [App Password](https://myaccount.google.com/apppasswords), not your normal Gmail login password.

### 3. Test it
1. Open the **Actions** tab → **Check Gold/Silver Ratio**.
2. Click **Run workflow**.
3. Check **Send a test email immediately** and run it.
4. Confirm you receive the `[TEST]` email (check spam folder on the first run just in case).

## Local testing
```bash
# Run unit tests
python3 -m unittest discover -s tests -v

# Live dry run (fetches current prices, sends no email, modifies nothing)
python3 monitor.py --dry-run
```

## Customization
- **Schedule:** Edit the `cron` expression in `.github/workflows/check-ratio.yml` (default: `0 * * * *`, every hour).
- **Thresholds:** Edit `RATIO_THRESHOLD` (default `95.0`) and `RATIO_RESET_THRESHOLD` (default `94.0`) in `.github/workflows/check-ratio.yml`.

## Good to know
- Yahoo Finance futures (`GC=F` / `SI=F`) are free, unofficial, and may be slightly delayed; international USD ratio can also differ slightly from domestic Indian MCX ratios due to duties and taxes.
- If no alert state change occurs for 45 days, the workflow automatically pushes an empty keepalive commit (`[skip ci]`) so GitHub does not auto-disable the schedule after 60 days of inactivity.

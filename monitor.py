#!/usr/bin/env python3
"""Fetch gold/silver futures prices from Yahoo Finance and email on threshold crossing."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import json
import math
import os
from pathlib import Path
import smtplib
import ssl
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

GOLD_SYMBOL = "GC=F"
SILVER_SYMBOL = "SI=F"
YAHOO_HOSTS = (
    "https://query1.finance.yahoo.com",
    "https://query2.finance.yahoo.com",
)
IST = timezone(timedelta(hours=5, minutes=30), name="IST")
USER_AGENT = "Mozilla/5.0 (compatible; gold-silver-ratio-monitor/1.0)"
DEFAULT_STATE_PATH = Path(__file__).resolve().parent / "state.json"


@dataclass(frozen=True)
class PriceQuote:
    symbol: str
    price: float
    currency: str
    market_time: int | None


@dataclass(frozen=True)
class EmailConfig:
    host: str
    port: int
    username: str
    password: str
    recipients: list[str]
    from_address: str


def parse_yahoo_chart(payload: dict[str, Any], symbol: str) -> PriceQuote:
    """Extract the latest valid price from a Yahoo Finance v8 chart response."""
    chart = payload.get("chart")
    if not isinstance(chart, dict):
        raise ValueError(f"Malformed Yahoo Finance response for {symbol}: missing 'chart'")

    error = chart.get("error")
    if error:
        raise ValueError(f"Yahoo Finance error for {symbol}: {error}")

    results = chart.get("result")
    if not isinstance(results, list) or not results:
        raise ValueError(f"No chart result returned for {symbol}")

    entry = results[0]
    meta = entry.get("meta") or {}
    price = meta.get("regularMarketPrice")

    if price is None:
        indicators = entry.get("indicators") or {}
        quotes = indicators.get("quote") or []
        closes = quotes[0].get("close") if quotes else None
        if isinstance(closes, list):
            for value in reversed(closes):
                if value is not None:
                    price = value
                    break

    if not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
        raise ValueError(f"Invalid price for {symbol}: {price!r}")

    market_time = meta.get("regularMarketTime")
    if not isinstance(market_time, int):
        market_time = None

    return PriceQuote(
        symbol=symbol,
        price=float(price),
        currency=str(meta.get("currency") or "USD"),
        market_time=market_time,
    )


def fetch_yahoo_quote(
    symbol: str,
    timeout: int = 15,
    hosts: tuple[str, ...] = YAHOO_HOSTS,
) -> PriceQuote:
    """Fetch a quote from Yahoo Finance, falling back across mirror hosts."""
    encoded = quote(symbol, safe="")
    errors: list[str] = []

    for host in hosts:
        url = f"{host}/v8/finance/chart/{encoded}?interval=1d&range=5d"
        req = Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            return parse_yahoo_chart(payload, symbol)
        except (HTTPError, URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            errors.append(f"{host}: {exc}")

    raise RuntimeError(f"Failed to fetch {symbol} from Yahoo Finance ({'; '.join(errors)})")


def compute_ratio(gold_price: float, silver_price: float) -> float:
    """Calculate the gold-to-silver price ratio."""
    if not math.isfinite(gold_price) or gold_price <= 0:
        raise ValueError(f"Gold price must be positive and finite, got {gold_price!r}")
    if not math.isfinite(silver_price) or silver_price <= 0:
        raise ValueError(f"Silver price must be positive and finite, got {silver_price!r}")
    return gold_price / silver_price


def load_state(path: Path) -> dict[str, Any]:
    """Load persisted alert state, defaulting to unalerted if missing."""
    if not path.exists():
        return {"alerted": False, "last_alert_at": None, "last_alert_ratio": None}
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"State file {path} must contain a JSON object")
    return {
        "alerted": bool(data.get("alerted", False)),
        "last_alert_at": data.get("last_alert_at"),
        "last_alert_ratio": data.get("last_alert_ratio"),
    }


def save_state(path: Path, state: dict[str, Any]) -> None:
    """Write alert state to disk as formatted JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def evaluate_state(
    state: dict[str, Any],
    ratio: float,
    threshold: float,
    reset_threshold: float,
    now_iso: str,
) -> tuple[bool, bool, dict[str, Any]]:
    """Apply hysteresis to decide whether to alert and whether state changed.

    Returns (should_send_alert, state_changed, next_state).
    """
    if reset_threshold > threshold:
        raise ValueError(
            f"reset_threshold ({reset_threshold}) cannot exceed threshold ({threshold})"
        )

    currently_alerted = bool(state.get("alerted", False))
    next_state = dict(state)

    if ratio >= threshold and not currently_alerted:
        next_state["alerted"] = True
        next_state["last_alert_at"] = now_iso
        next_state["last_alert_ratio"] = round(ratio, 4)
        return True, True, next_state

    if ratio < reset_threshold and currently_alerted:
        next_state["alerted"] = False
        return False, True, next_state

    return False, False, next_state


def load_email_config(env: dict[str, str] | None = None) -> EmailConfig:
    """Load SMTP settings from environment variables."""
    source = env if env is not None else os.environ
    host = source.get("SMTP_HOST", "").strip() or "smtp.gmail.com"
    port_raw = source.get("SMTP_PORT", "").strip() or "465"
    try:
        port = int(port_raw)
    except ValueError as exc:
        raise ValueError(f"SMTP_PORT must be an integer, got {port_raw!r}") from exc

    username = source.get("SMTP_USERNAME", "").strip()
    password = source.get("SMTP_PASSWORD", "")
    if not username or not password:
        raise ValueError("SMTP_USERNAME and SMTP_PASSWORD must be set to send email")

    recipients_raw = source.get("ALERT_EMAIL_TO", "").strip() or username
    recipients = [addr.strip() for addr in recipients_raw.split(",") if addr.strip()]
    if not recipients:
        raise ValueError("ALERT_EMAIL_TO must contain at least one email address")

    from_address = source.get("ALERT_EMAIL_FROM", "").strip() or username
    return EmailConfig(
        host=host,
        port=port,
        username=username,
        password=password,
        recipients=recipients,
        from_address=from_address,
    )


def format_timestamp(ts: int | None) -> str:
    """Format a UNIX timestamp in UTC and IST, or return 'N/A'."""
    if ts is None:
        return "N/A"
    dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
    dt_ist = dt_utc.astimezone(IST)
    return f"{dt_utc.strftime('%Y-%m-%d %H:%M UTC')} / {dt_ist.strftime('%Y-%m-%d %H:%M IST')}"


def build_email_message(
    config: EmailConfig,
    gold: PriceQuote,
    silver: PriceQuote,
    ratio: float,
    threshold: float,
    reset_threshold: float,
    checked_at: datetime,
    is_test: bool = False,
) -> EmailMessage:
    """Compose plain-text and HTML alert email."""
    prefix = "[TEST] " if is_test else ""
    subject = f"{prefix}Gold/Silver Ratio Alert: {ratio:.2f} (threshold {threshold:.2f})"
    checked_utc = checked_at.astimezone(timezone.utc)
    checked_ist = checked_at.astimezone(IST)
    checked_str = f"{checked_utc.strftime('%Y-%m-%d %H:%M UTC')} / {checked_ist.strftime('%Y-%m-%d %H:%M IST')}"

    intro = (
        "This is a test email from your Gold/Silver Ratio Monitor."
        if is_test
        else f"The gold-to-silver ratio has reached {ratio:.2f}, at or above your alert threshold of {threshold:.2f}."
    )
    rearm_note = (
        f"Future live alerts will pause while the ratio stays elevated and re-arm "
        f"once it drops below {reset_threshold:.2f}."
    )

    plain_body = "\n".join(
        [
            intro,
            "",
            f"Gold/Silver Ratio : {ratio:.2f}",
            f"Gold ({gold.symbol})      : {gold.price:,.2f} {gold.currency}/oz",
            f"Silver ({silver.symbol})    : {silver.price:,.2f} {silver.currency}/oz",
            f"Alert Threshold   : {threshold:.2f}",
            f"Reset Threshold   : {reset_threshold:.2f}",
            f"Checked At        : {checked_str}",
            f"Gold Quote Time   : {format_timestamp(gold.market_time)}",
            f"Silver Quote Time : {format_timestamp(silver.market_time)}",
            "",
            rearm_note,
            "",
            "Source: Yahoo Finance futures (GC=F / SI=F). Quotes may be delayed.",
        ]
    )

    html_body = f"""\
<html>
  <body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: #1f2937; line-height: 1.5;">
    <h2 style="margin-bottom: 8px;">{prefix}Gold/Silver Ratio: {ratio:.2f}</h2>
    <p style="margin-top: 0;">{intro}</p>
    <table style="border-collapse: collapse; margin: 16px 0; font-size: 14px;">
      <tr><td style="padding: 6px 14px 6px 0; color: #6b7280;">Ratio</td><td style="padding: 6px 0; font-weight: 600;">{ratio:.2f}</td></tr>
      <tr><td style="padding: 6px 14px 6px 0; color: #6b7280;">Gold ({gold.symbol})</td><td style="padding: 6px 0;">{gold.price:,.2f} {gold.currency}/oz</td></tr>
      <tr><td style="padding: 6px 14px 6px 0; color: #6b7280;">Silver ({silver.symbol})</td><td style="padding: 6px 0;">{silver.price:,.2f} {silver.currency}/oz</td></tr>
      <tr><td style="padding: 6px 14px 6px 0; color: #6b7280;">Alert / Reset</td><td style="padding: 6px 0;">{threshold:.2f} / {reset_threshold:.2f}</td></tr>
      <tr><td style="padding: 6px 14px 6px 0; color: #6b7280;">Checked At</td><td style="padding: 6px 0;">{checked_str}</td></tr>
    </table>
    <p style="font-size: 13px; color: #4b5563;">{rearm_note}</p>
    <p style="font-size: 12px; color: #6b7280;">Source: Yahoo Finance futures (GC=F / SI=F). Quotes may be delayed.</p>
  </body>
</html>
"""

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = config.from_address
    msg["To"] = ", ".join(config.recipients)
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")
    return msg


def send_email(config: EmailConfig, message: EmailMessage, timeout: int = 20) -> None:
    """Send an email over SSL (port 465) or STARTTLS (other ports such as 587)."""
    context = ssl.create_default_context()
    if config.port == 465:
        with smtplib.SMTP_SSL(config.host, config.port, timeout=timeout, context=context) as smtp:
            smtp.login(config.username, config.password)
            smtp.send_message(message)
    else:
        with smtplib.SMTP(config.host, config.port, timeout=timeout) as smtp:
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
            smtp.login(config.username, config.password)
            smtp.send_message(message)


def write_step_summary(lines: list[str]) -> None:
    """Append Markdown lines to GitHub Actions step summary when available."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Monitor the gold-to-silver ratio and send email alerts.")
    parser.add_argument(
        "--threshold",
        type=float,
        default=float(os.environ.get("RATIO_THRESHOLD", "95.0")),
        help="Alert threshold for gold/silver ratio (default: 95.0).",
    )
    parser.add_argument(
        "--reset-threshold",
        type=float,
        default=float(os.environ.get("RATIO_RESET_THRESHOLD", "94.0")),
        help="Ratio must drop below this value to re-arm alerts (default: 94.0).",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=Path(os.environ.get("STATE_FILE", str(DEFAULT_STATE_PATH))),
        help="Path to persisted alert state JSON.",
    )
    parser.add_argument(
        "--send-test-email",
        action="store_true",
        default=os.environ.get("SEND_TEST_EMAIL", "").lower() in ("1", "true", "yes"),
        help="Send a test email immediately without modifying alert state.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch prices and evaluate alert logic without sending email or updating state.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.reset_threshold > args.threshold:
        print(
            f"Error: reset threshold ({args.reset_threshold}) cannot exceed threshold ({args.threshold}).",
            file=sys.stderr,
        )
        return 2

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat(timespec="seconds")

    gold = fetch_yahoo_quote(GOLD_SYMBOL)
    silver = fetch_yahoo_quote(SILVER_SYMBOL)
    ratio = compute_ratio(gold.price, silver.price)

    state = load_state(args.state_file)
    should_alert, state_changed, next_state = evaluate_state(
        state=state,
        ratio=ratio,
        threshold=args.threshold,
        reset_threshold=args.reset_threshold,
        now_iso=now_iso,
    )

    print(f"Gold ({gold.symbol}): {gold.price:,.2f} {gold.currency}/oz")
    print(f"Silver ({silver.symbol}): {silver.price:,.2f} {silver.currency}/oz")
    print(f"Gold/Silver Ratio: {ratio:.2f} (threshold: {args.threshold:.2f}, reset: {args.reset_threshold:.2f})")
    print(f"Previous alerted state: {state['alerted']}")

    action = "No email sent"
    if args.send_test_email:
        if args.dry_run:
            action = "Dry run: would send TEST email (state unchanged)"
        else:
            config = load_email_config()
            msg = build_email_message(
                config=config,
                gold=gold,
                silver=silver,
                ratio=ratio,
                threshold=args.threshold,
                reset_threshold=args.reset_threshold,
                checked_at=now,
                is_test=True,
            )
            send_email(config, msg)
            action = f"Sent TEST email to {', '.join(config.recipients)} (state unchanged)"
    elif should_alert:
        if args.dry_run:
            action = f"Dry run: would send ALERT email and set alerted=true"
        else:
            config = load_email_config()
            msg = build_email_message(
                config=config,
                gold=gold,
                silver=silver,
                ratio=ratio,
                threshold=args.threshold,
                reset_threshold=args.reset_threshold,
                checked_at=now,
                is_test=False,
            )
            send_email(config, msg)
            save_state(args.state_file, next_state)
            action = f"Sent ALERT email to {', '.join(config.recipients)} and saved alerted=true"
    elif state_changed:
        if args.dry_run:
            action = "Dry run: ratio dropped below reset threshold; would set alerted=false"
        else:
            save_state(args.state_file, next_state)
            action = "Ratio dropped below reset threshold; reset alerted=false"
    elif ratio >= args.threshold and state["alerted"]:
        action = "Ratio still >= threshold, but alert already sent (waiting for reset)"

    print(f"Action: {action}")
    write_step_summary(
        [
            "### Gold/Silver Ratio Check",
            f"- **Ratio:** `{ratio:.2f}` (alert `>= {args.threshold:.2f}`, reset `< {args.reset_threshold:.2f}`)",
            f"- **Gold (`{gold.symbol}`):** `{gold.price:,.2f} {gold.currency}/oz`",
            f"- **Silver (`{silver.symbol}`):** `{silver.price:,.2f} {silver.currency}/oz`",
            f"- **Checked:** {format_timestamp(int(now.timestamp()))}",
            f"- **Action:** {action}",
        ]
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

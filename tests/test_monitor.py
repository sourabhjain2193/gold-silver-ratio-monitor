"""Unit tests for monitor.py."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import monitor


def make_yahoo_payload(price: float | None, currency: str = "USD", market_time: int = 1700000000, closes=None):
    return {
        "chart": {
            "result": [
                {
                    "meta": {
                        "regularMarketPrice": price,
                        "currency": currency,
                        "regularMarketTime": market_time,
                    },
                    "indicators": {
                        "quote": [{"close": closes if closes is not None else []}],
                    },
                }
            ],
            "error": None,
        }
    }


class ParseYahooChartTests(unittest.TestCase):
    def test_parses_regular_market_price(self):
        quote = monitor.parse_yahoo_chart(make_yahoo_payload(3605.3), "GC=F")
        self.assertEqual(quote.symbol, "GC=F")
        self.assertAlmostEqual(quote.price, 3605.3)
        self.assertEqual(quote.currency, "USD")
        self.assertEqual(quote.market_time, 1700000000)

    def test_falls_back_to_last_non_null_close(self):
        payload = make_yahoo_payload(None, closes=[40.1, 41.25, None])
        quote = monitor.parse_yahoo_chart(payload, "SI=F")
        self.assertAlmostEqual(quote.price, 41.25)

    def test_rejects_yahoo_error(self):
        payload = {"chart": {"result": None, "error": {"code": "Not Found"}}}
        with self.assertRaises(ValueError):
            monitor.parse_yahoo_chart(payload, "BAD")

    def test_rejects_invalid_price(self):
        with self.assertRaises(ValueError):
            monitor.parse_yahoo_chart(make_yahoo_payload(0), "SI=F")
        with self.assertRaises(ValueError):
            monitor.parse_yahoo_chart(make_yahoo_payload(None, closes=[None]), "SI=F")


class RatioAndHysteresisTests(unittest.TestCase):
    def test_compute_ratio(self):
        self.assertAlmostEqual(monitor.compute_ratio(3800.0, 40.0), 95.0)
        with self.assertRaises(ValueError):
            monitor.compute_ratio(3800.0, 0.0)

    def test_below_threshold_does_not_alert(self):
        state = {"alerted": False, "last_alert_at": None, "last_alert_ratio": None}
        should_alert, changed, next_state = monitor.evaluate_state(state, 87.5, 95.0, 94.0, "2026-12-22T12:00:00+00:00")
        self.assertFalse(should_alert)
        self.assertFalse(changed)
        self.assertFalse(next_state["alerted"])

    def test_crossing_threshold_triggers_once_then_resets_with_hysteresis(self):
        state = {"alerted": False, "last_alert_at": None, "last_alert_ratio": None}

        # Crosses 95.0 -> alert!
        should_alert, changed, state = monitor.evaluate_state(state, 95.0, 95.0, 94.0, "2026-12-22T12:00:00+00:00")
        self.assertTrue(should_alert)
        self.assertTrue(changed)
        self.assertTrue(state["alerted"])
        self.assertEqual(state["last_alert_ratio"], 95.0)

        # Still above 95.0 -> no duplicate alert
        should_alert, changed, state = monitor.evaluate_state(state, 97.2, 95.0, 94.0, "2026-12-22T13:00:00+00:00")
        self.assertFalse(should_alert)
        self.assertFalse(changed)
        self.assertTrue(state["alerted"])

        # Dips between reset and alert (94.5) -> stays armed/alerted
        should_alert, changed, state = monitor.evaluate_state(state, 94.5, 95.0, 94.0, "2026-12-22T14:00:00+00:00")
        self.assertFalse(should_alert)
        self.assertFalse(changed)
        self.assertTrue(state["alerted"])

        # Drops below 94.0 -> resets state without sending email
        should_alert, changed, state = monitor.evaluate_state(state, 93.9, 95.0, 94.0, "2026-12-22T15:00:00+00:00")
        self.assertFalse(should_alert)
        self.assertTrue(changed)
        self.assertFalse(state["alerted"])

        # Crosses 95.0 again -> alerts again!
        should_alert, changed, state = monitor.evaluate_state(state, 95.4, 95.0, 94.0, "2026-12-22T16:00:00+00:00")
        self.assertTrue(should_alert)
        self.assertTrue(changed)
        self.assertTrue(state["alerted"])

    def test_invalid_thresholds_raise(self):
        with self.assertRaises(ValueError):
            monitor.evaluate_state({"alerted": False}, 95.0, 94.0, 95.0, "2026-12-22T12:00:00+00:00")


class EmailAndIntegrationTests(unittest.TestCase):
    def test_load_email_config_defaults_and_multiple_recipients(self):
        cfg = monitor.load_email_config(
            {
                "SMTP_USERNAME": "sender@gmail.com",
                "SMTP_PASSWORD": "app-password",
                "ALERT_EMAIL_TO": "a@example.com, b@example.com",
            }
        )
        self.assertEqual(cfg.host, "smtp.gmail.com")
        self.assertEqual(cfg.port, 465)
        self.assertEqual(cfg.recipients, ["a@example.com", "b@example.com"])
        self.assertEqual(cfg.from_address, "sender@gmail.com")

    def test_load_email_config_requires_credentials(self):
        with self.assertRaises(ValueError):
            monitor.load_email_config({})

    def test_send_email_uses_ssl_on_465_and_starttls_on_587(self):
        gold = monitor.PriceQuote("GC=F", 3800.0, "USD", 1700000000)
        silver = monitor.PriceQuote("SI=F", 40.0, "USD", 1700000000)
        now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)

        cfg_ssl = monitor.EmailConfig("smtp.gmail.com", 465, "u", "p", ["to@example.com"], "u")
        msg = monitor.build_email_message(cfg_ssl, gold, silver, 95.0, 95.0, 94.0, now)
        self.assertIn("95.00", msg["Subject"])

        with patch("monitor.smtplib.SMTP_SSL") as mock_ssl:
            smtp_inst = MagicMock()
            mock_ssl.return_value.__enter__.return_value = smtp_inst
            monitor.send_email(cfg_ssl, msg)
            smtp_inst.login.assert_called_once_with("u", "p")
            smtp_inst.send_message.assert_called_once_with(msg)

        cfg_tls = monitor.EmailConfig("smtp.gmail.com", 587, "u", "p", ["to@example.com"], "u")
        with patch("monitor.smtplib.SMTP") as mock_smtp:
            smtp_inst = MagicMock()
            mock_smtp.return_value.__enter__.return_value = smtp_inst
            monitor.send_email(cfg_tls, msg)
            smtp_inst.starttls.assert_called_once()
            smtp_inst.login.assert_called_once_with("u", "p")
            smtp_inst.send_message.assert_called_once_with(msg)

    def test_main_does_not_mark_alerted_when_email_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state_path.write_text(json.dumps({"alerted": False, "last_alert_at": None, "last_alert_ratio": None}))

            quotes = [
                monitor.PriceQuote("GC=F", 3840.0, "USD", 1700000000),
                monitor.PriceQuote("SI=F", 40.0, "USD", 1700000000),
            ]
            env = {"SMTP_USERNAME": "u@example.com", "SMTP_PASSWORD": "secret"}
            with (
                patch("monitor.fetch_yahoo_quote", side_effect=quotes),
                patch.dict("os.environ", env, clear=False),
                patch("monitor.send_email", side_effect=RuntimeError("SMTP boom")),
            ):
                with self.assertRaises(RuntimeError):
                    monitor.main(["--state-file", str(state_path)])

            saved = json.loads(state_path.read_text())
            self.assertFalse(saved["alerted"])

    def test_main_sends_test_email_without_changing_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            initial = {"alerted": False, "last_alert_at": None, "last_alert_ratio": None}
            state_path.write_text(json.dumps(initial))

            quotes = [
                monitor.PriceQuote("GC=F", 3600.0, "USD", 1700000000),
                monitor.PriceQuote("SI=F", 40.0, "USD", 1700000000),
            ]
            env = {"SMTP_USERNAME": "u@example.com", "SMTP_PASSWORD": "secret"}
            with (
                patch("monitor.fetch_yahoo_quote", side_effect=quotes),
                patch.dict("os.environ", env, clear=False),
                patch("monitor.send_email") as mock_send,
            ):
                rc = monitor.main(["--state-file", str(state_path), "--send-test-email"])

            self.assertEqual(rc, 0)
            mock_send.assert_called_once()
            sent_msg = mock_send.call_args.args[1]
            self.assertTrue(sent_msg["Subject"].startswith("[TEST]"))
            self.assertEqual(json.loads(state_path.read_text()), initial)

    def test_main_dry_run_never_sends_or_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            initial = {"alerted": False, "last_alert_at": None, "last_alert_ratio": None}
            state_path.write_text(json.dumps(initial))

            quotes = [
                monitor.PriceQuote("GC=F", 3900.0, "USD", 1700000000),
                monitor.PriceQuote("SI=F", 40.0, "USD", 1700000000),
            ]
            with (
                patch("monitor.fetch_yahoo_quote", side_effect=quotes),
                patch("monitor.send_email") as mock_send,
            ):
                rc = monitor.main(["--state-file", str(state_path), "--dry-run"])

            self.assertEqual(rc, 0)
            mock_send.assert_not_called()
            self.assertEqual(json.loads(state_path.read_text()), initial)


if __name__ == "__main__":
    unittest.main()

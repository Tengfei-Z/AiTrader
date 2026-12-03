"""HTTP validation for the read-only ICT preview."""

from datetime import date, timedelta
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from ...backtest.ict import LONG, MINUTE, Setup, Signal
from ...backtest.mentorship import local_ms
from ...backtest.replay import Order, Position
from ...backtest.silver_bullet import SilverBulletReplay
from ..main import app


class ICTPreviewTests(TestCase):
    def setUp(self) -> None:
        day = date(2026, 1, 12)
        start = local_ms(day)
        warmup = local_ms(day - timedelta(days=1))
        self.payload = {
            "start_ms": start,
            "equity_usdt": "18",
            "instrument": {"instId": "BTC-USDT-SWAP", "tickSz": "0.1", "lotSz": "0.01",
                           "minSz": "0.01", "ctVal": "0.01", "ctMult": "1"},
            "cross_tiers": [{"instFamily": "BTC-USDT", "maxSz": "340000", "maxLever": "10", "imr": "0.1"}],
            "candles": [[ts, "95000.0", "95000.1", "94999.9", "95000.0", "1"]
                        for ts in range(warmup, start + 3 * MINUTE, MINUTE)],
        }
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_no_signal_leaves_paper_state_flat(self) -> None:
        with (
            patch("agent.llm.api.analysis.strategy_analyzer.analyze", side_effect=AssertionError("LLM called")),
            patch("agent.core.okx_client.async_http_client", side_effect=AssertionError("Exchange called")),
        ):
            response = self.client.post("/analysis/ict-preview", json=self.payload)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["mode"], "paper_replay")
        self.assertEqual(data["profile"], "structural-stop-10x")
        self.assertEqual(data["leverage"], "5")
        self.assertEqual(data["as_of_ms"], self.payload["start_ms"] + 3 * MINUTE)
        self.assertEqual(data["marked_equity_usdt"], "18")
        self.assertEqual(data["fills"], 0)
        self.assertIsNone(data["active"])
        self.assertFalse(data["funding_input_supplied"])
        self.assertFalse(data["monthly_target_locked"])
        self.assertEqual(data["monthly_targets"]["minimum_openings"], 30)
        self.assertEqual(data["monthly_targets"]["minimum_net_return"], "0.30")
        self.assertEqual(data["monthly_targets"]["floor_net_return"], "0.15")
        self.assertEqual(data["monthly_targets"]["full_months"], 0)
        self.assertEqual(data["monthly_equity"][0]["net_return"], "0")

    def test_preview_exposes_structure_exit_until_next_open(self) -> None:
        start = self.payload["start_ms"]
        next_open = self.payload["candles"][-1][0] + MINUTE
        update_strategy = SilverBulletReplay.update_strategy

        def schedule_exit(replay, bar, enabled, busy_at_open):
            update_strategy(replay, bar, enabled, busy_at_open)
            if bar.ts + MINUTE != next_open:
                return
            details = {"entry_window": "london", "entry_deadline_ms": next_open + MINUTE,
                       "position_deadline_ms": next_open + 60 * MINUTE}
            setup = Setup(LONG, None, 952_000, 948_000, 950_000, 948_000, 952_000)
            signal = Signal(setup, start, 949_900, 950_000, 950_000, model_details=details)
            order = Order(signal, Decimal("0.01"), Decimal(1), Decimal(2))
            replay.position = Position(order, start, Decimal(0), market_exit_on_open="fast_fvg_failure")

        with patch.object(SilverBulletReplay, "update_strategy", schedule_exit):
            response = self.client.post("/analysis/ict-preview", json=self.payload)
            self.assertEqual(response.status_code, 200)
            pending = response.json()
            active = pending["active"]
            self.assertEqual(active["state"], "open_position")
            self.assertEqual(active["scheduled_market_exit"],
                             {"reason": "fast_fvg_failure", "eligible_from_ms": next_open})
            self.assertEqual(pending["closed_trades"], 0)

            self.payload["candles"].append([next_open, *self.payload["candles"][-1][1:]])
            response = self.client.post("/analysis/ict-preview", json=self.payload)
            self.assertEqual(response.status_code, 200)
            closed = response.json()
            self.assertIsNone(closed["active"])
            trade, = closed["trades"]
            self.assertEqual((trade["exit_reason"], trade["exit_ms"]), ("fast_fvg_failure", next_open))

    def test_unconfirmed_candle_is_rejected(self) -> None:
        self.payload["candles"][-1][-1] = "0"
        response = self.client.post("/analysis/ict-preview", json=self.payload)
        self.assertEqual(response.status_code, 422)

    def test_missing_minute_is_rejected(self) -> None:
        del self.payload["candles"][-2]
        response = self.client.post("/analysis/ict-preview", json=self.payload)
        self.assertEqual(response.status_code, 422)
        self.assertIn("continuous", response.json()["detail"])

    def test_tier_must_support_full_leverage(self) -> None:
        self.payload["cross_tiers"][0]["maxLever"] = "4"
        response = self.client.post("/analysis/ict-preview", json=self.payload)
        self.assertEqual(response.status_code, 422)
        self.assertIn("No position tier", response.json()["detail"])

    def test_request_can_override_cross_leverage(self) -> None:
        self.payload["cross_leverage"] = "10"
        response = self.client.post("/analysis/ict-preview", json=self.payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["leverage"], "10")

    def test_leverage_above_tiers_is_rejected(self) -> None:
        self.payload["cross_leverage"] = "20"
        response = self.client.post("/analysis/ict-preview", json=self.payload)
        self.assertEqual(response.status_code, 422)
        self.assertIn("No position tier", response.json()["detail"])

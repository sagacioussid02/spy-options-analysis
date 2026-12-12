import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import run_health


class RunHealthTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.state_path = self.root / "run_health.json"
        self.status_path = self.root / "run_status.txt"
        self.decision_path = self.root / "final_decision.json"
        self.log_path = self.root / "basket.log"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_success_records_fresh_run_and_one_line_status(self):
        started = datetime.now(timezone.utc)
        run_health.start_run(
            state_path=self.state_path,
            status_path=self.status_path,
            now=started,
        )
        self.decision_path.write_text("{}", encoding="utf-8")
        self.log_path.write_text("===== basket completed: all steps OK =====\n", encoding="utf-8")

        result = run_health.finish_run(
            expected_tickers=2,
            engine_successes=2,
            committee_successes=2,
            sweep_success=True,
            failures=0,
            log_path=self.log_path,
            state_path=self.state_path,
            status_path=self.status_path,
            decision_path=self.decision_path,
            now=started + timedelta(minutes=1),
            notify=False,
        )

        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(self.status_path.read_text().splitlines()), 1)
        self.assertTrue(self.status_path.read_text().startswith("ok |"))

    def test_credit_error_fails_and_alerts_even_without_nonzero_step(self):
        started = datetime.now(timezone.utc)
        run_health.start_run(
            state_path=self.state_path,
            status_path=self.status_path,
            now=started,
        )
        self.decision_path.write_text("{}", encoding="utf-8")
        self.log_path.write_text(
            "API error: Your credit balance is too low to access the Anthropic API\n",
            encoding="utf-8",
        )

        with patch.object(
            run_health,
            "send_ntfy_text",
            return_value={"status": "sent", "detail": "posted"},
        ) as notify:
            result = run_health.finish_run(
                expected_tickers=1,
                engine_successes=1,
                committee_successes=1,
                sweep_success=True,
                failures=0,
                log_path=self.log_path,
                state_path=self.state_path,
                status_path=self.status_path,
                decision_path=self.decision_path,
                now=started + timedelta(minutes=1),
            )

        self.assertEqual(result["status"], "failed")
        self.assertIn("credit", result["detected_log_errors"])
        self.assertEqual(notify.call_args.kwargs["priority"], "high")

    def test_success_ignores_errors_from_an_earlier_run_in_same_log(self):
        self.log_path.write_text(
            "API error: credit balance is too low\n",
            encoding="utf-8",
        )
        started = datetime.now(timezone.utc)
        run_health.start_run(
            log_path=self.log_path,
            state_path=self.state_path,
            status_path=self.status_path,
            now=started,
        )
        self.decision_path.write_text("{}", encoding="utf-8")
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write("===== basket completed: all steps OK =====\n")

        result = run_health.finish_run(
            expected_tickers=1,
            engine_successes=1,
            committee_successes=1,
            sweep_success=True,
            failures=0,
            log_path=self.log_path,
            state_path=self.state_path,
            status_path=self.status_path,
            decision_path=self.decision_path,
            now=started + timedelta(minutes=1),
            notify=False,
        )

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["detected_log_errors"], [])

    def test_stale_check_alerts_and_updates_visible_status(self):
        started = datetime.now(timezone.utc) - timedelta(days=10)
        run_health.start_run(
            state_path=self.state_path,
            status_path=self.status_path,
            now=started,
        )
        state = json.loads(self.state_path.read_text())
        state["status"] = "ok"
        state["last_ok_at"] = state["started_at"]
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

        with patch.object(
            run_health,
            "send_ntfy_text",
            return_value={"status": "sent", "detail": "posted"},
        ) as notify:
            result = run_health.check_stale(
                max_age=timedelta(days=7),
                state_path=self.state_path,
                status_path=self.status_path,
            )

        self.assertEqual(result["status"], "stale")
        self.assertTrue(self.status_path.read_text().startswith("stale |"))
        notify.assert_called_once()


if __name__ == "__main__":
    unittest.main()

"""Single-writer Robinhood token refresh: only the owner host refreshes, a
401 after someone else's refresh reuses their token, and a dead token raises
RobinhoodReauthRequired with one alert instead of looping."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import lab


class TokenOwnerTestCase(unittest.TestCase):
    def setUp(self):
        self.env = {"ROBINHOOD_ACCESS_TOKEN": "tok-A"}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for p in (
            patch.object(lab, "lab_env", side_effect=lambda k, d=None: self.env.get(k, d)),
            patch.object(lab, "_REFRESH_LOCK", Path(tmp.name) / "refresh.lock"),
            patch.object(lab, "_reauth_alert_sent", False),
        ):
            p.start()
            self.addCleanup(p.stop)

    def owner(self):
        self.env["ROBINHOOD_REFRESH_OWNER"] = "1"


class RefreshTests(TokenOwnerTestCase):
    def test_non_owner_never_refreshes(self):
        with patch.object(lab, "_refresh_robinhood_token_locked") as do_refresh:
            self.assertIsNone(lab.refresh_robinhood_token(stale_token="tok-A"))
        do_refresh.assert_not_called()

    def test_owner_reuses_token_another_process_already_refreshed(self):
        self.owner()
        self.env["ROBINHOOD_ACCESS_TOKEN"] = "tok-B"
        with patch.object(lab, "_refresh_robinhood_token_locked") as do_refresh:
            self.assertEqual(lab.refresh_robinhood_token(stale_token="tok-A"), "tok-B")
        do_refresh.assert_not_called()

    def test_owner_refreshes_when_token_is_still_the_stale_one(self):
        self.owner()
        with patch.object(lab, "_refresh_robinhood_token_locked", return_value="tok-B") as do_refresh:
            self.assertEqual(lab.refresh_robinhood_token(stale_token="tok-A"), "tok-B")
        do_refresh.assert_called_once()

    def test_owner_scheduled_refresh_always_refreshes(self):
        self.owner()
        with patch.object(lab, "_refresh_robinhood_token_locked", return_value="tok-B") as do_refresh:
            self.assertEqual(lab.refresh_robinhood_token(), "tok-B")
        do_refresh.assert_called_once()


class McpCallTests(TokenOwnerTestCase):
    def fake_call(self, outcomes):
        calls = []

        async def call(name, arguments):
            calls.append(self.env.get("ROBINHOOD_ACCESS_TOKEN"))
            result = outcomes.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result

        patcher = patch.object(lab, "_mcp_call", call)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_retries_with_token_another_process_refreshed(self):
        calls = []

        async def call(name, arguments):
            # The shared token changes while the first call is in flight.
            calls.append(self.env["ROBINHOOD_ACCESS_TOKEN"])
            if len(calls) == 1:
                self.env["ROBINHOOD_ACCESS_TOKEN"] = "tok-B"
                raise RuntimeError("401 Unauthorized")
            return "ok"

        with patch.object(lab, "_mcp_call", call), \
                patch.object(lab, "refresh_robinhood_token") as refresh:
            self.assertEqual(lab.mcp_call_tool("get_portfolio", {}), "ok")
        refresh.assert_not_called()
        self.assertEqual(calls, ["tok-A", "tok-B"])

    def test_owner_refreshes_on_401_and_retries(self):
        self.owner()
        self.fake_call([RuntimeError("401 Unauthorized"), "ok"])
        with patch.object(lab, "refresh_robinhood_token", return_value="tok-B") as refresh:
            self.assertEqual(lab.mcp_call_tool("get_portfolio", {}), "ok")
        refresh.assert_called_once_with(stale_token="tok-A")

    def test_dead_token_raises_reauth_and_alerts_once(self):
        self.fake_call([RuntimeError("401 Unauthorized"), RuntimeError("401 Unauthorized")])
        with patch("notifications.send_ntfy_text") as alert:
            for _ in range(2):
                with self.assertRaises(lab.RobinhoodReauthRequired):
                    lab.mcp_call_tool("get_portfolio", {})
        alert.assert_called_once()

    def test_works_inside_a_running_event_loop(self):
        # FastMCP invokes sync tool functions on its event-loop thread.
        self.fake_call(["ok"])

        async def tool():
            return lab.mcp_call_tool("get_portfolio", {})

        self.assertEqual(asyncio.run(tool()), "ok")

    def test_refreshes_and_retries_inside_a_running_event_loop(self):
        self.owner()
        self.fake_call([RuntimeError("401 Unauthorized"), "ok"])

        async def tool():
            return lab.mcp_call_tool("get_portfolio", {})

        with patch.object(lab, "refresh_robinhood_token", return_value="tok-B"):
            self.assertEqual(asyncio.run(tool()), "ok")

    def test_non_auth_errors_pass_through_untouched(self):
        self.fake_call([ValueError("boom")])
        with patch.object(lab, "refresh_robinhood_token") as refresh:
            with self.assertRaises(ValueError):
                lab.mcp_call_tool("get_portfolio", {})
        refresh.assert_not_called()


if __name__ == "__main__":
    unittest.main()

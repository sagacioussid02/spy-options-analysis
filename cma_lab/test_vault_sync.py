"""Vault sync: the cloud sandbox's 403 is an explained skip, the Mac script
refuses to push an expired token, and a leftover refresh config is a failure."""
import unittest
from unittest.mock import patch

import lab
import sync_vault

SANDBOX_403 = ("Error code: 403 - {'type': 'error', 'error': {'type': 'permission_error', "
               "'message': \"The organization that sent this request is not allowed from this sandbox.\"}}")


class SandboxDenialTests(unittest.TestCase):
    def test_sandbox_403_is_recognised_and_explained(self):
        e = RuntimeError(SANDBOX_403)
        self.assertTrue(lab.is_sandbox_denied(e))
        self.assertIn("sync_vault.py", lab.describe_vault_error(e))

    def test_other_errors_pass_through(self):
        e = RuntimeError("500 server error")
        self.assertFalse(lab.is_sandbox_denied(e))
        self.assertEqual(lab.describe_vault_error(e), "500 server error")

    def test_refresh_reports_skipped_not_failed_in_the_sandbox(self):
        with patch.object(lab, "ensure_robinhood_credential", side_effect=RuntimeError(SANDBOX_403)), \
                patch.object(lab, "get_or_create_vault", return_value="vlt_1"), \
                patch.object(lab, "lab_env", side_effect=lambda k, d=None: {
                    "ROBINHOOD_REFRESH_TOKEN": "r", "ROBINHOOD_CLIENT_ID": "c"}.get(k, d)), \
                patch.object(lab, "_save_secret"), \
                patch("urllib.request.urlopen") as urlopen, \
                patch("builtins.print") as out:
            urlopen.return_value.__enter__.return_value.read.return_value = (
                b'{"access_token": "a2", "refresh_token": "r2", "expires_in": 600000}')
            self.assertEqual(lab._refresh_robinhood_token_locked(), "a2")
        lines = " ".join(str(c.args[0]) for c in out.call_args_list if c.args)
        self.assertIn("vault sync skipped", lines)
        self.assertNotIn("vault sync failed", lines)


class SyncScriptTests(unittest.TestCase):
    def run_main(self, expires="2999-01-01T00:00:00+00:00", status=None, ensure=None):
        with patch.object(sync_vault, "lab_env", side_effect=lambda k, d=None: expires), \
                patch.object(sync_vault, "get_or_create_vault", return_value="vlt_1"), \
                patch.object(sync_vault, "ensure_robinhood_credential", side_effect=ensure) as push, \
                patch.object(sync_vault, "vault_token_status",
                             return_value=status or {"expires_at": "x", "has_refresh": False}):
            return sync_vault.main(), push

    def test_pushes_a_valid_token(self):
        code, push = self.run_main()
        self.assertEqual(code, 0)
        push.assert_called_once_with("vlt_1", force=True)

    def test_refuses_to_push_an_expired_token(self):
        code, push = self.run_main(expires="2020-01-01T00:00:00+00:00")
        self.assertEqual(code, 1)
        push.assert_not_called()

    def test_failure_to_write_is_nonzero(self):
        code, _ = self.run_main(ensure=RuntimeError("boom"))
        self.assertEqual(code, 1)

    def test_leftover_refresh_config_is_a_failure(self):
        code, _ = self.run_main(status={"expires_at": "x", "has_refresh": True})
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()

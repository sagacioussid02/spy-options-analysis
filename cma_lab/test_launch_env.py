import unittest

from launch_env import LOADED_MARKER, build_environment


class LaunchEnvTests(unittest.TestCase):
    def test_only_notification_settings_are_added(self):
        base = {"PATH": "/bin", "EXISTING": "keep"}
        values = {"SPY_NTFY_TOPIC": "private_topic", "SPY_NTFY_TOKEN": "secret-token"}
        result = build_environment(base, lambda key: values.get(key))
        self.assertEqual(result["SPY_NTFY_TOPIC"], "private_topic")
        self.assertEqual(result["SPY_NTFY_TOKEN"], "secret-token")
        self.assertEqual(result[LOADED_MARKER], "1")
        self.assertEqual(result["EXISTING"], "keep")
        self.assertEqual(set(result) - set(base), {"SPY_NTFY_TOPIC", "SPY_NTFY_TOKEN", LOADED_MARKER})

    def test_unset_optional_values_are_not_exported(self):
        result = build_environment({}, lambda _key: None)
        self.assertEqual(set(result), {LOADED_MARKER})


if __name__ == "__main__":
    unittest.main()

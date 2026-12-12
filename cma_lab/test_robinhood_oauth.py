import errno
import unittest
from unittest.mock import patch

import chunk3_get_robinhood_token as oauth


class FakeServer:
    def __init__(self, port):
        self.server_address = ("localhost", port)


class RobinhoodOAuthTests(unittest.TestCase):
    def test_occupied_preferred_port_falls_back_to_free_port(self):
        with patch.object(oauth, "HTTPServer", side_effect=[
            OSError(errno.EADDRINUSE, "address in use"), FakeServer(49127),
        ]) as server_factory:
            server, redirect_uri = oauth._create_callback_server()
        self.assertEqual(redirect_uri, "http://localhost:49127/callback")
        self.assertIsInstance(server, FakeServer)
        self.assertEqual(server_factory.call_args_list[0].args[0], ("localhost", 8765))
        self.assertEqual(server_factory.call_args_list[1].args[0], ("localhost", 0))

    def test_existing_fallback_redirect_is_reused_when_free(self):
        fake = FakeServer(49127)
        with patch.object(oauth, "HTTPServer", return_value=fake) as server_factory:
            server, redirect_uri = oauth._create_callback_server("http://localhost:49127/callback")
        self.assertIs(server, fake)
        self.assertEqual(redirect_uri, "http://localhost:49127/callback")
        server_factory.assert_called_once_with(("localhost", 49127), oauth._CallbackHandler)

    def test_registered_client_receives_exact_redirect_uri(self):
        with patch.object(oauth, "_http_json", return_value={"client_id": "client-test"}) as request:
            client_id = oauth.register_client("https://auth.example/register", "http://localhost:49127/callback")
        self.assertEqual(client_id, "client-test")
        payload = request.call_args.kwargs["data"]
        self.assertIn(b"http://localhost:49127/callback", payload)


if __name__ == "__main__":
    unittest.main()

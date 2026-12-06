"""Only the dedicated Access-protected hostname may be opted in."""
import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("bremen_tunnel_web", Path(__file__).resolve().parents[1] / "portal/web.py")
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)


class TunnelOriginTests(unittest.TestCase):
    def test_private_default(self):
        with web.Server(("127.0.0.1", 0), "a" * 64, web.Cache()) as server:
            self.assertNotIn("cd.matur.co.uk", server.hosts)
            self.assertNotIn("https://cd.matur.co.uk", server.origins)

    def test_dedicated_origin_is_explicit(self):
        with web.Server(("127.0.0.1", 0), "a" * 64, web.Cache(), "https://cd.matur.co.uk") as server:
            self.assertEqual(server.hosts, {"127.0.0.1:8765", "localhost:8765", "cd.matur.co.uk"})
            self.assertEqual(server.origins, {"http://127.0.0.1:8765", "http://localhost:8765", "https://cd.matur.co.uk"})

    def test_arbitrary_origin_rejected(self):
        with self.assertRaises(ValueError):
            web.Server(("127.0.0.1", 0), "a" * 64, web.Cache(), "https://evil.example")

import unittest

from app.capture import align_url, next_cdn_url, redact, to_http


class AlignTests(unittest.TestCase):
    def test_rewrites_cdn_subdomain_keeps_panel_port(self):
        dest = "http://edge-12.example.com/live/u/p/9.ts"
        out = align_url(dest, "line.example.com:8080")
        self.assertEqual(out, "http://line.example.com:8080/live/u/p/9.ts")

    def test_leaves_other_domains(self):
        dest = "http://cdn.other.net/seg.ts"
        self.assertEqual(align_url(dest, "line.example.com"), dest)

    def test_redact(self):
        u = "http://h/live/user/secret/12.ts"
        self.assertIn("***", redact(u))
        self.assertNotIn("secret", redact(u))

    def test_to_http(self):
        self.assertEqual(to_http("https://h.example/x"), "http://h.example/x")

    def test_live_to_stream_uses_http_location_host(self):
        nxt = next_cdn_url(
            "https://panel.example.com/live/u/p/1.ts",
            "https://edge-12.example.com/stream?t=1",
            "panel.example.com",
        )
        self.assertEqual(nxt, "http://edge-12.example.com/stream?t=1")

    def test_refuses_http_stream_bounce_to_panel_https(self):
        nxt = next_cdn_url(
            "http://edge-12.example.com/stream?t=1",
            "https://panel.example.com/stream?t=1",
            "panel.example.com",
        )
        self.assertIsNone(nxt)


if __name__ == "__main__":
    unittest.main()

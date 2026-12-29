import unittest

from app.capture import align_url, next_cdn_url, redact, to_http
from app.scheduler import limit_plan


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

    def test_live_to_stream_keeps_https_location_host(self):
        nxt = next_cdn_url(
            "https://panel.example.com/live/u/p/1.ts",
            "https://edge-12.example.com/stream?t=1",
            "panel.example.com",
        )
        self.assertEqual(nxt, "https://edge-12.example.com/stream?t=1")

    def test_follows_http_to_https_on_same_site(self):
        nxt = next_cdn_url(
            "http://edge-12.example.com/stream?t=1",
            "https://edge-12.example.com/stream?t=1",
            "panel.example.com",
        )
        self.assertEqual(nxt, "https://edge-12.example.com/stream?t=1")


class PlanTests(unittest.TestCase):
    def test_limit_plan_caps_and_dedupes(self):
        ranked = [
            {"stream_id": 1, "name": "A"},
            {"stream_id": 1, "name": "A dup"},
            {"stream_id": 2, "name": "B"},
            {"stream_id": 3, "name": "C"},
        ]
        plan = limit_plan(ranked, failover=True, max_tries=2)
        self.assertEqual([c["stream_id"] for c in plan], [1, 2])

    def test_failover_off_is_first_only(self):
        ranked = [{"stream_id": 1, "name": "A"}, {"stream_id": 2, "name": "B"}]
        plan = limit_plan(ranked, failover=False, max_tries=8)
        self.assertEqual([c["stream_id"] for c in plan], [1])


if __name__ == "__main__":
    unittest.main()

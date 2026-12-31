import unittest

from app.capture import ffmpeg_cmd, redact, redact_text
from app.scheduler import limit_plan, nba_event_matches_follow, sport_from_hints


class FfmpegCmdTests(unittest.TestCase):
    def test_live_ts_has_reconnect(self):
        cmd = ffmpeg_cmd("ffmpeg", "http://h/live/u/p/1", "/tmp/seg-%Y%m%d-L001.ts")
        self.assertIn("-reconnect_at_eof", cmd)
        self.assertIn("-i", cmd)
        self.assertEqual(cmd[cmd.index("-i") + 1], "http://h/live/u/p/1")
        self.assertIn("-user_agent", cmd)

    def test_hls_skips_reconnect_at_eof(self):
        cmd = ffmpeg_cmd("ffmpeg", "http://h/live/u/p/1.m3u8", "/tmp/s.ts")
        self.assertNotIn("-reconnect_at_eof", cmd)

    def test_redact(self):
        u = "http://h/live/user/secret/12.ts"
        self.assertIn("***", redact(u))
        self.assertNotIn("secret", redact(u))

    def test_redact_text_strips_live_path(self):
        blob = "Error opening input file https://ex.com/live/user/secret/12.ts. Error"
        out = redact_text(blob)
        self.assertNotIn("secret", out)
        self.assertIn("/live/***/***/12.ts", out)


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

    def test_sport_from_nba_channel_not_nfl_default(self):
        self.assertEqual(
            sport_from_hints("nfl", "Sports | NBA", "NBA 04: Nuggets vs. Timberwolves"),
            "nba",
        )

    def test_bucks_event_does_not_match_celtics_follow(self):
        ev = {"title": "Atlanta Hawks vs Milwaukee Bucks", "home": "Hawks", "away": "Bucks"}
        self.assertFalse(nba_event_matches_follow(ev, {"team_name": "Boston Celtics"}))
        self.assertTrue(nba_event_matches_follow(ev, {"team_name": "Bucks"}))


if __name__ == "__main__":
    unittest.main()

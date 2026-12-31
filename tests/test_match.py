import unittest

from app.autostop import classify
from app.match import event_sides, shows_both_teams, ufc_match, score_blob, ufc_fingerprint


class MatchTests(unittest.TestCase):
    def test_celtics_pistons_both_unique(self):
        a, b = event_sides("Boston Celtics vs Detroit Pistons")
        self.assertTrue(shows_both_teams("NBA Celtics vs Pistons HD", a, b))
        self.assertFalse(shows_both_teams("NBA Celtics", a, b))
        self.assertFalse(shows_both_teams("Pistons TV", a, b))

    def test_ufc_number_and_names(self):
        title = "UFC Fight Night: Rodriguez vs Garcia"
        self.assertTrue(ufc_match("UFC 336 PPV", "UFC 336: Van vs Kape"))
        self.assertTrue(ufc_match("Van vs Kape", "UFC Fight Night Van vs Kape"))
        self.assertTrue(ufc_match("UFC Rodriguez vs Garcia", title))
        self.assertFalse(ufc_match("UFC Fight Night", "UFC 336: Van vs Kape"))
        self.assertFalse(ufc_match("EVENT 04: ONE Fight Night 50 Bravo vs Kouyate", title))
        self.assertFalse(ufc_match("Pie Per View 1: Fury vs Joshua", title))
        self.assertFalse(ufc_match("EVENT 02: DeMoor vs Arlovski", title))

    def test_ufc_fingerprint_merges_accent_and_number(self):
        a = ufc_fingerprint("UFC Fight Night 296 Rodríguez vs Garcia")
        b = ufc_fingerprint("UFC Fight Night: Rodriguez vs Garcia")
        self.assertTrue(a and b and (a <= b or b <= a))

    def test_score_ranks_both_teams_first(self):
        a, b = event_sides("Boston Celtics vs Miami Heat")
        good = score_blob("Celtics vs Heat", "Boston Celtics vs Miami Heat", "nba", a, b)
        bad = score_blob("NBA League Pass", "Boston Celtics vs Miami Heat", "nba", a, b)
        self.assertGreater(good[0], bad[0])

    def test_espn_final_is_terminal(self):
        self.assertEqual(classify("Final", False), "terminal")
        self.assertEqual(classify("In Progress", False), "in_play")
        self.assertEqual(classify(None, False), "unknown")


if __name__ == "__main__":
    unittest.main()

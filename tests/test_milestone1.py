"""Milestone 1 checks. Run: .venv/bin/python -m unittest discover -s tests -v"""
import unittest

from replay import fresh, replay_baseline_to
from planner import build_draft, plan_day
from planner.validate import validate


def waiting_before(master, briefing, station):
    n = 0
    for o in briefing["orders"]:
        r = sorted(master["products"][o["product"]]["routing_min_per_unit"])
        if station in r and r.index(station) > 0:
            i = r.index(station)
            n += o["wip"][r[i - 1]] - o["wip"][station]
    return n


class Day6Breakdown(unittest.TestCase):
    """Practice 1, E046: S2 reflow oven down on Day 6 (WIP from a replay of the baseline, days 1-5)."""

    @classmethod
    def setUpClass(cls):
        cls.client = replay_baseline_to(6)
        cls.master, cls.briefing = cls.client.master(), cls.client.briefing()
        cls.result = plan_day(cls.client)

    def route(self, order_id):
        o = next(o for o in self.briefing["orders"] if o["id"] == order_id)
        return sorted(self.master["products"][o["product"]]["routing_min_per_unit"])

    def test_briefing_shows_outage_and_wip(self):
        self.assertEqual(self.briefing["day"], 6)
        self.assertEqual(self.briefing["station_status"]["S2"], "DOWN")
        self.assertEqual(waiting_before(self.master, self.briefing, "S2"), 145)

    def test_zero_work_through_s2_and_none_fed_into_it(self):
        plan = self.result["plan"]
        self.assertTrue(self.result["ok"], self.result["validation"])
        self.assertFalse([r for r in plan["runs"] if r["station"] == "S2"])
        feeding = [r for r in plan["runs"] if "S2" in self.route(r["order"]) and self.route(r["order"]).index(r["station"]) < self.route(r["order"]).index("S2")]
        self.assertFalse(feeding, "no upstream WIP should be sent into the full outage")
        self.assertNotIn("S2", plan["overtime"])
        self.assertTrue(any("S2" in w and "down" in w for w in self.result["draft"]["explanations"]))

    def test_downstream_and_non_s2_work_continues(self):
        runs = self.result["plan"]["runs"]
        past_s2 = [r for r in runs if "S2" in self.route(r["order"]) and r["station"] > "S2"]
        self.assertTrue(past_s2, "WIP already past S2 should keep moving")
        self.assertIn({"order": "O0016", "station": "S6", "qty": 3}, runs)
        self.assertTrue([r for r in runs if "S2" not in self.route(r["order"])])
        for r in runs:  # fixed routing: every run is on the product's own route
            self.assertIn(r["station"], self.route(r["order"]))

    def test_dry_run_matches_projection(self):
        proj = {(p["order"], p["station"]): p["expected_good"] for p in self.result["draft"]["projection"]}
        for o in self.result["validation"]["outcomes"]:
            self.assertEqual(o["processed"], o["requested"])
            self.assertEqual(o["good"], proj[(o["order"], o["station"])])

    def test_day_left_open(self):
        self.assertEqual(self.client.briefing()["day"], 6)

    def test_before_outage_draft_used_s2(self):
        up = dict(self.briefing, station_status=dict(self.briefing["station_status"], S2="UP"))
        before = build_draft(self.master, up)
        self.assertGreater(sum(r["qty"] for r in before["plan"]["runs"] if r["station"] == "S2"), 0)

    def test_oversized_run_is_clipped_and_reconciled(self):
        plan = dict(self.result["plan"], runs=[dict(r) for r in self.result["plan"]["runs"]])
        run = next(r for r in plan["runs"] if r["order"] == "O0016" and r["station"] == "S3")
        run["qty"] = 5  # only 2 units wait between S2 and S3
        check = validate(self.client, plan, max_attempts=3)
        self.assertTrue(check["ok"])
        self.assertEqual(len(check["attempts"]), 2)
        self.assertEqual(check["attempts"][0]["clipped"], 1)
        self.assertIn({"order": "O0016", "station": "S3", "qty": 2}, check["plan"]["runs"])
        self.assertTrue(any("requested 5, processed 2" in c for c in check["changes"]))
        self.assertEqual(self.client.briefing()["day"], 6)


class S2Recovery(unittest.TestCase):
    def test_day8_partial_s2_backlog_within_capacity(self):
        c = replay_baseline_to(8)
        b = c.briefing()
        self.assertEqual(b["station_status"]["S2"], "DEGRADED")
        r = plan_day(c, outages={"S2": 240})  # E046 loses 240 min on Day 8
        self.assertTrue(r["ok"], r["validation"])
        self.assertGreater(sum(x["qty"] for x in r["plan"]["runs"] if x["station"] == "S2"), 0)
        self.assertLessEqual(r["validation"]["dry_run"]["capacity_used"]["S2"]["used"], 240 + r["plan"]["overtime"].get("S2", 0))


class ConfirmedOutageWithoutParsing(unittest.TestCase):
    """A confirmed outage is honoured even when the briefing still says UP (no text parsing)."""

    def test_outage_input_blocks_station(self):
        c = fresh()
        m, b = c.master(), c.briefing()
        self.assertEqual(b["station_status"]["S2"], "UP")
        d = build_draft(m, b, outages={"S2": 480})
        self.assertFalse([r for r in d["plan"]["runs"] if r["station"] == "S2"])
        self.assertNotIn("S2", d["plan"]["overtime"])
        partial = build_draft(m, b, outages={"S2": 240})
        self.assertLessEqual(partial["capacity"]["S2"]["planned"], 240 + partial["plan"]["overtime"].get("S2", 0))


class ReviewFindings(unittest.TestCase):
    def test_partial_input_cannot_weaken_confirmed_down(self):
        c = fresh(); m, b = c.master(), c.briefing()
        b["station_status"]["S2"] = "DOWN"
        d = build_draft(m, b, outages={"S2": 120})
        self.assertTrue(d["capacity"]["S2"]["full_outage"])
        self.assertFalse([r for r in d["plan"]["runs"] if r["station"] == "S2"])

    def test_incomplete_or_rejected_dry_run_fails(self):
        c = fresh(); m, b = c.master(), c.briefing()
        plan = build_draft(m, b)["plan"]
        class Fake:
            def __init__(self, res): self.res = res
            def dry_run(self, p): return self.res(p)
        real = c.dry_run
        truncated = Fake(lambda p: dict(real(p), runs=real(p)["runs"][:-1]))
        self.assertFalse(validate(truncated, plan)["ok"])
        bad = dict(plan, runs=plan["runs"] + [{"order": "NOPE", "station": "S6", "qty": 1}])
        r = validate(c, bad); self.assertFalse(r["ok"]); self.assertIn("rejected", r["error"])
        bad = dict(plan, purchases=[{"material": "XX", "supplier": "KLTRADE", "qty": 1}])
        r = validate(c, bad); self.assertFalse(r["ok"]); self.assertIn("rejected", r["error"])
        self.assertFalse(validate(Fake(lambda p: dict(real(p), day=99)), plan)["ok"])

    def test_display_quantities_are_final_dry_run(self):
        c = replay_baseline_to(6)
        r = plan_day(c)
        shown = {(x["order"], x["station"]): x["requested"] for x in r["runs"]}
        self.assertEqual(shown, {(x["order"], x["station"]): x["qty"] for x in r["plan"]["runs"]})
        self.assertTrue(all({"requested", "processed", "good"} <= set(x) for x in r["runs"]))


class Overtime(unittest.TestCase):
    def briefing(self, penalty):
        return dict(day=5, orders=[dict(id="A", product="CB800", qty=1300, due=5, penalty_per_day=penalty, rush=False, wip={"S5": 0, "S6": 0})],
                    stock={"PCB-I": 5000, "CABLE-A": 5000, "ENCL-M": 5000, "LABEL": 5000, "CARTON-S": 5000},
                    station_status={s: "UP" for s in ["S1", "S2", "S3", "S4", "S5", "S6"]}, last_product_on_station={})

    def test_overtime_only_when_it_pays(self):
        m = fresh().master()
        hi = build_draft(m, self.briefing(1500))
        self.assertIn("S6", hi["plan"]["overtime"])   # finishing today saves a 1500 penalty day
        lo = build_draft(m, self.briefing(50))
        self.assertEqual(lo["plan"]["overtime"], {})
        self.assertTrue(any("No overtime at S6" in w for w in lo["explanations"]))

    def test_no_overtime_in_full_outage(self):
        m = fresh().master()
        b = self.briefing(1500); b["station_status"]["S6"] = "DOWN"
        d = build_draft(m, b)
        self.assertNotIn("S6", d["plan"]["overtime"])
        self.assertFalse([r for r in d["plan"]["runs"] if r["station"] in ("S5", "S6")])


if __name__ == "__main__":
    unittest.main()

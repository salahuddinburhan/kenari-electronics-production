"""Verify the dashboard outlook against simulated planning events."""
import time
import unittest

from replay import fresh, replay_baseline_to
from test_milestone2 import BREAKDOWN, NO_E046, PLANNER, fact, inject, service, stub_ai
from test_milestone3 import mini, order, svc_for


class PlanningOutlook(unittest.TestCase):
    def test_unconfirmed_repair_reserves_s2_but_downstream_work_continues(self):
        client = replay_baseline_to(6, NO_E046)
        svc = service(stub_ai)
        svc.refresh()
        svc.process([("event_injected", {}, inject(BREAKDOWN))])

        briefing = client.briefing()
        outlook = svc.snapshot()["outlook"]
        self.assertEqual([d["day"] for d in outlook["days"]], [7, 8, 9])
        self.assertEqual(outlook["basis"], "verified draft")
        tomorrow = outlook["days"][0]["stations"]
        self.assertEqual((tomorrow["S2"]["available"], tomorrow["S2"]["planned"]), (0, 0))
        self.assertIn("Recovery unconfirmed", tomorrow["S2"]["note"])
        self.assertTrue(any("Still needs S2" in reason for row in tomorrow["S1"]["rows"] for reason in row["reasons"]))
        self.assertTrue(any(row["qty"] > 0 for name in ("S3", "S4", "S5", "S6") for row in tomorrow[name]["rows"]))
        for day in outlook["days"]:
            for station in day["stations"].values():
                self.assertAlmostEqual(station["available"], station["planned"] + station["remaining"], places=1)
        self.assertEqual(client.briefing(), briefing)

    def test_future_delivery_delay_changes_outlook_without_changing_today_revision(self):
        fresh(mini([order("O1", "RC500", 80, due=10)], stock={"PCB-G": 60},
                   pos=[dict(id="P1", material="PCB-G", supplier="KLTRADE", qty=100, arrival=2)]))

        def delay_ai(system, text):
            return {"facts": [fact(kind="supplier_delay", supplier="KLTRADE", arrival_from_day=2, arrival_to_day=2,
                                    delay_days=2, evidence="Day 2 deliveries now arrive Day 4")]}, {}

        svc = svc_for(delay_ai)
        svc.refresh()
        before = svc.snapshot()
        self.assertTrue(any(r["qty"] > 0 for r in before["outlook"]["days"][0]["stations"]["S4"]["rows"]))
        stamp = inject(dict(type="supplier_delay", supplier="KLTRADE", arr_from=2, arr_to=2, delay_days=2,
                            message={"text": "Day 2 deliveries now arrive Day 4", "from": "Purchasing", "channel": "Email"}))
        svc.process([("event_injected", {}, stamp)])

        after = svc.snapshot()
        self.assertEqual(after["review"]["revision"], before["review"]["revision"])
        rows = after["outlook"]["days"][0]["stations"]["S4"]["rows"]
        self.assertTrue(any("shortage of PCB-G" in r for row in rows for r in row["reasons"]))
        self.assertFalse(any(row["qty"] for row in rows))
        self.assertTrue(any(row["qty"] for row in after["outlook"]["days"][2]["stations"]["S4"]["rows"]))

    def test_rejected_draft_and_final_day_do_not_offer_phantom_work(self):
        fresh(mini([order("O1", "RC500", 10, due=5)], days=3))
        svc = svc_for()
        svc.refresh()
        self.assertEqual(svc.reject(svc.latest()["id"], 1, PLANNER)[0], 200)
        self.assertEqual(svc.snapshot()["outlook"]["days"], [])

        fresh(mini([order("O1", "RC500", 10, due=1)], days=1))
        svc = svc_for()
        svc.process([("startup", {}, time.time())])
        outlook = svc.snapshot()["outlook"]
        self.assertEqual(outlook["days"], [])
        self.assertIn("final planning day", outlook["message"])

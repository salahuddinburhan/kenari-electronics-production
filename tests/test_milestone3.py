"""Milestone 3: material forecasting and purchase recommendations.
Run: .venv/bin/python -W ignore -m unittest discover -s tests -v

Small in-memory scenarios (all other materials plentiful) isolate each case; the simulator itself checks every
purchase. The AI is a deterministic stub; one case uses the rule-based fallback (AI down)."""
import copy
import os
import sys
import time
import unittest

from replay import ROOT, fresh, server
from planner import history as H
from planner.client import flask_transport
from planner.materials import material_plan, revise_pos, round_qty
from planner.service import PlanningService
from test_milestone2 import PLANNER, fact, failing_ai

sys.path.insert(0, os.path.join(ROOT, "app"))
import master as M  # noqa: E402

BIG = 100000
NO_FORECAST = dict(suppliers=H.load()["suppliers"], orders=dict(days=60, products={}, orders_per_day=0, rush_share=0))


def mini(orders, stock=None, pos=None, days=25):
    st = {m: BIG for m in M.MATERIALS}
    st.update(stock or {})
    return dict(name="mini", seed=0, days=days, severity=0, calendar={}, orders=orders, stock=st, pos=pos or [], events=[])


def order(oid, product, qty, due, penalty=300, received=0):
    return dict(id=oid, product=product, qty=qty, due=due, penalty=penalty, received_day=received, rush=False, customer="Test")


def stub(system, text):
    """What a correct extraction of the test messages looks like."""
    t = text.lower()
    if "lorry" in t:
        f = fact(kind="supplier_delay", supplier="KLTRADE", arrival_from_day=3, arrival_to_day=3, delay_days=9, evidence="Day 3 will arrive Day 12")
    elif "quarantined" in t:
        f = fact(kind="quality_hold", material="PCB-G", qty=150, effective_day=None, evidence="150 pcs PCB-G quarantined from stock today")
    elif "ecn" in t:
        f = fact(kind="ecn", product="LD200", material="ENCL-M", replaces_material="ENCL-S", qty=1, effective_day=2, evidence="switch to ENCL-M")
    else:
        return {"facts": []}, dict(input_tokens=200, output_tokens=20, model="stub")
    return {"facts": [f]}, dict(input_tokens=300, output_tokens=60, model="stub")


def svc_for(ai=stub, hist=NO_FORECAST):
    s = PlanningService(flask_transport(server.app), model_call=ai)
    s.history = hist
    return s


def inject(e):
    r = server.app.test_client().post("/inject", json=e).get_json()
    assert r.get("ok"), r
    return time.time()


def mat(rev, m):
    return next(e for e in rev["materials"]["materials"] if e["material"] == m)


def approve_and_check(tc, s, rev, day):
    """Approve the revision; the purchases the simulator created must equal what the planner was shown."""
    shown = [(p["material"], p["supplier"], p["qty"], p["expedite"], p["arrival_day"]) for p in s.snapshot()["review"]["purchases"]]
    before = set(server.state["sim"].pos)
    code, body = s.approve(rev["id"], day, PLANNER)
    tc.assertEqual(code, 200, body)
    sim = server.state["sim"]
    made = []
    for k, p in sim.pos.items():
        if k in before:
            continue
        lead = {o[0]: o[1] for o in M.MATERIALS[p["material"]][2]}[p["supplier"]]
        expedited = p["promised"] - p["ordered_day"] == M.EXPEDITE_LEAD and lead != M.EXPEDITE_LEAD
        made.append((p["material"], p["supplier"], p["qty"], expedited, p["promised"]))
    made.sort()
    tc.assertEqual(sorted(shown), made)
    return shown


DELAY_MSG = {"type": "supplier_delay", "supplier": "KLTRADE", "arr_from": 3, "arr_to": 3, "delay_days": 9,
             "message": {"text": "KL Trade: lorry broke down. Deliveries due Day 3 will arrive Day 12.", "from": "Purchasing", "channel": "Email"}}


class DelayedPOShortage(unittest.TestCase):
    """60 PCB-G in stock, 80 RC500 to build today, 100 more promised Day 3 by KL Trade."""

    def setUp(self):
        self.sc = mini([order("O1", "RC500", 80, due=10)], stock={"PCB-G": 60},
                       pos=[dict(id="P1", material="PCB-G", supplier="KLTRADE", qty=100, arrival=3)])

    def test_1_wait_when_po_arrives_in_time(self):
        fresh(self.sc)
        s = svc_for(); s.process([("startup", {}, time.time())])
        rev = s.latest()
        a = mat(rev, "PCB-G")["alert"]
        self.assertEqual((a["kind"], a["day"], a["next_supply_day"]), ("confirmed", 1, 3))
        self.assertGreater(a["qty"], 19)
        self.assertEqual(a["recommended"]["kind"], "wait")          # due Day 10 absorbs two days of waiting
        self.assertEqual(rev["plan"]["purchases"], [])
        days = {d["day"]: d for d in mat(rev, "PCB-G")["days"]}
        self.assertEqual(days[3]["arrivals"], 100)                  # credited at the start of Day 3
        self.assertTrue(any(o["order"] == "O1" and o["late_cost"] == 0 for o in a["affected"]))

    def test_2_delay_notice_creates_purchase_normal_beats_expedite(self):
        fresh(self.sc)
        s = svc_for(); s.process([("startup", {}, time.time())])
        t = inject(DELAY_MSG)
        s.process([("event_injected", {}, t)])
        rev = s.latest()
        e = mat(rev, "PCB-G")
        po = next(p for p in e["pos"] if p["id"] == "P1")
        self.assertEqual((po["promised"], po["expected"], po["revised"]), (3, 12, True))
        self.assertTrue(any("not added on top" in u for u in po["uncertain"]))   # no double delay from history
        a = e["alert"]
        self.assertEqual(a["next_supply_day"], 12)
        rec = a["recommended"]
        self.assertEqual((rec["kind"], rec["supplier"], rec["qty"], rec["eta"]), ("normal", "KLTRADE", 100, 4))  # MOQ 100 for a ~20 gap
        self.assertGreater(rec["excess"], 70)
        exp = next(o for o in a["options"] if o["kind"] == "expedite" and o["supplier"] == "KLTRADE")
        self.assertGreater(exp["total"], rec["total"])
        self.assertGreater(next(o for o in a["options"] if o["kind"] == "wait")["late_cost"], 0)
        self.assertEqual(a["status"], "Decision due today")
        self.assertEqual(rev["plan"]["purchases"], [dict(material="PCB-G", supplier="KLTRADE", qty=100, expedite=False, arrival_day=4)])
        self.assertTrue(any(i["kind"] == "supplier_delay" and i["drives"] for i in s.snapshot()["issues"]))
        approve_and_check(self, s, rev, 1)

    def test_3_tight_due_date_chooses_expedite(self):
        sc = copy.deepcopy(self.sc)
        sc["orders"][0].update(due=3, penalty=2000)
        fresh(sc)
        s = svc_for(); s.process([("startup", {}, time.time())])
        t = inject(DELAY_MSG)
        s.process([("event_injected", {}, t)])
        rev = s.latest()
        a = mat(rev, "PCB-G")["alert"]
        rec = a["recommended"]
        self.assertEqual((rec["kind"], rec["eta"]), ("expedite", 3))
        self.assertGreater(rec["avoids"], rec["premium"])          # premium justified by penalty it actually avoids
        normal = next(o for o in a["options"] if o["kind"] == "normal" and o["supplier"] == "KLTRADE")
        self.assertGreater(normal["late_cost"], 0)
        p = rev["plan"]["purchases"][0]
        self.assertTrue(p["expedite"])
        self.assertEqual(rev["purchases"][0]["executed"], p["qty"])
        approve_and_check(self, s, rev, 1)


class QualityHoldOnce(unittest.TestCase):
    def test_hold_today_then_already_in_stock(self):
        fresh(mini([order("O1", "RC500", 80, due=10)], stock={"PCB-G": 200}))
        s = svc_for(); s.process([("startup", {}, time.time())])
        t = inject({"type": "quality_hold", "material": "PCB-G", "qty": 150, "day": 1,
                    "message": {"text": "QA: incoming PCB-G failed inspection, 150 pcs quarantined from stock today.", "from": "QA", "channel": "Email"}})
        s.process([("event_injected", {}, t)])
        rev = s.latest()
        e = mat(rev, "PCB-G")
        d1 = e["days"][0]
        self.assertEqual((d1["hold"], e["stock"]), (150, 200))
        self.assertLess(d1["balance_confirmed"], 0)                 # 50 usable against ~83 needed
        s4 = sum(r["requested"] for r in rev["runs"] if r["station"] == "S4")
        self.assertEqual(s4, 50)                                    # draft already planned around the hold
        self.assertEqual(rev["validation"]["attempts"][0]["clipped"], 0)
        code, _ = s.approve(rev["id"], 1, PLANNER)
        self.assertEqual(code, 200)
        s.process([("day_started", {}, time.time())])
        rev2 = s.latest()
        e2 = mat(rev2, "PCB-G")
        self.assertEqual(e2["stock"], server.state["sim"].stock.get("PCB-G", 0))
        self.assertEqual(e2["days"][0]["hold"], 0)                   # Day 2: already out of the stock, not subtracted again
        self.assertEqual(len(e2["holds_in_stock"]), 1)


class BomEffectiveDate(unittest.TestCase):
    def test_ecn_switches_demand_on_effective_day(self):
        fresh(mini([order("O1", "LD200", 1500, due=12)], stock={"ENCL-M": 0, "ENCL-S": BIG}))
        s = svc_for(); s.process([("startup", {}, time.time())])
        t = inject({"type": "bom_change", "product": "LD200", "effective_day": 2, "remove": {"material": "ENCL-S"},
                    "add": {"material": "ENCL-M", "qty": 1, "station": "S6"},
                    "message": {"text": "ECN-043: LD200 switch to ENCL-M enclosure effective Day 2.", "from": "Engineering", "channel": "Email"}})
        s.process([("event_injected", {}, t)])
        rev = s.latest()
        old, new = mat(rev, "ENCL-S"), mat(rev, "ENCL-M")
        self.assertTrue(old["demand"] and all(d["last_day"] < 2 for d in old["demand"]))
        self.assertTrue(new["demand"] and all(d["first_day"] >= 2 for d in new["demand"]))
        self.assertEqual(rev["inputs"]["bom"], {})                  # today's draft still uses the old BOM
        a = new["alert"]
        self.assertEqual((a["kind"], a["day"]), ("confirmed", 2))
        self.assertIn(a["recommended"]["kind"], ("normal", "expedite"))
        self.assertEqual(s.approve(rev["id"], 1, PLANNER)[0], 200)
        s.process([("day_started", {}, time.time())])
        rev2 = s.latest()
        self.assertIn("LD200", rev2["inputs"]["bom"])                # Day 2: effective BOM used by the draft
        self.assertEqual([r["station"] for r in rev2["runs"] if r["station"] == "S6"], [])  # no ENCL-M yet: S6 waits
        self.assertTrue(rev2["ok"])
        self.assertEqual(rev2["validation"]["attempts"][0]["clipped"], 0)  # simulator agrees: no surprise clipping


class ForecastAlertToDecisionDay(unittest.TestCase):
    """Real SM900 orders keep arriving at the historical pace; PCB-J runs short only through forecast demand.
    The alert stays an early warning until its decision day, then the purchase enters the plan for approval."""

    def test_early_warning_then_decision(self):
        fresh(mini([order("O1", "SM900", 100, due=5)], stock={"PCB-J": 1300}))
        s = svc_for(hist=None)
        s.process([("startup", {}, time.time())])
        seen = []
        for day in range(1, 12):
            rev = s.latest()
            a = mat(rev, "PCB-J")["alert"]
            seen.append((day, a and a["kind"], a and a["status"], a and a["decision_day"]))
            if a and a["status"] == "Decision due today":
                self.assertEqual(a["kind"], "forecast")
                self.assertTrue(any(x[2] == "Early warning" and x[3] and x[3] > x[0] for x in seen[:-1]), seen)
                p = next(p for p in rev["plan"]["purchases"] if p["material"] == "PCB-J")
                self.assertEqual(p["qty"], round_qty(p["qty"], dict(moq=100, order_multiple=100)))
                approve_and_check(self, s, rev, day)
                return
            self.assertNotIn("PCB-J", [p["material"] for p in rev["plan"]["purchases"]])
            self.assertEqual(s.approve(rev["id"], day, PLANNER)[0], 200)
            inject({"type": "new_order", "order": {"id": f"N{day + 1}", "product": "SM900", "qty": 100, "due": day + 8}})
            s.process([("day_started", {}, time.time())])
        self.fail(f"no decision day reached: {seen}")


class SupplyRules(unittest.TestCase):
    sup = H.load()["suppliers"]

    def po(self, **kw):
        return dict(dict(id="P", material="IC-WIFI", supplier="PACIFIC-ASIA", qty=500, ordered_day=0, promised_arrival=8), **kw)

    def delay(self, src, day, lo, hi, d, sup="PACIFIC-ASIA"):
        return dict(source=src, msg_day=day, supplier=sup, material=None, lo=lo, hi=hi, delay_days=d, uncertain=[])

    def test_repeated_notice_counts_once_and_notices_stack_like_simulator(self):
        out = revise_pos(None, [self.po()], [self.delay("M1", 5, 6, 10, 3), self.delay("M2", 6, 6, 10, 3)], 6, self.sup)["P"]
        self.assertEqual(out["expected"], 11)                       # 8 + 3 once, not 8 + 6
        self.assertTrue(any("Repeated notice" in u for u in out["uncertain"]))
        out = revise_pos(None, [self.po(promised_arrival=10)], [self.delay("M1", 5, 6, 10, 3), self.delay("M2", 9, 13, 20, 5)], 9, self.sup)["P"]
        self.assertEqual(out["expected"], 18)                       # 10 -> 13 (in the second window) -> 18
        out = revise_pos(None, [self.po(ordered_day=5)], [self.delay("M1", 5, 6, 10, 3)], 6, self.sup)["P"]
        self.assertEqual(out["expected"], 8)                        # placed on/after the notice: not covered
        out = revise_pos(None, [self.po()], [], 6, self.sup)["P"]
        self.assertEqual((out["expected"], out["slip_p80"]), (8, self.sup["PACIFIC-ASIA"]["p80_late"]))  # history = risk only

    def test_simulator_rounding_matches(self):
        for m, (_, _, opts) in M.MATERIALS.items():
            for sup, lead, moq, mult, pf in opts:
                for need in (1, 20, 99.5, 101, 777, 2501):
                    q = max(int(need + 0.999999), moq); q = int(-(-q // mult) * mult)
                    self.assertEqual(round_qty(need, dict(moq=moq, order_multiple=mult)), q)

    def test_mismatched_purchase_fails_validation(self):
        from planner.validate import validate
        c = fresh(mini([order("O1", "RC500", 80, due=10)]))
        bad = dict(day=1, runs=[], overtime={}, purchases=[dict(material="PCB-G", supplier="KLTRADE", qty=20, expedite=False)])
        r = validate(c, bad)
        self.assertFalse(r["ok"])
        self.assertIn("simulator would execute 100", r["error"])


class RulesFallback(unittest.TestCase):
    def test_delay_parsed_by_rules_when_ai_down(self):
        fresh(mini([order("O1", "RC500", 80, due=10)], stock={"PCB-G": 60},
                   pos=[dict(id="P1", material="PCB-G", supplier="KLTRADE", qty=100, arrival=3)]))
        s = svc_for(ai=failing_ai); s.process([("startup", {}, time.time())])
        t = inject(DELAY_MSG)
        s.process([("event_injected", {}, t)])
        rev = s.latest()
        po = next(p for p in mat(rev, "PCB-G")["pos"] if p["id"] == "P1")
        self.assertEqual(po["expected"], 12)
        issue = next(i for i in s.snapshot()["issues"] if i["kind"] == "supplier_delay")
        self.assertEqual(issue["ai"][0]["outcome"], "rules")
        self.assertTrue(any("fallback rules" in u for u in issue["uncertain"]))


class ReviewFindingsM3(unittest.TestCase):
    """Regression checks for the two Milestone 3 review findings."""

    def test_po_beyond_horizon_is_shown_not_counted(self):
        fresh(mini([order("O1", "RC500", 80, due=10)], stock={"PCB-G": 60},
                   pos=[dict(id="P27", material="PCB-G", supplier="KLTRADE", qty=100, arrival=27)]))
        s = svc_for(); s.process([("startup", {}, time.time())])   # raised KeyError(27) in the slip-risk check
        rev = s.latest()
        self.assertTrue(rev["ok"], rev.get("validation"))
        e = mat(rev, "PCB-G")
        po = next(p for p in e["pos"] if p["id"] == "P27")
        self.assertEqual((po["promised"], po["expected"]), (27, 27))
        self.assertTrue(any("after the projection horizon" in u for u in po["uncertain"]))
        self.assertEqual(sum(d["arrivals"] for d in e["days"]), 0)
        self.assertFalse([r for r in e["risks"] if r["po"] == "P27"])
        self.assertIsNone(e["alert"]["next_supply_day"])
        self.assertIn("PCB-G", [m["material"] for m in s.snapshot()["materials"]])

    # RC500 at S4 needs PCB-G and RELAY-12V; neither in stock; 400 relays promised Day 4
    def two_short(self, penalty):
        return mini([order("O1", "RC500", 80, due=3, penalty=penalty)], stock={"PCB-G": 0, "RELAY-12V": 0},
                    pos=[dict(id="PR", material="RELAY-12V", supplier="KLTRADE", qty=400, arrival=4)])

    @staticmethod
    def s4_output(purchases, days=4):
        """Good units at S4 per day if the purchases are placed on Day 1 and the run is requested every day."""
        sim = copy.deepcopy(server.state["sim"])
        out = []
        for d in range(sim.day, sim.day + days):
            r = sim._run(dict(day=d, runs=[dict(order="O1", station="S4", qty=80)], purchases=purchases if d == 1 else []), False)
            out.append(r["runs"][0]["done"])
        return out

    def test_no_expedite_premium_while_another_part_is_missing(self):
        fresh(self.two_short(penalty=500))
        s = svc_for(); s.process([("startup", {}, time.time())])
        rev = s.latest()
        a = mat(rev, "PCB-G")["alert"]
        rec = a["recommended"]
        self.assertEqual((rec["kind"], rec["supplier"], rec["eta"]), ("normal", "KLTRADE", 4))
        exp = next(o for o in a["options"] if o["kind"] == "expedite" and o["supplier"] == "KLTRADE")
        self.assertLessEqual(exp["late_cost"] - rec["late_cost"], 0.5 * rec["late_cost"])  # day-3 PCB-G buys no earlier run
        self.assertEqual([(c["order"], c["material"], c["delay"]) for c in a["co_limited"]], [("O1", "RELAY-12V", 3)])
        self.assertIn("also waits 3 d for RELAY-12V", a["reason"])
        self.assertEqual(mat(rev, "RELAY-12V")["alert"]["recommended"]["kind"], "wait")
        self.assertEqual(rev["plan"]["purchases"], [dict(material="PCB-G", supplier="KLTRADE", qty=100, expedite=False, arrival_day=4)])
        # the simulator confirms the expedite would not move production: same S4 output either way
        buy = dict(material="PCB-G", supplier="KLTRADE", qty=100)
        self.assertEqual(self.s4_output([dict(buy, expedite=True)]), self.s4_output([dict(buy, expedite=False)]))
        self.assertEqual(self.s4_output([dict(buy, expedite=False)])[2], 0)
        approve_and_check(self, s, rev, 1)

    def test_coordinated_expedites_kept_when_they_finish_earlier(self):
        fresh(self.two_short(penalty=2000))
        s = svc_for(); s.process([("startup", {}, time.time())])
        rev = s.latest()
        recs = {m: mat(rev, m)["alert"]["recommended"] for m in ("PCB-G", "RELAY-12V")}
        self.assertEqual({m: (r["kind"], r["eta"]) for m, r in recs.items()}, {"PCB-G": ("expedite", 3), "RELAY-12V": ("expedite", 3)})
        for r in recs.values():
            self.assertGreater(r["avoids"], r["premium"])
        bought = {p["material"]: p for p in rev["plan"]["purchases"]}
        self.assertTrue(bought["PCB-G"]["expedite"] and bought["RELAY-12V"]["expedite"])
        both = [dict(material=m, supplier=p["supplier"], qty=p["qty"], expedite=True) for m, p in bought.items()]
        self.assertGreater(self.s4_output(both)[2], 0)                       # together they run S4 on Day 3
        self.assertEqual(self.s4_output(both[:1])[2], 0)                     # one alone does not
        approve_and_check(self, s, rev, 1)


if __name__ == "__main__":
    unittest.main()

"""Full-scenario comparison (in-process simulator): baseline vs our planner without purchases vs with Milestone 3 materials.
The planner's draft is auto-approved each day (no human); AI off, so message facts come from the fallback rules.
Usage: .venv/bin/python -W ignore tools/run_scenarios.py [practice1.json practice2.json ...]"""
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))
from replay import fresh, replay_baseline_to, server  # noqa: E402
from planner.client import flask_transport  # noqa: E402
from planner.service import PlanningService  # noqa: E402

AUTO = dict(name="auto", role="planner")


def ai_down(system, text):
    raise TimeoutError("AI off for this run")


class NoPurchases(PlanningService):
    def _inputs(self, b):
        r = super()._inputs(b)
        r["purchases"], r["planning"]["purchases"] = [], []
        return r


def line(scen, label, rep, extra=""):
    cost = " ".join(f"{k} {v:,.0f}" for k, v in rep["cost"].items())
    return f"{scen:16} {label:24} total {rep['total_cost']:>10,.0f}  {cost} | on-time {rep['kpi']['on_time_pct']}% shortage events {rep['kpi']['shortage_events']}{extra}"


def run(scen, cls, label):
    fresh(scen)
    s = cls(flask_transport(server.app), model_call=ai_down)
    worst, buys, invalid = 0.0, 0, 0
    while True:
        t = time.time()
        s.process([("day_started", {}, t)])
        if s.status == "finished":
            break
        rev = s.latest()
        worst = max(worst, time.time() - t)
        if rev["ok"]:
            buys += len(rev["plan"]["purchases"])
            code, body = s.approve(rev["id"], rev["day"], AUTO)
            if code != 200:
                raise SystemExit(f"approval failed on day {rev['day']}: {body}")
        else:
            invalid += 1
            server.app.test_client().post("/plan", json={"day": rev["day"]})
    return line(scen, label, server.state["sim"].report(), f" | purchases {buys} | max refresh {worst:.2f}s | invalid days {invalid}")


if __name__ == "__main__":
    for scen in sys.argv[1:] or ["practice1.json", "practice2.json"]:
        replay_baseline_to(10 ** 6, scen)
        print(line(scen, "baseline", server.state["sim"].report()))
        print(run(scen, NoPurchases, "planner, no purchases"))
        print(run(scen, PlanningService, "planner + M3 materials"))

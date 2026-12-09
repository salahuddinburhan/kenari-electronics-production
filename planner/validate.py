"""Dry-run validation and reconciliation. Never submits a live plan."""
import copy

STATION_ORDER = ["S1", "S2", "S3", "S4", "S5", "S6"]


def _sorted_runs(runs):
    # the simulator executes runs with a stable sort by station; keep the same order so results line up
    return sorted(runs, key=lambda r: STATION_ORDER.index(r["station"]) if r.get("station") in STATION_ORDER else 99)


def run_outcomes(plan, result):
    """Pair each planned run with the dry-run outcome: requested, processed (incl. scrap), good."""
    out = []
    for req, res in zip(_sorted_runs(plan.get("runs", [])), result.get("runs", [])):
        good = res.get("done", 0)
        processed = good + res.get("scrapped", 0)
        out.append(dict(order=req["order"], station=req["station"], requested=req["qty"], processed=processed, good=good,
                        limited_by=res.get("limited_by")))
    return out


def purchase_outcomes(plan, result):
    """Pair each proposed purchase with what the simulator would execute (it applies MOQ and order multiples)."""
    out = []
    for req, res in zip(plan.get("purchases", []), result.get("purchases", [])):
        out.append(dict(material=req["material"], supplier=req["supplier"], expedite=bool(req.get("expedite")), requested=req["qty"],
                        executed=res.get("qty"), executed_supplier=res.get("supplier"), executed_material=res.get("material"),
                        arrival_day=res.get("arrival_day"), executed_expedite=res.get("expedite")))
    return out


def purchase_mismatch(plan, result):
    """A purchase the simulator would execute differently from what the planner is shown is an error, not a warning."""
    for o in purchase_outcomes(plan, result):
        if (o["executed_material"], o["executed_supplier"], o["executed"], bool(o["executed_expedite"])) != (o["material"], o["supplier"], o["requested"], o["expedite"]):
            return (f"purchase {o['material']} {o['supplier']}: shown {o['requested']}{' expedited' if o['expedite'] else ''}, "
                    f"simulator would execute {o['executed']} from {o['executed_supplier']}")
    return None


def reconcile(plan, result):
    """Cut each clipped run to what the simulator actually processed; drop runs that processed nothing.
    Downstream runs were already simulated against the clipped good output, so their processed figures
    already reflect it."""
    new = copy.deepcopy(plan)
    runs, changes = [], []
    for o in run_outcomes(plan, result):
        if o["processed"] < o["requested"]:
            changes.append(f"{o['order']} {o['station']}: requested {o['requested']}, processed {o['processed']} "
                           f"(good {o['good']}), limited by {o['limited_by']}" + ("; run dropped" if o["processed"] <= 0 else "; run reduced"))
        if o["processed"] > 0:
            runs.append(dict(order=o["order"], station=o["station"], qty=o["processed"]))
    new["runs"] = runs
    return new, changes


def _check_result(plan, res):
    """Reject dry-run results that are incomplete or that report rejected actions."""
    if res.get("day") != plan.get("day"):
        return f"dry run answered for day {res.get('day')}, plan is for day {plan.get('day')}"
    runs = res.get("runs")
    if not isinstance(runs, list) or len(runs) != len(plan.get("runs", [])):
        return "incomplete dry-run result: run count does not match the plan"
    for req, r in zip(_sorted_runs(plan.get("runs", [])), runs):
        if (r.get("order"), r.get("station")) != (req.get("order"), req.get("station")) or "done" not in r:
            return f"incomplete dry-run result for {req.get('order')} {req.get('station')}"
        if r.get("limited_by") == "invalid":
            return f"run rejected by simulator: {req.get('order')} {req.get('station')} x{req.get('qty')}"
    if len(res.get("purchases", [])) != len(plan.get("purchases", [])):
        return "purchase rejected by simulator"
    mism = purchase_mismatch(plan, res)
    if mism:
        return mism
    for req, o in zip(plan.get("purchases", []), purchase_outcomes(plan, res)):
        if req.get("arrival_day") is not None and o["arrival_day"] != req["arrival_day"]:
            return f"purchase {req['material']}: shown arriving Day {req['arrival_day']}, simulator says Day {o['arrival_day']}"
    rej = [w for w in res.get("warnings", []) if "rejected" in w]
    if rej:
        return "rejected by simulator: " + "; ".join(rej)
    if "capacity_used" not in res:
        return "incomplete dry-run result: capacity missing"
    return None


def validate(client, plan, max_attempts=3):
    """Dry-run the plan; if the simulator clips runs, reconcile and dry-run again (bounded)."""
    plan = dict(plan, runs=_sorted_runs(plan.get("runs", [])))
    attempts = []
    for n in range(1, max_attempts + 1):
        res = client.dry_run(plan)
        if not isinstance(res, dict) or res.get("error"):
            return dict(ok=False, error=(res or {}).get("error", "no response") if isinstance(res, dict) else str(res),
                        plan=plan, attempts=attempts)
        problem = _check_result(plan, res)
        if problem:
            return dict(ok=False, error=problem, plan=plan, dry_run=res, attempts=attempts)
        outcomes = run_outcomes(plan, res)
        clipped = [o for o in outcomes if o["processed"] < o["requested"]]
        attempts.append(dict(attempt=n, runs=len(outcomes), clipped=len(clipped), warnings=res.get("warnings", [])))
        if not clipped:
            return dict(ok=True, plan=plan, dry_run=res, outcomes=outcomes, attempts=attempts, purchases=purchase_outcomes(plan, res),
                        changes=[c for a in attempts for c in a.get("changes", [])])
        plan, changes = reconcile(plan, res)
        attempts[-1]["changes"] = changes
    return dict(ok=False, error=f"runs still clipped after {max_attempts} dry runs", plan=plan, attempts=attempts,
                changes=[c for a in attempts for c in a.get("changes", [])])

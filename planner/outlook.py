"""Short, stock-constrained planning outlook for the dashboard."""
from collections import defaultdict
from copy import deepcopy
from math import ceil

from .materials import bom_today, hold_schedule
from .production import _route, build_draft
from .validate import run_outcomes


def order_constraints(draft):
    """Explain constraints at the station where the planner encountered them."""
    reasons = defaultdict(list)
    for item in draft["held"]:
        key = item["order"], item["station"]
        reason = item["reason"].removeprefix("held: ")
        reasons[key].append(reason[:1].upper() + reason[1:])
    for item in draft["unmet"]:
        key = item["order"], item["station"]
        units = f'{item["units"]} units unscheduled'
        cause = f'projected shortage of {item["material"]}' if item["material"] else "insufficient station capacity"
        reasons[key].append(f"{units} due to {cause}")
    return reasons


def _apply_runs(orders, stock, last, master, bom, runs):
    for run in runs:
        if not run["processed"]:
            continue
        order = orders[run["order"]]
        product, station = order["product"], run["station"]
        order["wip"][station] += run["good"]
        last[station] = product
        for line in bom.get(product, master["products"][product]["bom"]):
            if line["station"] == station:
                material = line["material"]
                stock[material] = max(0, stock.get(material, 0) - line["qty"] * run["processed"])


def _continued_outages(svc, briefing, revision):
    """Reserve tomorrow's capacity at stations still impaired today."""
    today = briefing["day"]
    estimates = {}
    for message, fact in sorted(svc._facts(), key=lambda item: (item[0]["day"], item[0]["id"])):
        if fact["kind"] == "breakdown":
            estimates[fact["station"]] = (message["day"], fact)
    ongoing = {}
    for station, status in briefing["station_status"].items():
        if status not in ("DOWN", "DEGRADED"):
            continue
        reported, fact = estimates.get(station, (today, {}))
        duration = fact.get("estimated_days")
        days = fact.get("affected_days") or []
        end = (max(days) + 1) if any(d >= today for d in days) else (reported + ceil(duration) if duration else None)
        if end is not None:
            end = max(today + 2, end)
        capacity = revision["draft"]["capacity"][station]
        ongoing[station] = (capacity["lost"], end)
    return ongoing


def build_outlook(svc, briefing, revision, inputs):
    today, last_day = briefing["day"], briefing["last_day"]
    if today >= last_day:
        return dict(days=[], message="This is the final planning day.")
    if (svc.status not in ("ready", "submitted") or not revision or not revision["ok"]
            or revision["day"] != today or revision.get("stale")):
        return dict(days=[], message="Outlook available when today's plan is verified and ready or submitted.")

    current = revision["validation"]["dry_run"]
    submitted = svc.submission and svc.submission["day"] == today
    if submitted and "runs" in svc.submission["result"]:
        current = svc.submission["result"]
    orders = {o["id"]: deepcopy(o) for o in briefing["orders"]}
    stock = dict(briefing["stock"])
    last = dict(briefing.get("last_product_on_station", {}))
    received = {item["po"] for item in current.get("arrivals", [])}
    for arrival in current.get("arrivals", []):
        material = arrival["material"]
        stock[material] = stock.get(material, 0) + arrival["qty"]
    for hold in current.get("holds", []):
        stock[hold["material"]] = max(0, stock.get(hold["material"], 0) - hold["qty"])
    _apply_runs(orders, stock, last, svc.master, revision["inputs"]["bom"], run_outcomes(revision["plan"], current))

    arrivals = defaultdict(list)
    for po in inputs["pos"].values():
        eta = po["expected"]
        if eta is not None and po["id"] not in received:
            arrivals[max(today + 1, eta)].append(po)
    for purchase in current.get("purchases", []):
        arrivals[purchase["arrival_day"]].append(purchase)

    facts = inputs["mfacts"]
    holds, _ = hold_schedule(facts["holds"], today + 1)
    ongoing = _continued_outages(svc, briefing, revision)
    calendar = svc.master.get("calendar") or {}
    outlook = []
    for day in range(today + 1, min(today + 3, last_day) + 1):
        for item in arrivals[day]:
            material = item["material"]
            stock[material] = stock.get(material, 0) + item["qty"]
        for hold in holds.get(day, []):
            material = hold["material"]
            stock[material] = max(0, stock.get(material, 0) - hold["qty"])
        orders = {oid: o for oid, o in orders.items() if o["wip"][_route(svc.master, o["product"])[-1]] < o["qty"]}
        outages = dict(facts["outages_by_day"].get(day, {}))
        notes = {station: "Outage based on maintenance notice." for station in outages}
        for station, (loss, end) in ongoing.items():
            if end is None or day < end:
                outages[station] = max(loss, outages.get(station, 0))
                notes[station] = "Recovery unconfirmed. Current capacity restriction assumed."
            elif station not in notes:
                notes[station] = "Recovery unconfirmed. Assumes repair is complete by this day."

        future = dict(day=day, orders=list(orders.values()), stock=stock, last_product_on_station=last)
        bom = bom_today(svc.master, facts["ecns"], day)
        draft = build_draft(svc.master, future, outages=outages, scrap=facts["scrap_by_day"].get(day),
                            bom=bom, consider_overtime=False)
        constraints = order_constraints(draft)
        schedule = {(r["order"], r["station"]): r for r in draft["projection"]}
        priorities = {p["order"]: p for p in draft["priority"]}
        stations = {}
        for station, cap in draft["capacity"].items():
            rows = []
            # Retain run sequence, followed by work the scheduler could not place.
            keys = [key for key in dict.fromkeys([*schedule, *constraints]) if key[1] == station]
            for key in keys:
                oid, _ = key
                order = orders[oid]
                run = schedule.get(key)
                reasons = constraints.get(key, [])
                if not reasons and priorities[oid]["cod"]:
                    reasons = ["Little or no time left before the due date."]
                rows.append(dict(order=oid, product=order["product"], due=order["due"], qty=run["qty"] if run else 0,
                                 at_risk=bool(priorities[oid]["cod"] or priorities[oid]["blocked_by"]), reasons=reasons))
            stations[station] = dict(available=cap["available"], planned=cap["planned"],
                                     remaining=round(cap["available"] - cap["planned"], 1),
                                     note=notes.get(station, ""), rows=rows)
        outlook.append(dict(day=day, date=calendar.get(str(day)), stations=stations))
        _apply_runs(orders, stock, last, svc.master, bom,
                    (dict(run, processed=run["qty"], good=run["expected_good"]) for run in draft["projection"]))
    return dict(days=outlook, basis="submitted plan" if submitted else "verified draft", revision=revision["id"])

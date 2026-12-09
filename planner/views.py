"""Builds the dashboard state from the service: only live briefing and validated-draft data."""
import time

from .outlook import build_outlook, order_constraints

STATIONS = ["S1", "S2", "S3", "S4", "S5", "S6"]
RANK = {"Blocked": 0, "At risk": 1, "Reduced": 2, "Changed": 3, "On track": 4}


def _route(m, product):
    return sorted(m["products"][product]["routing_min_per_unit"])


def _issue_view(svc, it, b):
    k, kind = it["key"], it["kind"]
    f = it.get("fact") or {}
    if kind == "breakdown":
        s = it["station"]
        status = b["station_status"].get(s, "UP")
        name = svc.master["stations"][s]["name"]
        waiting = 0
        for o in b["orders"]:
            r = _route(svc.master, o["product"])
            if s in r and r.index(s) > 0:
                waiting += o["wip"][r[r.index(s) - 1]] - o["wip"][s]
        state = {"DOWN": "down", "DEGRADED": "running at reduced capacity"}.get(status) or f.get("station_state") or "reported"
        title = f"{s} is {state}." if status != "UP" or f.get("station_state") else f"{s} reported issue."
        impact = f"{waiting} units are already waiting before {s} ({name})."
        sev = "down" if status == "DOWN" or f.get("station_state") == "down" else "warn"
    elif kind == "supplier_delay":
        pos = [p for p in svc._inputs_cache["pos"].values() if p["source"] in {x["id"] for x in it["sources"]}]
        mats = sorted({p["material"] for p in pos}) or [f.get("material") or f.get("supplier")]
        title = f"{', '.join(mats[:2])} delivery delayed."
        moves = [f"{p['material']} {p['id']}: Day {p['promised_arrival']} → " + (f"Day {p['expected']}" if p["expected"] else "unknown") for p in pos[:3]]
        impact = ("Expected arrival moved: " + "; ".join(moves)) if moves else f"{f.get('supplier') or ''} delay of about {f.get('delay_days') or '?'} day(s); no open PO matched."
        sev = "warn"
    elif kind == "order":
        title, impact, sev = it["text"].split(":")[0] + ".", it["text"], "warn"
    elif kind in ("ecn", "quality_hold", "yield_drop"):
        label = {"ecn": "Engineering change", "quality_hold": "Quality hold", "yield_drop": "Yield drop"}[kind]
        title = f"{label}: {f.get('product') or f.get('material') or f.get('station') or ''}."
        impact = f.get("evidence") or ""
        if kind == "ecn" and f.get("product"):
            rem, new = f.get("replaces_material"), f.get("material")
            chg = (f"{rem} → {new}" if rem and new and rem != new else (f"{new} now {f.get('qty') or '?'} per unit" if new else f"{rem} removed"))
            impact = f"{f['product']}: {chg} from Day {f.get('effective_day') or '?'}. Material demand uses the new BOM from that day."
        elif kind == "quality_hold" and f.get("material"):
            hd = f.get("effective_day") or (it["sources"][0]["day"] if it["sources"] else b["day"])
            when = "already removed from the stock shown" if hd < b["day"] else ("removed today, after arrivals" if hd == b["day"] else f"removed on Day {hd}")
            impact = f"{f.get('qty') or '?':g} {f['material']} on hold: {when}; counted once." if isinstance(f.get("qty"), (int, float)) else impact
        sev = "warn"
    else:
        title, impact, sev = it.get("title", "Message"), it.get("impact", ""), "info"
    ai = it.get("ai", [])
    if any(a["outcome"] == "rules" for a in ai):
        it = dict(it, uncertain=it["uncertain"] + ["AI unavailable: details read by fallback rules; check the source message."])
    elif any(a["outcome"] not in ("ok", "partial") for a in ai):
        it = dict(it, uncertain=it["uncertain"] + ["Message details not extracted (AI " + ai[-1]["outcome"] + "); confirmed simulator status is used."])
    if it.get("confirmed") and not it["sources"] and kind != "order":
        it = dict(it, uncertain=it["uncertain"] + ["No message details available; status from the simulator."])
    return dict(id="|".join(str(x) for x in k), kind=kind, order_change=it.get("order_change"),
                title=title, impact=impact, severity=sev, drives=it["drives"],
                uncertain=it["uncertain"], sources=sorted(it["sources"], key=lambda x: x["id"], reverse=True), ai=ai)


def _why(rev, m, order, station, product, orig, prop, delayed_mats):
    cap = rev["draft"]["capacity"]
    route = _route(m, product)
    i = route.index(station)
    if cap[station]["full_outage"]:
        return f"{station} is down."
    down_after = [s for s in route[i + 1:] if cap[s]["full_outage"]]
    if down_after:
        return f"Held: still needs {down_after[0]}, which is down."
    down_before = [s for s in route[:i] if cap[s]["full_outage"]]
    for u in rev["draft"]["unmet"]:
        if u["order"] == order and u["station"] == station and u["reason"] == "material" and u.get("material"):
            extra = " (delivery delayed)" if u["material"] in delayed_mats else ""
            return f"Limited by {u['material']} stock{extra}."
    if down_before:
        return f"Units already passed {down_before[0]}." if prop else f"Nothing arrives from {down_before[0]}, which is down."
    for c in rev["validation"].get("changes", []):
        if c.startswith(f"{order} {station}:"):
            return "Reduced to what the simulator can process."
    if orig == prop:
        return "Unchanged."
    pr = {p["order"]: p for p in rev["draft"]["priority"]}
    if pr.get(order, {}).get("cod"):
        return "Prioritised: order at risk of lateness."
    return "Capacity re-allocated." if orig else "Uses capacity freed by the change."


def _rows(svc, rev, b):
    m = svc.master
    prod = {o["id"]: o["product"] for o in b["orders"]}
    prop = {(r["order"], r["station"]): r for r in rev["runs"]}
    keys = sorted(set(rev["original"]) | set(prop), key=lambda k: (k[1], k[0]))
    delayed = {p["material"] for p in rev["inputs"]["pos"].values() if p["source"] and p["promised_arrival"] == rev["day"] and p["expected"] != rev["day"]}
    rows, summary = [], []
    for s in STATIONS:
        o_tot = sum(q for (o, st), q in rev["original"].items() if st == s)
        if rev["draft"]["capacity"][s]["full_outage"] and o_tot:
            summary.append(dict(work=f"{s} runs", station=s, original=o_tot, proposed=0, good=0, why=f"{s} is down.", changed=True, kind="summary"))
    for k in keys:
        if k[0] not in prod:
            continue
        o = rev["original"].get(k, 0)
        p = prop.get(k)
        q = p["requested"] if p else 0
        rows.append(dict(work=f"{k[0]} · {prod[k[0]]} at {k[1]}", order=k[0], station=k[1], original=o, proposed=q,
                         good=p["good"] if p else 0, why=_why(rev, m, k[0], k[1], prod[k[0]], o, q, delayed), changed=o != q, kind="run"))
    changed = [r for r in rows if r["changed"]]
    downstream = [r for r in rows if not r["changed"] and r["why"].startswith("Units already passed")][:2]
    return summary + sorted(changed, key=lambda r: (-abs(r["proposed"] - r["original"])))[:40] + downstream, len(rows)


def _affected(svc, rev, b):
    m = svc.master
    pr = {p["order"]: p for p in rev["draft"]["priority"]}
    held = {}
    for h in rev["draft"]["held"]:
        held[h["order"]] = held.get(h["order"], 0) + h["units"]
    planned = {}
    for r in rev["runs"]:
        planned.setdefault(r["order"], []).append(f"{r['station']} {r['requested']}")
    changed = {k[0] for k in set(rev["original"]) ^ {(r["order"], r["station"]) for r in rev["runs"]}}
    changed |= {r["order"] for r in rev["runs"] if rev["original"].get((r["order"], r["station"])) != r["requested"]}
    mat = {u["order"]: u.get("material") for u in rev["draft"]["unmet"] if u["reason"] == "material"}
    out = []
    for o in b["orders"]:
        p = pr.get(o["id"], {})
        if not (p.get("blocked_by") or p.get("cod") or o["id"] in changed or o["id"] in mat):
            continue
        status = "Blocked" if p.get("blocked_by") else ("At risk" if p.get("cod") else ("Reduced" if o["id"] in mat else "Changed"))
        bits = []
        if p.get("blocked_by"):
            bits.append(f"needs {', '.join(p['blocked_by'])} (down)")
        if held.get(o["id"]):
            bits.append(f"{held[o['id']]} units held")
        if planned.get(o["id"]):
            bits.append("today: " + ", ".join(planned[o["id"]][:3]))
        if o["id"] in mat:
            bits.append(f"short of {mat[o['id']]}")
        if p.get("cod") and not p.get("blocked_by"):
            bits.append(f"slack {p['slack']} day(s), RM {o['penalty_per_day']}/day")
        out.append(dict(order=o["id"], product=o["product"], due=o["due"], status=status, rush=o["rush"], reason="; ".join(bits)))
    return sorted(out, key=lambda x: (RANK[x["status"]], x["due"], x["order"]))


def _opt_view(o):
    return {k: o.get(k) for k in ("kind", "label", "supplier", "qty", "need", "need_confirmed", "eta", "expedite", "moq", "multiple", "excess",
                                  "late_cost", "premium", "price_premium", "holding", "obsolete", "total", "avoids", "value", "risk",
                                  "in_time", "last_order_day", "detail")}


def _materials(svc, b, inputs):
    """Per material: usable stock, holds, POs (promise vs expected), confirmed and forecast demand, projected balance,
    shortage alert with decision day and recommendation. Falls back to stock/PO lists if the projection is missing."""
    m = svc.master
    mp = inputs.get("materials")
    if not mp:
        mats = sorted(set(b["stock"]) | {p["material"] for p in b["purchase_orders"]})
        return [dict(material=k, name=m["materials"][k]["name"], stock=b["stock"].get(k, 0), pos=[], days=[], alert=None) for k in mats]
    out = []
    for e in mp["materials"]:
        a = e["alert"]
        alert = None
        if a:
            alert = dict(kind=a["kind"], day=a["day"], qty=round(a["qty"]), status=a["status"], severity=a["severity"],
                         decision_day=a["decision_day"], last_normal_order_day=a["last_normal_order_day"], last_normal_order_by={k: (v if v >= mp["day"] else None) for k, v in a["last_normal_order_by"].items()},
                         next_supply_day=a["next_supply_day"], qty_until_next_supply=round(a["qty_until_next_supply"]),
                         affected=a["affected"], affected_forecast=a["affected_forecast"], reason=a["reason"], note=a.get("defer_note"),
                         recommended=_opt_view(a["recommended"]), options=[_opt_view(o) for o in a["options"]])
        week = [d for d in e["days"] if d["day"] < mp["day"] + 7]
        out.append(dict(material=e["material"], name=e["name"], unit_cost=e["unit_cost"], stock=e["stock"], holds=e["holds"],
                        holds_in_stock=e["holds_in_stock"], phased_out=e["phased_out"], risks=e["risks"],
                        pos=[dict(id=p["id"], supplier=p["supplier"], qty=p["qty"], promised=p["promised"], expected=p["expected"],
                                  delayed=p["expected"] != p["promised"], revised=p["revised"], source=(p["sources"] or [None])[-1],
                                  uncertain=p["uncertain"], ordered_day=p["ordered_day"]) for p in e["pos"]],
                        confirmed_7d=round(sum(d["confirmed"] for d in week), 1), forecast_7d=round(sum(d["forecast"] for d in week), 1),
                        confirmed_total=e["confirmed_total"], forecast_total=e["forecast_total"], days=e["days"],
                        demand=[dict(d, qty=round(d["qty"], 2)) for d in e["demand"]],
                        forecast=[dict(d, qty=round(d["qty"], 1)) for d in e["forecast"]], alert=alert,
                        needed_by=sorted({d["order"] for d in e["demand"]})))
    rank = {"high": 0, "warn": 1, "info": 2}
    out.sort(key=lambda x: (x["alert"] is None, rank.get((x["alert"] or {}).get("severity"), 3), (x["alert"] or {}).get("day") or 99, x["material"]))
    return out


def _purchases(rev, inputs):
    """Proposed purchases in this revision, with what the simulator's dry run says it would execute."""
    mp = rev.get("materials") or {}
    recs = {p["material"]: p for p in mp.get("purchases", [])}
    out = []
    for v in rev.get("purchases", []):
        r = recs.get(v["material"], {})
        o = r.get("option") or {}
        out.append(dict(material=v["material"], supplier=v["supplier"], qty=v["requested"], executed=v["executed"], arrival_day=v["arrival_day"],
                        expedite=v["expedite"], basis=r.get("basis"), shortage_day=r.get("shortage_day"), reason=r.get("reason"),
                        need=o.get("need"), excess=o.get("excess"), premium=o.get("premium"), value=o.get("value"), avoids=o.get("avoids"),
                        matches=(v["executed"], v["executed_supplier"], bool(v["executed_expedite"])) == (v["requested"], v["supplier"], v["expedite"])))
    return out


def _watch(svc, b, inputs, issues):
    day, out = b["day"], []
    for p in inputs["pos"].values():
        if p["source"] and not (p["promised_arrival"] == day and p["expected"] != day):
            exp = f"Day {p['expected']}" if p["expected"] else "unknown"
            out.append(dict(material=p["material"], text=f"{p['material']} delivery delayed ({p['supplier']} {p['id']}). Expected arrival moved from Day {p['promised_arrival']} to {exp}.",
                            when=f"Arrives {exp}", source=p["source"]))
        elif p["promised_arrival"] < day:
            out.append(dict(material=p["material"], text=f"{p['material']} {p['id']} overdue since Day {p['promised_arrival']}; arrival unconfirmed.", when="Overdue", source=None))
    listed = {w["source"] for w in out}
    for i in issues:
        if i["kind"] == "supplier_delay" and not i["drives"] and not ({x["id"] for x in i["sources"]} & listed):
            out.append(dict(material=i["title"], text=f"{i['title']} {i['impact']}", when="Future", source=i["sources"][0]["id"]))
        if i["kind"] == "ecn":
            out.append(dict(material=i["title"], text=i["impact"], when="ECN", source=i["sources"][0]["id"] if i["sources"] else None))
    for pid in inputs["needs_review"]:
        out.append(dict(material=inputs["pos"][pid]["material"], text=f"{pid} arrival uncertain: runs using it need review.", when="Today", source=None))
    mp = inputs.get("materials") or {}
    alerts = [e for e in mp.get("materials", []) if e["alert"]]
    rank = {"high": 0, "warn": 1, "info": 2}
    alerts.sort(key=lambda e: (rank[e["alert"]["severity"]], e["alert"]["day"], e["material"]))
    mat_rows = []
    for e in alerts:
        a = e["alert"]
        src = "confirmed orders" if a["kind"] == "confirmed" else "forecast only"
        rec = a["recommended"]
        act = (f"{rec['label']} {rec['qty']}, arrives Day {rec['eta']}" if rec["kind"] in ("normal", "expedite") else rec["label"])
        when = ("In today's plan" if a["status"] == "Decision due today" else
                (f"Decide by Day {a['decision_day']}" if a["decision_day"] else a["status"]))
        mat_rows.append(dict(material=e["material"], kind="shortage", severity=a["severity"], status=a["status"],
                             text=f"{e['material']}: {a['qty']:.0f} short on Day {a['day']} ({src}). {act}.", when=when, source=None))
    return mat_rows + out


def _materials_meta(inputs):
    mp = inputs.get("materials")
    if not mp:
        return None
    sup = {k: dict(on_time=v["on_time"], mean_late=v["mean_late"], p80_late=v["p80_late"], samples=v["samples"]) for k, v in mp["supplier_stats"].items()}
    mf = inputs.get("mfacts") or {}
    return dict(day=mp["day"], horizon_end=mp["horizon_end"], assumptions=mp["assumptions"], suppliers=sup, compute_s=mp.get("compute_s"),
                ecns=[dict(product=e["product"], remove=e["remove"], add=e["add"], qty=e["qty"], effective_day=e["effective_day"], source=e["source"],
                           uncertain=e["uncertain"]) for e in mf.get("ecns", [])],
                holds=[dict(material=h["material"], qty=h["qty"], day=h["day"], source=h["source"],
                            applied="already in stock" if h["day"] < mp["day"] else ("removed today after arrivals" if h["day"] == mp["day"] else f"removed on Day {h['day']}"))
                       for h in mf.get("holds", [])],
                purchases_today=len(mp["purchases"]))


def snapshot(svc):
    b = svc.briefing
    base = dict(version=svc.version, status=svc.status, status_text=svc.status_text, now=time.time(), day_result=svc.day_result)
    if not b:
        return base
    inputs = svc._inputs(b)
    svc._inputs_cache = inputs
    issues = [_issue_view(svc, it, b) for it in svc.issues.values()]
    issues.sort(key=lambda i: (not i["drives"], {"down": 0, "warn": 1, "info": 2}[i["severity"]], i["id"]))
    rev = svc.latest()
    if rev and rev["validation"].get("changes"):
        issues.insert(0, dict(id=f"check|{rev['id']}", kind="check", title="Simulator check reduced runs.",
                              impact=f"{len(rev['validation']['changes'])} run(s) cut to what the simulator can process today.",
                              severity="warn", drives=True, uncertain=rev["validation"]["changes"][:5], sources=[], ai=[]))
    review = None
    if rev and rev.get("draft"):
        rows, total = _rows(svc, rev, b)
        timing = dict(event_to_ready_s=round(rev["ready_at"] - rev["event_at"], 3),
                      event_to_screen_s=round(rev["rendered_at"] - rev["event_at"], 2) if rev["rendered_at"] else None)
        review = dict(revision=rev["id"], day=rev["day"], ok=rev["ok"], original_label=rev["original_label"], rows=rows, total_runs=total,
                      overtime=rev["plan"].get("overtime", {}), attempts=rev["validation"].get("attempts", []),
                      changes=rev["validation"].get("changes", []), explanations=rev["draft"]["explanations"], timing=timing,
                      affected=_affected(svc, rev, b), rejected=rev.get("rejected"),
                      outdated=svc.status in ("recalculating",), runs=rev["runs"], purchases=_purchases(rev, inputs),
                      original_purchases=rev.get("original_purchases", []))
    caps = rev["draft"]["capacity"] if rev and rev.get("draft") else {}
    used = (rev["validation"].get("dry_run") or {}).get("capacity_used", {}) if rev else {}
    machines = []
    for s in STATIONS:
        st = svc.master["stations"][s]
        it = svc.issues.get(("station", s), {})
        f = it.get("fact") or {}
        est = f.get("estimated_days")
        machines.append(dict(station=s, name=st["name"], status=b["station_status"][s].title(), nominal=st["capacity_min_per_day"],
                             usable=caps.get(s, {}).get("available"), planned=used.get(s, {}).get("used"),
                             overtime=(rev["plan"].get("overtime", {}).get(s, 0) if rev else 0),
                             recovery=(f"About {est:g} day(s) from day {it['sources'][-1]['day']} (estimate, unconfirmed)" if est else
                                       ("Unknown" if b["station_status"][s] != "UP" else "—")),
                             source=caps.get(s, {}).get("source")))
    production = []
    pr = {p["order"]: p for p in rev["draft"]["priority"]} if rev and rev.get("draft") else {}
    by_order = {}
    if rev and rev.get("draft"):
        for (oid, station), reasons in order_constraints(rev["draft"]).items():
            by_order.setdefault(oid, []).extend(f"{station}: {reason}" for reason in reasons)
    plan_by = {}
    for r in (rev["runs"] if rev else []):
        plan_by.setdefault(r["order"], []).append(dict(station=r["station"], qty=r["requested"], good=r["good"]))
    for o in sorted(b["orders"], key=lambda o: (o["due"], -o["penalty_per_day"])):
        p = pr.get(o["id"], {})
        reasons = by_order.get(o["id"], [])
        if p.get("blocked_by"):
            risk = "Blocked by " + ", ".join(p["blocked_by"])
            if not reasons:
                reasons = [f"Remaining work needs {', '.join(p['blocked_by'])}, currently down."]
        elif p.get("cod"):
            risk = "At risk"
            if not reasons:
                reasons = ["Little or no time left before the due date given the remaining station work."]
        else:
            risk = "Constrained" if reasons else "On track"
        production.append(dict(order=o["id"], product=o["product"], qty=o["qty"], due=o["due"], rush=o["rush"], penalty=o["penalty_per_day"],
                               wip=[dict(station=s, done=o["wip"][s]) for s in sorted(o["wip"])], risk=risk, risk_reasons=reasons,
                               planned=plan_by.get(o["id"], [])))
    key = (svc.version, b["day"])
    cached = getattr(svc, "_outlook_cache", None)
    if not cached or cached[0] != key:
        cached = svc._outlook_cache = (key, build_outlook(svc, b, rev, inputs))
    sub = svc.submission or svc.previous_submission
    return dict(base, day=b["day"], last_day=b["last_day"], clock=b.get("clock"), review=review,
                issues=issues, watch=_watch(svc, b, inputs, issues), machines=machines, production=production, outlook=cached[1],
                materials=_materials(svc, b, inputs), later_warnings=svc.later_warnings,
                materials_meta=_materials_meta(inputs),
                submission=None if not sub else dict(day=sub["day"], revision=sub["revision"], at=sub["at"], by=sub["by"],
                                                      runs=len(sub["plan"]["runs"]), current=sub is svc.submission),
                rejections=svc.rejections[-3:])

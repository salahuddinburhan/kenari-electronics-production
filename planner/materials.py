"""Material forecasting and replenishment (Milestone 3). Deterministic code; the AI only supplies parsed message facts.

material_plan(master, briefing, facts) ->
  demand     confirmed demand by day, order and consuming station (multi-day projection of our own production
             planner with unlimited material, routing, WIP and the ECN-effective BOM), plus forecast demand from
             history/ for orders not yet received, kept separate;
  supply     usable stock, quality holds applied once, open POs with original promise, revised ETA from messages
             (stacked in message order, each notice once) and history-based slip risk (never added on top of a notice);
  walk       day-by-day balance, arrivals credited before consumption, holds after arrivals (as the simulator does);
  alerts     first shortage per material: day, quantity, affected orders, last normal-order day, decision day,
             options (wait / reschedule / normal purchase per supplier / expedite) with late penalty avoided,
             premium, excess stock, holding and obsolete exposure, and a recommendation.
Purchases whose decision day has come are returned for today's plan; they go through the same dry run and approval.

facts (normalised by the service from validated message facts):
  delays  [dict(source, msg_day, supplier, material, lo, hi, delay_days, uncertain)]
  holds   [dict(source, material, qty, day, uncertain)]
  ecns    [dict(source, product, remove, add, qty, station, effective_day, uncertain)]
  outages_by_day {day: {station: minutes lost}}, scrap_by_day {day: {station | (station, product): rate}}
"""
import copy
import math

from . import history as H
from .production import INF, _Ctx, _simulate, effective_capacity

EPS = 1e-6
HORIZON = 20          # days projected (capped at the scenario's last day)
COVER_DAYS = 5        # a purchase covers the deficit up to its arrival + this many days
DEFAULT_PENALTY = 250  # RM/day for forecast orders when no open order gives a better figure


def _route(master, product):
    return sorted(master["products"][product]["routing_min_per_unit"])


def round_qty(need, opt):
    """Same rounding the simulator applies: at least the MOQ, then up to the order multiple."""
    q = max(int(math.ceil(need - EPS)), opt["moq"])
    return int(math.ceil(q / opt["order_multiple"]) * opt["order_multiple"])


# ---------------------------------------------------------------- BOM with ECNs
def effective_bom(master, ecns, product, day):
    """Mirrors the simulator: ECNs in effective-day order; remove the replaced line, append the new one."""
    lines = [dict(l) for l in master["products"][product]["bom"]]
    for e in sorted(ecns or [], key=lambda e: (e["effective_day"], str(e.get("source")))):
        if e["product"] != product or day < e["effective_day"]:
            continue
        station = e.get("station")
        if e.get("remove"):
            old = [l for l in lines if l["material"] == e["remove"]]
            station = station or (old[0]["station"] if old else None)
            lines = [l for l in lines if l["material"] != e["remove"]]
        if e.get("add") and e.get("qty"):
            lines.append(dict(material=e["add"], qty=e["qty"], station=station or _route(master, product)[0]))
    return lines


def bom_today(master, ecns, day):
    """{product: lines} for products whose BOM differs from master data today (production draft override)."""
    out = {}
    for p in master["products"]:
        lines = effective_bom(master, ecns, p, day)
        if lines != master["products"][p]["bom"]:
            out[p] = lines
    return out


# ---------------------------------------------------------------- supply: POs and holds
def revise_pos(master, purchase_orders, delays, today, sup_stats):
    """Best expected arrival per open PO. A notice moves a PO when the PO existed before the notice, matches its
    supplier/material and its current expected date lies in the notice window; notices stack in message order like
    the simulator, a repeated notice (same supplier, window and delay) counts once, and history is never added on
    top of a notice. Without a notice the promise stands; history gives the slip risk (p80) shown as uncertainty."""
    out = {}
    ds = sorted(delays or [], key=lambda d: (d["msg_day"], str(d["source"])))
    for po in purchase_orders:
        exp, srcs, unc, applied = po["promised_arrival"], [], [], set()
        for d in ds:
            if exp is None:
                break
            if po.get("ordered_day", 0) >= d["msg_day"]:
                continue  # placed after the notice: not covered by it
            if d.get("supplier") and d["supplier"] != po["supplier"]:
                continue
            if d.get("material") and d["material"] != po["material"]:
                continue
            lo, hi = d.get("lo"), d.get("hi")
            key = (d.get("supplier"), d.get("material"), lo, hi, d.get("delay_days"))
            if key in applied:  # the same notice repeated in another message: one delay, not two
                unc.append(f"Repeated notice {d['source']} not applied again.")
                continue
            if (lo is not None and exp < lo) or (hi is not None and exp > hi):
                continue
            if lo is None and hi is None and exp < d["msg_day"]:
                continue
            applied.add(key)
            srcs.append(d["source"])
            if d.get("delay_days"):
                exp = exp + int(math.ceil(d["delay_days"]))
            else:
                exp = None
                unc.append(f"Delay notice {d['source']} gives no new date: ETA unknown, not counted as supply.")
            unc += [u for u in d.get("uncertain") or [] if u not in unc]
        st = sup_stats.get(po["supplier"], {})
        if exp is not None and exp < today:
            unc.append(f"Overdue since Day {exp} with no new date: assumed to arrive Day {today + 1} (unconfirmed; chase the supplier).")
            exp = today + 1
        slip = 0 if srcs else st.get("p80_late", 0)
        if srcs and exp is not None:
            unc.append("ETA from the supplier notice (an estimate); supplier history is not added on top.")
        out[po["id"]] = dict(id=po["id"], material=po["material"], supplier=po["supplier"], qty=po["qty"],
                             ordered_day=po.get("ordered_day", 0), promised=po["promised_arrival"], expected=exp,
                             revised=bool(srcs), sources=srcs, uncertain=unc, slip_p80=slip,
                             on_time=st.get("on_time"))
    return out


def hold_schedule(holds, today):
    """Quality holds by the day the simulator removes the stock. A hold dated before today is already in the
    briefing stock and is not subtracted again; today's or a future hold is applied once on its day."""
    out, done = {}, []
    for h in holds or []:
        if h["day"] < today:
            done.append(h)
        else:
            out.setdefault(h["material"], {}).setdefault(h["day"], []).append(h)
    return out, done


# ---------------------------------------------------------------- confirmed demand: multi-day projection
def project_production(master, b, horizon_end, outages_by_day=None, scrap_by_day=None):
    """Run our production planner forward day by day with unlimited material: when each order would consume what,
    where. Today uses the briefing station status; later days use outages known from messages."""
    outages_by_day, scrap_by_day = outages_by_day or {}, scrap_by_day or {}
    orders = copy.deepcopy(b["orders"])
    last = dict(b.get("last_product_on_station", {}))
    inf = {m: INF for m in master["materials"]}
    days, finish, cons = {}, {}, {}
    for t in range(b["day"], horizon_end + 1):
        live = [o for o in orders if o["id"] not in finish]
        if not live:
            break
        status = b.get("station_status", {}) if t == b["day"] else {}
        bt = dict(day=t, orders=live, stock=inf, station_status=status, last_product_on_station=last)
        cap = effective_capacity(master, bt, outages_by_day.get(t))
        ctx = _Ctx(master, bt, cap, scrap_by_day.get(t), False, None)
        sim = _simulate(ctx, {})
        days[t] = sim["runs"]
        for r in sim["runs"]:
            last[r["station"]] = r["product"]
        for o in live:
            o["wip"] = dict(sim["done"][o["id"]])
            if o["wip"][_route(master, o["product"])[-1]] >= o["qty"]:
                finish[o["id"]] = t
    return dict(runs=days, finish=finish)


def confirmed_demand(master, b, proj, ecns):
    orders = {o["id"]: o for o in b["orders"]}
    out = []
    for t, runs in sorted(proj["runs"].items()):
        for r in runs:
            o = orders[r["order"]]
            for l in effective_bom(master, ecns, r["product"], t):
                if l["station"] == r["station"]:
                    out.append(dict(day=t, order=r["order"], product=r["product"], station=r["station"], material=l["material"],
                                    qty=r["qty"] * l["qty"], units=r["qty"], kind="confirmed", due=o["due"], penalty=o["penalty_per_day"],
                                    finish=proj["finish"].get(r["order"])))
    return out


# ---------------------------------------------------------------- forecast demand
def forecast_demand(master, b, horizon_end, ecns, hist):
    """Expected demand from orders not received yet. Assumptions (shown to the planner): each product keeps its
    historical order rate and mean size; orders arrive from tomorrow; production starts the day an order
    arrives and advances one station per day; materials follow the BOM effective on the consumption day."""
    stats = hist["orders"]["products"]
    pens = [o["penalty_per_day"] for o in b["orders"] if not o.get("rush")]
    penalty = round(sum(pens) / len(pens)) if pens else DEFAULT_PENALTY
    out = []
    for p, st in sorted(stats.items()):
        if p not in master["products"]:
            continue
        route = _route(master, p)
        units = st["per_day"] * st["mean_qty"]
        for r in range(b["day"] + 1, horizon_end + 1):
            pid = f"forecast {p} Day {r}"
            for k, s in enumerate(route):
                t = r + k
                if t > horizon_end:
                    break
                for l in effective_bom(master, ecns, p, t):
                    if l["station"] == s:
                        out.append(dict(day=t, order=pid, product=p, station=s, material=l["material"], qty=units * l["qty"], units=units,
                                        kind="forecast", due=r + int(round(st["mean_lead"])), penalty=penalty, weight=st["per_day"],
                                        finish=r + len(route) - 1, arrival=r))
    assumptions = [
        f"New orders arrive at the historical rate ({hist['orders']['orders_per_day']:.1f} orders/day over {hist['orders']['days']} days), "
        "product mix and mean order size from history/orders_history.csv.",
        "Forecast orders start the day they arrive and move one station per day; due = arrival + mean requested lead for the product.",
        f"Late penalty for forecast orders: RM {penalty}/day (mean of open non-rush orders), weighted by the expected number of orders.",
        "Forecast demand is an expected value, kept separate from confirmed demand; it drives early warnings and, at the order "
        "deadline, a purchase recommendation for approval.",
    ]
    return out, assumptions


# ---------------------------------------------------------------- walk and allocation
def _days(today, h):
    return list(range(today, h + 1))


def walk(stock0, arrivals, holds, conf, fc, days):
    """Balance per day: arrivals first, then quality holds (min of hold and stock, as the simulator), then use."""
    rows, bc, bt = [], stock0, stock0
    for t in days:
        a = arrivals.get(t, 0)
        bc += a; bt += a
        hq = sum(h["qty"] for h in holds.get(t, []))
        hc, ht = min(hq, max(0, bc)), min(hq, max(0, bt))
        bc -= hc; bt -= ht
        c, f = conf.get(t, 0), fc.get(t, 0)
        bc -= c; bt -= c + f
        rows.append(dict(day=t, arrivals=a, hold=ht, confirmed=c, forecast=f, balance_confirmed=bc, balance_total=bt))
    return rows


def _allocate(demands, supply, days, key):
    """Greedy: each demand (in `key` order) takes material on the earliest day >= its need day without taking what
    was already promised to earlier demands. Returns delay per order (days beyond its need day; past horizon -> H+1)."""
    C, c = {}, 0.0
    for t in days:
        c += supply.get(t, 0); C[t] = c
    A = {t: 0.0 for t in days}
    delay = {}
    for d in sorted(demands, key=key):
        rem, worst = d["qty"], 0
        for x in days:
            if rem <= EPS:
                break
            if x < d["day"]:
                continue
            avail = min(C[y] - A[y] for y in days if y >= x)
            if avail <= EPS:
                continue
            take = min(avail, rem)
            for y in days:
                if y >= x:
                    A[y] += take
            rem -= take
            worst = max(worst, x - d["day"])
        if rem > EPS:
            worst = days[-1] + 1 - d["day"]
        delay[d["order"]] = max(delay.get(d["order"], 0), worst)
    return delay


def _late_days(finish, due, last_day):
    return max(0, min(finish, last_day + 1) - due)


def _late_cost(delays, info, horizon_end, last_day):
    total, rows = 0.0, []
    for oid, dly in delays.items():
        if dly <= 0:
            continue
        i = info[oid]
        fin = i["finish"] if i["finish"] is not None else horizon_end + 1
        inc = (_late_days(fin + dly, i["due"], last_day) - _late_days(fin, i["due"], last_day)) * i["penalty"] * i.get("weight", 1)
        total += inc
        rows.append(dict(order=oid, delay=dly, late_cost=round(inc, 1), due=i["due"], finish=fin, kind=i["kind"]))
    return total, rows


# ---------------------------------------------------------------- alerts and options
def _supply_series(stock0, arrivals, rows, days):
    s = {days[0]: stock0}
    for r in rows:
        s[r["day"]] = s.get(r["day"], 0) + r["arrivals"] - r["hold"]
    return s


def _options(master, mat, ctx, alert):
    today, Hd, last_day = ctx["today"], ctx["horizon_end"], ctx["last_day"]
    days, info, demands = ctx["days"], ctx["info"], ctx["demands"]
    mm = master["materials"][mat]
    unit = mm["unit_cost"]
    exp_cfg = master["expedite"]
    base_supply = ctx["supply"]
    need_day = alert["day"]
    phased_out = ctx["phased_out"]
    hold_rate = master["costs"]["holding_rate_per_day"]
    min_pf = min([o["price_factor"] for o in mm["supplier_options"]] or [1])

    def fifo(d):
        return (d["day"], d["due"], d["order"])

    def by_due(d):
        return (d["due"], d["day"], d["order"])

    def balances(extra):
        bal, out = 0.0, {}
        for t in days:
            bal += base_supply.get(t, 0) + extra.get(t, 0)
            bal -= ctx["use"].get(t, 0)
            out[t] = bal
        return out

    base_bal = balances({})

    floor = ctx.get("floor") or {}  # {order: days the order already waits for OTHER materials (their chosen options)}

    def cost_of(arrival, qty, key=fifo, want_raw=False):
        """Late penalty with this material's delay per order, never less than the delay other materials already
        impose: an earlier arrival of one part saves nothing while the run still waits for another part."""
        sup = dict(base_supply)
        if arrival is not None and arrival <= Hd:
            sup[arrival] = sup.get(arrival, 0) + qty
        raw = _allocate(demands, sup, days, key)
        late, rows = _late_cost({o: max(d, floor.get(o, 0)) for o, d in raw.items()}, info, Hd, last_day)
        return (late, rows, raw) if want_raw else (late, rows)

    def excess(arrival, qty):
        if arrival is None or arrival > Hd:
            return 0.0, 0.0, 0.0
        bal = balances({arrival: qty})
        hold = sum(max(0, bal[t]) - max(0, base_bal[t]) for t in days if t >= arrival) * unit * hold_rate
        left = max(0, bal[Hd]) - max(0, base_bal[Hd])
        obsolete = left * unit if phased_out else 0.0
        return hold, left, obsolete

    def need_for(arrival):
        end = min(Hd, arrival + COVER_DAYS)
        return max(0.0, -min(base_bal[t] for t in days if t <= end)), max(0.0, -min(ctx["conf_bal"][t] for t in days if t <= end))

    wait_late, wait_rows, wait_raw = cost_of(None, 0, want_raw=True)
    nxt = [p for p in ctx["pos"] if p["expected"] is not None and need_day < p["expected"] <= Hd]
    nxt_txt = (f"next PO {nxt[0]['id']} ({nxt[0]['qty']}) expected Day {nxt[0]['expected']}" if nxt else "no further supply on order")
    opts = [dict(kind="wait", label="Wait", supplier=None, qty=0, eta=None, expedite=False, late_cost=round(wait_late, 1),
                 premium=0.0, price_premium=0.0, holding=0.0, obsolete=0.0, excess=0, risk=None, delays=wait_rows, raw=wait_raw,
                 detail=f"Wait for supply on order: {nxt_txt}.")]
    resch_late, resch_rows, resch_raw = cost_of(None, 0, by_due, want_raw=True)
    if resch_late + 1 < wait_late:
        deferred = [r for r in resch_rows if r["kind"] == "confirmed"]
        holds_due = all(r["late_cost"] == 0 for r in deferred)
        opts.append(dict(kind="reschedule", label="Reschedule", supplier=None, qty=0, eta=None, expedite=False, late_cost=round(resch_late, 1),
                         premium=0.0, price_premium=0.0, holding=0.0, obsolete=0.0, excess=0, risk=None, delays=resch_rows, raw=resch_raw,
                         detail="Give the material to the earliest due orders and move later-due work after the next arrival"
                                + (f" ({', '.join(r['order'] for r in deferred[:4])}); their due dates still hold." if holds_due and deferred else ".")))
    sup_stats = ctx["sup_stats"]
    for o in mm["supplier_options"]:
        for exp in (False, True):
            lead = exp_cfg["lead_days"] if exp else o["lead_days"]
            if exp and o["lead_days"] <= exp_cfg["lead_days"]:
                continue
            eta = today + lead
            need, need_conf = need_for(eta)
            if need <= EPS:
                need, need_conf = alert["qty"], alert.get("confirmed_qty", 0)
            st = sup_stats.get(o["supplier"], {})
            # candidate sizes: bridge to the next supply, confirmed need, full need (incl. forecast) up to arrival + cover
            cands = sorted({round_qty(min(x, need), o) for x in (alert["qty_until_next_supply"], alert["qty"], need_conf, need) if x > EPS})
            best_c = None
            for q in cands:
                if exp:
                    late, rows, raw = cost_of(eta, q, want_raw=True)
                    risk_txt = "Expedite assumed to arrive on time (no expedite history)."
                else:  # expected late cost over the supplier's historical slip distribution
                    late, rows, raw = 0.0, None, None
                    for k, p in (st.get("dist") or {0: 1.0}).items():
                        lk, rk, rawk = cost_of(eta + k, q, want_raw=True)
                        late += p * lk
                        rows = rows if rows is not None else rk
                        raw = raw if raw is not None else rawk  # delays at the promised arrival
                    risk_txt = (f"{o['supplier']} on time {round(100 * st.get('on_time', 1))}% historically; p80 slip {st.get('p80_late', 0)} day(s)."
                                if st else "No delivery history.")
                premium = q * unit * o["price_factor"] * (exp_cfg["price_factor"] - 1) if exp else 0.0
                price_prem = q * unit * (o["price_factor"] - min_pf)
                hold, left, obs = excess(eta, q)
                c = dict(kind="expedite" if exp else "normal", label=("Expedite " if exp else "Buy ") + o["supplier"], supplier=o["supplier"],
                         qty=q, need=round(min(need, q), 2), need_confirmed=round(need_conf, 2), eta=eta, lead=lead, expedite=exp,
                         moq=o["moq"], multiple=o["order_multiple"], excess=round(max(0.0, q - need), 2), left_at_horizon=round(left, 2),
                         late_cost=round(late, 1), premium=round(premium, 1), price_premium=round(price_prem, 1), holding=round(hold, 1),
                         obsolete=round(obs, 1), value=round(q * unit * o["price_factor"] * (exp_cfg["price_factor"] if exp else 1), 1),
                         in_time=eta <= need_day, risk=risk_txt, delays=rows or [], slip_p80=0 if exp else st.get("p80_late", 0),
                         last_order_day=need_day - lead, on_time=None if exp else st.get("on_time"),
                         sizes=len(cands), raw=raw, detail=None if q >= need - EPS else f"Covers {q} of {need:.0f} needed to Day {min(Hd, eta + COVER_DAYS)}; rest by a later order.")
                c["total"] = c["late_cost"] + c["premium"] + c["price_premium"] + c["holding"] + c["obsolete"]
                if best_c is None or c["total"] < best_c["total"] - 1:
                    best_c = c
            opts.append(best_c)
    for x in opts:
        x["total"] = round(x["late_cost"] + x["premium"] + x["price_premium"] + x["holding"] + x["obsolete"], 1)
        x["avoids"] = round(max(0.0, wait_late - x["late_cost"]), 1)
    rank = {"wait": 0, "reschedule": 1, "normal": 2, "expedite": 3}
    best = min(opts, key=lambda x: (round(x["total"]), rank[x["kind"]], -(x.get("on_time") or 0)))
    return opts, best


def material_plan(master, b, facts=None, hist=None, horizon=HORIZON):
    facts = facts or {}
    hist = hist or H.load()
    today, last_day = b["day"], b.get("last_day", b["day"] + horizon)
    Hd = max(today, min(last_day, today + horizon))
    days = _days(today, Hd)
    ecns = facts.get("ecns", [])
    sup_stats = hist["suppliers"]
    pos = revise_pos(master, b.get("purchase_orders", []), facts.get("delays", []), today, sup_stats)
    holds, past_holds = hold_schedule(facts.get("holds", []), today)
    proj = project_production(master, b, Hd, facts.get("outages_by_day"), facts.get("scrap_by_day"))
    conf = confirmed_demand(master, b, proj, ecns)
    fc, assumptions = forecast_demand(master, b, Hd, ecns, hist)
    final_used = {l["material"] for p in master["products"] for l in effective_bom(master, ecns, p, last_day)}
    mats = sorted(set(b.get("stock", {})) | {p["material"] for p in pos.values()} | {d["material"] for d in conf} |
                  {d["material"] for d in fc} | set(holds))
    out, purchases, caps, pending = [], [], {}, []
    for m in mats:
        if m not in master["materials"]:
            continue
        mpos = sorted([p for p in pos.values() if p["material"] == m], key=lambda p: (p["expected"] is None, p["expected"] or 0, p["id"]))
        arrivals = {}
        for p in mpos:
            if p["expected"] is not None and p["expected"] <= Hd:
                arrivals[p["expected"]] = arrivals.get(p["expected"], 0) + p["qty"]
        cdem = [d for d in conf if d["material"] == m]
        fdem = [d for d in fc if d["material"] == m]
        cday, fday = {}, {}
        for d in cdem:
            cday[d["day"]] = cday.get(d["day"], 0) + d["qty"]
        for d in fdem:
            fday[d["day"]] = fday.get(d["day"], 0) + d["qty"]
        stock0 = b.get("stock", {}).get(m, 0)
        rows = walk(stock0, arrivals, holds.get(m, {}), cday, fday, days)
        by_order = {}
        for d in cdem:
            k = (d["order"], d["station"])
            e = by_order.setdefault(k, dict(order=d["order"], product=d["product"], station=d["station"], qty=0, first_day=d["day"],
                                            last_day=d["day"], due=d["due"], kind="confirmed"))
            e["qty"] += d["qty"]; e["last_day"] = max(e["last_day"], d["day"])
        fprod = {}
        for d in fdem:
            e = fprod.setdefault((d["product"], d["station"]), dict(order=f"forecast {d['product']}", product=d["product"], station=d["station"], qty=0,
                                                                     first_day=d["day"], last_day=d["day"], kind="forecast"))
            e["qty"] += d["qty"]; e["last_day"] = max(e["last_day"], d["day"])
        entry = dict(material=m, name=master["materials"][m]["name"], unit_cost=master["materials"][m]["unit_cost"], stock=stock0,
                     holds=[dict(day=h["day"], qty=h["qty"], source=h["source"]) for hs in holds.get(m, {}).values() for h in hs],
                     holds_in_stock=[dict(day=h["day"], qty=h["qty"], source=h["source"]) for h in past_holds if h["material"] == m],
                     pos=mpos, days=[dict(r, balance_confirmed=round(r["balance_confirmed"], 2), balance_total=round(r["balance_total"], 2),
                                         confirmed=round(r["confirmed"], 2), forecast=round(r["forecast"], 2)) for r in rows],
                     demand=sorted(by_order.values(), key=lambda e: (e["first_day"], e["order"], e["station"])),
                     forecast=sorted(fprod.values(), key=lambda e: (e["first_day"], e["product"])),
                     confirmed_total=round(sum(cday.values()), 2), forecast_total=round(sum(fday.values()), 2),
                     phased_out=m not in final_used, alert=None, risks=[])
        cshort = next((r for r in rows if r["balance_confirmed"] < -EPS), None)
        tshort = next((r for r in rows if r["balance_total"] < -EPS), None)
        # slip risk: shortage that appears if an un-noticed PO slips by its supplier's p80
        for p in mpos:
            if p["expected"] is not None and p["expected"] > Hd:
                note = f"Expected Day {p['expected']}, after the projection horizon (Day {Hd}): shown, not counted in the balance."
                if note not in p["uncertain"]:
                    p["uncertain"].append(note)
                continue  # outside the window: no in-window balance or slip-risk effect
            if p["expected"] is None or p["revised"] or not p["slip_p80"]:
                continue
            arr2 = dict(arrivals)
            arr2[p["expected"]] -= p["qty"]
            if p["expected"] + p["slip_p80"] <= Hd:
                arr2[p["expected"] + p["slip_p80"]] = arr2.get(p["expected"] + p["slip_p80"], 0) + p["qty"]
            r2 = next((r for r in walk(stock0, arr2, holds.get(m, {}), cday, fday, days) if r["balance_confirmed"] < -EPS), None)
            if r2 and (not cshort or r2["day"] < cshort["day"]):
                p["uncertain"].append(f"At risk: a {p['slip_p80']}-day slip (p80 for {p['supplier']}) would leave "
                                      f"{-r2['balance_confirmed']:.0f} short on Day {r2['day']}.")
                entry["risks"].append(dict(po=p["id"], day=r2["day"], qty=round(-r2["balance_confirmed"], 1), slip=p["slip_p80"]))
        for p in mpos:
            if p["expected"] is None:
                entry["risks"].append(dict(po=p["id"], day=None, qty=p["qty"], slip=None))
        short = cshort or tshort
        if short:
            kind = "confirmed" if cshort and (not tshort or cshort["day"] <= tshort["day"]) else "forecast"
            short = cshort if kind == "confirmed" else tshort
            bal_key = "balance_confirmed" if kind == "confirmed" else "balance_total"
            day_short = -short[bal_key]
            nxt_arr = next((t for t in sorted(arrivals) if t > short["day"] and arrivals[t] > 0), None)
            until = [r for r in rows if r["day"] >= short["day"] and (nxt_arr is None or r["day"] < nxt_arr)]
            qty_until = max(-r[bal_key] for r in until) if until else day_short
            info = {}
            for d in cdem + fdem:
                info.setdefault(d["order"], dict(due=d["due"], penalty=d["penalty"], finish=d.get("finish"), kind=d["kind"], weight=d.get("weight", 1)))
            demands = [dict(day=d["day"], qty=d["qty"], order=d["order"], due=d["due"]) for d in cdem + fdem]
            alert = dict(kind=kind, day=short["day"], qty=round(day_short, 2), qty_until_next_supply=round(qty_until, 2),
                         next_supply_day=nxt_arr, confirmed_qty=round(max(0, -min(r["balance_confirmed"] for r in rows)), 2),
                         today=short["day"] == today)
            ctx = dict(today=today, horizon_end=Hd, last_day=last_day, days=days, info=info, demands=demands,
                       supply=_supply_series(stock0, arrivals, rows, days), use={r["day"]: r["confirmed"] + r["forecast"] for r in rows},
                       conf_bal={r["day"]: r["balance_confirmed"] for r in rows}, pos=mpos, sup_stats=sup_stats,
                       phased_out=m not in final_used)
            pending.append(dict(m=m, entry=entry, alert=alert, ctx=ctx, kind=kind, short=short, cdem=cdem))
        out.append(entry)
    _choose_jointly(master, pending, today)
    for p in pending:
        _finalise(p, today, purchases, caps)
    return dict(day=today, horizon_end=Hd, materials=out, purchases=purchases, run_caps=caps, assumptions=assumptions,
                pos=list(pos.values()), finish=proj["finish"], supplier_stats=sup_stats,
                confirmed_lines=len(conf), forecast_lines=len(fc))


def _select(opts, kind, today):
    """Recommended option and decision timing for one material, given its option costs."""
    best, notes = min(opts, key=lambda x: (round(x["total"]), {"wait": 0, "reschedule": 1, "normal": 2, "expedite": 3}[x["kind"]],
                                           -(x.get("on_time") or 0))), {}
    if kind == "forecast" and best["kind"] == "expedite":
        # no premium for demand that is not real yet: expedite (2 days) stays available once orders arrive
        alt = min((o for o in opts if o["kind"] != "expedite"), key=lambda o: o["total"])
        notes["defer_note"] = (f"{best['label']} would avoid more estimated penalty, but the demand is forecast only; "
                               f"expedite stays possible until Day {best['last_order_day']} once orders arrive.")
        best = alt
    normals = [o for o in opts if o["kind"] == "normal"]
    if best["kind"] == "normal":
        decide = max(today, best["last_order_day"] - best["slip_p80"]) if best["in_time"] else today
    elif best["kind"] == "expedite":
        decide = max(today, best["last_order_day"]) if best["in_time"] else today
    else:
        decide = None
    due_now = decide is not None and decide <= today
    if kind == "forecast" and best["kind"] in ("normal", "expedite") and due_now:
        # forecast-only: keep waiting for real orders while an in-time normal purchase can still be placed later
        later = [o for o in normals if o["in_time"] and o["last_order_day"] - o["slip_p80"] > today]
        if later:
            alt = max(later, key=lambda o: (o["last_order_day"] - o["slip_p80"], -o["total"]))
            decide = alt["last_order_day"] - alt["slip_p80"]
            due_now = False
            notes["defer_note"] = (f"Forecast demand only: wait for real orders; {alt['label']} by Day {decide} still arrives in time. "
                                   f"({best['label']} today would cost about RM {best['total']:.0f} all-in vs RM {alt['total']:.0f}.)")
            best = alt
    return dict(best=best, decide=decide, due_now=due_now, notes=notes)


def _choose_jointly(master, pending, today, rounds=4):
    """A run needs every material at its station. Each material's options are costed with the delay the other
    materials' chosen options already impose on the same orders, so buying or expediting one part is credited only
    with the penalty it really removes. Start from independent choices (so jointly useful purchases, e.g. two
    expedites for one order, both stay), then re-evaluate a material whenever the others' delays change."""
    chosen = {}
    for p in pending:
        p["ctx"]["floor"], p["floor_src"] = {}, {}
        p["opts"], _ = _options(master, p["m"], p["ctx"], p["alert"])
        p["sel"] = _select(p["opts"], p["kind"], today)
    for p in pending:
        chosen[p["m"]] = p["sel"]["best"].get("raw") or {}
    for _ in range(rounds):
        changed = False
        for p in pending:
            floor, src = {}, {}
            for m2, raw in chosen.items():
                if m2 == p["m"]:
                    continue
                for o, d in raw.items():
                    if d > floor.get(o, 0) and o in p["ctx"]["info"]:
                        floor[o], src[o] = d, m2
            if floor == p["ctx"]["floor"]:
                continue
            p["ctx"]["floor"], p["floor_src"] = floor, src
            p["opts"], _ = _options(master, p["m"], p["ctx"], p["alert"])
            p["sel"] = _select(p["opts"], p["kind"], today)
            raw = p["sel"]["best"].get("raw") or {}
            if raw != chosen[p["m"]]:
                chosen[p["m"]], changed = raw, True
        if not changed:
            break


def _finalise(p, today, purchases, caps):
    m, alert, kind, short, cdem = p["m"], p["alert"], p["kind"], p["short"], p["cdem"]
    opts, sel = p["opts"], p["sel"]
    best, decide, due_now = sel["best"], sel["decide"], sel["due_now"]
    alert.update(sel["notes"])
    wait = opts[0]
    affected = sorted([r for r in wait["delays"]], key=lambda r: (-r["late_cost"], r["order"]))
    alert["affected"] = [r for r in affected if r["kind"] == "confirmed"][:8]
    alert["affected_forecast"] = round(sum(r["late_cost"] for r in affected if r["kind"] == "forecast"), 1)
    floor, src = p["ctx"].get("floor") or {}, p.get("floor_src") or {}
    alert["co_limited"] = [dict(order=o, material=src[o], delay=d) for o, d in sorted(floor.items())
                           if not o.startswith("forecast") and d > 0][:8]
    normals = [o for o in opts if o["kind"] == "normal"]
    lv = [o["last_order_day"] for o in normals if o["last_order_day"] >= today]
    alert["last_normal_order_day"] = max(lv) if lv else None
    alert["last_normal_order_by"] = {o["supplier"]: o["last_order_day"] for o in normals}
    alert["options"] = opts
    alert["decision_day"] = decide
    alert["recommended"] = best
    if best["kind"] in ("wait", "reschedule"):
        alert["status"] = ("Reschedule" if best["kind"] == "reschedule" else
                           ("Early warning" if kind == "forecast" else "Wait for supply"))
    elif due_now:
        alert["status"] = "Decision due today"
    else:
        alert["status"] = "Early warning" if kind == "forecast" else f"Decide by Day {decide}"
        if kind == "forecast" and not alert.get("defer_note"):
            alert["defer_note"] = f"Forecast demand only: no purchase yet; decision on Day {decide} if the shortage is still projected."
    alert["severity"] = "high" if kind == "confirmed" and (due_now or alert["today"]) else ("warn" if kind == "confirmed" or due_now else "info")
    alert["reason"] = _reason(m, alert, best, wait, kind)
    if best["kind"] in ("normal", "expedite") and due_now:
        purchases.append(dict(material=m, supplier=best["supplier"], qty=best["qty"], expedite=best["expedite"], arrival_day=best["eta"],
                              reason=alert["reason"], kind=kind, shortage_day=short["day"], option=_brief(best),
                              basis="forecast" if kind == "forecast" else "confirmed"))
    if best["kind"] == "reschedule":
        for r in best["delays"]:
            if r["kind"] == "confirmed" and r["delay"] > 0:
                for d in cdem:
                    if d["order"] == r["order"] and d["day"] == today:
                        caps[(d["order"], d["station"])] = 0
    p["entry"]["alert"] = alert


def _brief(o):
    return {k: o.get(k) for k in ("kind", "label", "supplier", "qty", "need", "need_confirmed", "eta", "expedite", "moq", "multiple", "excess",
                                  "late_cost", "premium", "price_premium", "holding", "obsolete", "total", "avoids", "value", "risk")}


def _reason(m, a, best, wait, kind):
    src = "confirmed orders" if kind == "confirmed" else "forecast orders (not yet received)"
    head = f"{m}: {a['qty']:.0f} short on Day {a['day']} for {src}"
    if a.get("next_supply_day"):
        head += f"; next supply Day {a['next_supply_day']}"
    if a.get("co_limited"):
        head += "; " + ", ".join(f"{c['order']} also waits {c['delay']} d for {c['material']}" for c in a["co_limited"][:3])
    if best["kind"] == "wait":
        return head + f". Waiting costs about RM {wait['late_cost']:.0f} in late penalty, less than any purchase option."
    if best["kind"] == "reschedule":
        return head + f". {best['detail']} Est. late penalty RM {best['late_cost']:.0f} vs RM {wait['late_cost']:.0f} if work runs in date order."
    txt = (f". {best['label']} {best['qty']} (need {best['need']:.0f}; MOQ {best['moq']}, multiple {best['multiple']}), arrives Day {best['eta']}"
           f"{'' if best['in_time'] else ' — after the shortage day'}: avoids about RM {best['avoids']:.0f} late penalty")
    if best["premium"]:
        txt += f" for RM {best['premium']:.0f} expedite premium"
    if best["excess"] > 0:
        txt += f"; {best['excess']:.0f} above the need stays in stock (holding ~RM {best['holding']:.0f}"
        txt += f", obsolete risk RM {best['obsolete']:.0f})" if best["obsolete"] else ")"
    return head + txt + "."

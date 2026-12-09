"""Deterministic production planner (Milestone 1).

build_draft(master, briefing, outages=...) turns GET /master + GET /briefing into a
draft plan for the current day, plus projections and plain-language reasons.

Rules (see handoff/milestone/01-production-planner.md):
- Fixed routing, station order; a run is limited by WIP from the previous station
  (projected good output, after scrap), the 115% start limit, capacity after setup and stock.
- Priority = cost of delay (late penalty of orders that cannot absorb a day's delay),
  then slack, then setup avoidance (same product as last on the station), then due date.
- A confirmed full outage gets zero capacity and no overtime. Work that still needs the
  down station is held upstream unless allow_prebuild=True; WIP already past it keeps moving.
- Overtime is bought at a working station only when the estimated late-penalty saved
  exceeds its cost.
"""
import math

BASE_SCRAP = 0.005
STATION_SCRAP = {"S5": 0.01}
START_LIMIT = 1.15
INF = 10 ** 9


def _route(master, product):
    return sorted(master["products"][product]["routing_min_per_unit"])


def _good(q, scr):
    return int(round(q * (1 - scr)))  # same rounding as the simulator


def effective_capacity(master, briefing, outages=None):
    """Minutes usable today per station. `outages` = {station: minutes lost today} from a
    confirmed source (e.g. a parsed maintenance message); it overrides the briefing status."""
    out = {}
    for s, st in master["stations"].items():
        nominal = st["capacity_min_per_day"]
        status = briefing.get("station_status", {}).get(s, "UP")
        if status == "DOWN":  # confirmed by the simulator: an outage input can never weaken it
            lost, src = nominal, "briefing status DOWN"
        elif outages and s in outages:
            lost, src = min(nominal, max(0, int(outages[s]))), "confirmed outage input"
        elif status == "DEGRADED":
            lost, src = nominal // 2, "briefing DEGRADED, minutes unknown: assumed 50%"
        else:
            lost, src = 0, "briefing"
        avail = nominal - lost
        out[s] = dict(nominal=nominal, available=avail, lost=lost, full_outage=avail <= 0, source=src,
                      status="DOWN" if avail <= 0 else ("DEGRADED" if lost else "UP"))
    return out


class _Ctx:
    def __init__(self, master, briefing, cap, scrap, allow_prebuild, run_caps, bom=None):
        self.m, self.b, self.cap = master, briefing, cap
        self.bom_over = bom or {}
        self.day = briefing["day"]
        self.allow_prebuild = allow_prebuild
        self.run_caps = run_caps or {}
        self.scrap_over = scrap or {}
        self.orders = {o["id"]: o for o in briefing["orders"]}
        self.info = {oid: self._analyse(o) for oid, o in self.orders.items()}

    def bom(self, product):
        """Effective BOM lines for today (ECN applied when an override is given), else master data."""
        return self.bom_over.get(product, self.m["products"][product]["bom"])

    def scrap(self, s, product):
        return self.scrap_over.get((s, product), self.scrap_over.get(s, STATION_SCRAP.get(s, BASE_SCRAP)))

    def _analyse(self, o):
        p = o["product"]
        route = _route(self.m, p)
        ct = self.m["products"][p]["routing_min_per_unit"]
        y = {s: 1 - self.scrap(s, p) for s in route}
        target, t = {}, o["qty"]          # good units each station must deliver
        for s in reversed(route):
            target[s] = t
            t = math.ceil(t / y[s])
        target[route[0]] = min(target[route[0]], math.ceil(o["qty"] * START_LIMIT))
        rem = {s: max(0, math.ceil((target[s] - o["wip"].get(s, 0)) / y[s])) for s in route}
        rem_min = sum(rem[s] * ct[s] for s in route)
        down = [s for s in route if rem[s] > 0 and self.cap[s]["full_outage"]]
        est = max([math.ceil(rem[s] * ct[s] / self.cap[s]["nominal"]) for s in route if rem[s]] or [0])
        est = max(est, 1 if rem_min else 0) + (1 if down else 0)
        slack = (o["due"] - self.day + 1) - est   # completing on the due day avoids the penalty
        cod = o["penalty_per_day"] if slack <= 0 else 0
        return dict(product=p, route=route, ct=ct, target=target, rem=rem, rem_min=rem_min, blocked_by=down,
                    est_days=est, slack=slack, cod=cod)

    def limit(self, oid, s, done):
        o, inf = self.orders[oid], self.info[oid]
        route, i = inf["route"], inf["route"].index(s)
        y = 1 - self.scrap(s, inf["product"])
        need = max(0, math.ceil((inf["target"][s] - done[oid][s]) / y))
        if i == 0:
            avail = math.ceil(o["qty"] * START_LIMIT) - done[oid][s]
        else:
            avail = done[oid][route[i - 1]] - done[oid][s]
        return max(0, min(need, avail, self.run_caps.get((oid, s), INF)))

    def feeds_outage(self, oid, s):
        inf = self.info[oid]
        i = inf["route"].index(s)
        return [d for d in inf["route"][i + 1:] if self.cap[d]["full_outage"]]


def _simulate(ctx, overtime):
    m, b = ctx.m, ctx.b
    stock = dict(b.get("stock", {}))
    last = dict(b.get("last_product_on_station", {}))
    done = {oid: {s: o["wip"].get(s, 0) for s in ctx.info[oid]["route"]} for oid, o in ctx.orders.items()}
    runs, unmet, held = [], [], []
    used = {}
    for s in sorted(m["stations"]):
        st = m["stations"][s]
        c = ctx.cap[s]
        left = 0 if c["full_outage"] else c["available"] + overtime.get(s, 0)
        cands = {oid for oid, inf in ctx.info.items() if s in inf["route"]}
        while cands:
            best = None
            for oid in sorted(cands):
                lim = ctx.limit(oid, s, done)
                if lim <= 0:
                    continue
                inf = ctx.info[oid]
                if c["full_outage"]:
                    held.append(dict(order=oid, station=s, units=lim, reason=f"{s} is down; WIP waits in front of it"))
                    cands.discard(oid); best = None; break
                blocked = ctx.feeds_outage(oid, s)
                if blocked and not ctx.allow_prebuild:
                    held.append(dict(order=oid, station=s, units=lim, reason=f"held: still needs {', '.join(blocked)}, which is down"))
                    cands.discard(oid); best = None; break
                cod = 0 if blocked else inf["cod"]
                setup_needed = last.get(s) != inf["product"]
                key = (-cod, min(inf["slack"], 5), setup_needed, ctx.orders[oid]["due"], oid)
                if best is None or key < best[0]:
                    best = (key, oid, lim, bool(blocked))
            else:
                if best is None:
                    break
                _, oid, lim, prebuild = best
                cands.discard(oid)
                inf = ctx.info[oid]
                p, ct = inf["product"], inf["ct"][s]
                setup = 0 if last.get(s) == p else st["setup_min"]
                capq = int((left - setup) // ct) if left > setup else 0
                lines = [l for l in ctx.bom(p) if l["station"] == s]
                matq = min([int(stock.get(l["material"], 0) // l["qty"]) for l in lines] or [INF])
                q = min(lim, capq, matq)
                if q < lim:
                    short_m = min(lines, key=lambda l: stock.get(l["material"], 0) // l["qty"])["material"] if lines and matq < capq else None
                    unmet.append(dict(order=oid, station=s, units=lim - q, reason="capacity" if capq <= matq else "material", material=short_m,
                                      cod=0 if prebuild else inf["cod"], minutes=(lim - q) * ct + (setup if q <= 0 else 0)))
                if q <= 0:
                    continue
                left -= setup + q * ct
                used[s] = used.get(s, 0) + setup + q * ct
                last[s] = p
                for l in lines:
                    stock[l["material"]] = stock.get(l["material"], 0) - l["qty"] * q
                g = _good(q, ctx.scrap(s, p))
                done[oid][s] += g
                runs.append(dict(order=oid, station=s, qty=q, expected_good=g, setup_min=setup, minutes=round(setup + q * ct, 1),
                                 product=p, prebuild=prebuild))
            continue
    return dict(runs=runs, unmet=unmet, held=held, used=used, done=done)


def _late_cost(ctx, sim):
    """Estimated late penalty still to pay after today's plan: each order's finish day is today if
    its last station reaches the order qty, otherwise today + days of remaining work at its busiest
    station (+1 if a station it needs is down). Penalty accrues for each day from due to finish-1."""
    total = 0.0
    for oid, inf in ctx.info.items():
        o, done = ctx.orders[oid], sim["done"][oid]
        if done[inf["route"][-1]] >= o["qty"]:
            finish = ctx.day
        else:
            days = max(math.ceil(max(0, inf["target"][s] - done[s]) * inf["ct"][s] / ctx.cap[s]["nominal"]) for s in inf["route"])
            finish = ctx.day + max(1, days) + (1 if inf["blocked_by"] else 0)
        total += o["penalty_per_day"] * max(0, finish - o["due"])
    return total


def build_draft(master, briefing, outages=None, scrap=None, allow_prebuild=False, consider_overtime=True, run_caps=None, arrivals=None, bom=None):
    """arrivals: {material: qty} expected at the start of today (added to briefing stock; negative = quality hold today).
    bom: {product: [bom lines]} effective today (ECNs applied); default master data."""
    if arrivals:
        stock = dict(briefing.get("stock", {}))
        for k, v in arrivals.items():
            stock[k] = max(0, stock.get(k, 0) + v)
        briefing = dict(briefing, stock=stock)
    cap = effective_capacity(master, briefing, outages)
    ctx = _Ctx(master, briefing, cap, scrap, allow_prebuild, run_caps, bom)
    ot_cost = master["overtime"]["cost_per_min"]
    ot_max = master["overtime"]["max_min_per_station_per_day"]
    overtime, decisions = {}, []
    sim = _simulate(ctx, overtime)
    if consider_overtime:
        for s in sorted(master["stations"]):
            short = [u for u in sim["unmet"] if u["station"] == s and u["reason"] == "capacity"]
            if not short:
                continue
            if cap[s]["full_outage"]:
                decisions.append(f"No overtime at {s}: full outage, overtime adds no usable capacity.")
                continue
            minutes = min(ot_max, int(math.ceil(sum(u["minutes"] for u in short) / 10.0) * 10))
            trial = _simulate(ctx, dict(overtime, **{s: minutes}))
            benefit, cost = _late_cost(ctx, sim) - _late_cost(ctx, trial), minutes * ot_cost
            orders = ", ".join(sorted({u["order"] for u in short}))
            if benefit > cost:
                overtime[s] = minutes
                sim = trial
                decisions.append(f"Overtime {minutes} min at {s} (RM {cost:.0f}) for {orders}: est. late penalty avoided RM {benefit:.0f}.")
            elif benefit > 0 or any(u["cod"] for u in short):
                decisions.append(f"No overtime at {s}: RM {cost:.0f} for {minutes} min exceeds est. penalty avoided RM {benefit:.0f} ({orders}).")
    return _package(ctx, cap, sim, overtime, decisions)


def _package(ctx, cap, sim, overtime, decisions):
    why = []
    for s, c in sorted(cap.items()):
        if c["lost"]:
            why.append(f"{s} {c['status']}: {c['available']}/{c['nominal']} min usable ({c['source']}).")
    held = {}
    for h in sim["held"]:
        held.setdefault((h["station"], h["reason"]), []).append(h)
    for (s, reason), hs in sorted(held.items()):
        why.append(f"{s}: {sum(h['units'] for h in hs)} units not planned ({reason}): " +
                   ", ".join(f"{h['order']} {h['units']}" for h in hs) + ".")
    for r in sim["runs"]:
        if r["prebuild"]:
            why.append(f"Pre-building {r['qty']} {r['order']} at {r['station']} ahead of an outage (allow_prebuild set).")
    risky = sorted((oid for oid, i in ctx.info.items() if i["cod"]), key=lambda x: -ctx.info[x]["cod"])
    for oid in risky:
        i, o = ctx.info[oid], ctx.orders[oid]
        tail = f"; blocked by {', '.join(i['blocked_by'])} being down" if i["blocked_by"] else ""
        why.append(f"{oid} ({i['product']}, due day {o['due']}, RM {o['penalty_per_day']}/day) at risk: slack {i['slack']} day(s){tail}; prioritised.")
    for u in sim["unmet"]:
        if u["cod"] or ctx.orders[u["order"]].get("rush"):
            why.append(f"{u['order']} at {u['station']}: {u['units']} units left unplanned ({u['reason']}).")
    why.extend(decisions)
    runs = [dict(order=r["order"], station=r["station"], qty=r["qty"]) for r in sim["runs"]]
    return dict(
        plan=dict(day=ctx.day, runs=runs, overtime=overtime, purchases=[]),
        projection=sim["runs"], held=sim["held"], unmet=sim["unmet"], explanations=why,
        capacity={s: dict(cap[s], planned=round(sim["used"].get(s, 0), 1), overtime=overtime.get(s, 0)) for s in cap},
        priority=[dict(order=oid, cod=ctx.info[oid]["cod"], slack=ctx.info[oid]["slack"], blocked_by=ctx.info[oid]["blocked_by"])
                  for oid in sorted(ctx.info, key=lambda x: (-ctx.info[x]["cod"], ctx.info[x]["slack"], x))])

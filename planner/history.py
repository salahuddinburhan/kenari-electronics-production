"""Statistics from history/: supplier reliability and the incoming-order pattern used for forecasting.

Supplier history: promised vs actual lead days for past deliveries -> lateness distribution per supplier.
(About 3 rows per supplier-material pair, too few to estimate per material: per-supplier figures are used.)
Order history: 60 days of past orders -> expected new orders per product per day, mean size and requested lead.
"""
import csv
import math
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _rows(name, root=ROOT):
    path = os.path.join(root, "history", name)
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return list(csv.DictReader(f))


def supplier_stats(rows=None):
    rows = _rows("supplier_history.csv") if rows is None else rows
    late = {}
    for r in rows:
        late.setdefault(r["supplier"], []).append(max(0, int(r["actual_lead_days"]) - int(r["promised_lead_days"])))
    out = {}
    for sup, xs in late.items():
        xs = sorted(xs)
        n = len(xs)
        dist = {}
        for x in xs:
            dist[x] = dist.get(x, 0) + 1
        out[sup] = dict(samples=n, on_time=round(sum(1 for x in xs if x == 0) / n, 2), mean_late=round(sum(xs) / n, 2),
                        p80_late=xs[min(n - 1, math.ceil(0.8 * n) - 1)], max_late=xs[-1],
                        dist={k: v / n for k, v in sorted(dist.items())})
    return out


def order_stats(rows=None, days=60):
    """Per product: orders per working day, mean qty, mean requested lead days; plus overall rush share."""
    rows = _rows("orders_history.csv") if rows is None else rows
    if not rows:
        return dict(days=days, products={}, orders_per_day=0, rush_share=0)
    span = max(days, max(int(r["order_day"]) for r in rows) - min(int(r["order_day"]) for r in rows) + 1)
    prods = {}
    for r in rows:
        p = prods.setdefault(r["product"], dict(n=0, qty=0, lead=0))
        p["n"] += 1; p["qty"] += int(r["qty"]); p["lead"] += int(r["requested_lead_days"])
    out = {k: dict(orders=v["n"], per_day=v["n"] / span, mean_qty=v["qty"] / v["n"], mean_lead=v["lead"] / v["n"]) for k, v in prods.items()}
    return dict(days=span, products=out, orders_per_day=len(rows) / span,
                rush_share=sum(1 for r in rows if r.get("rush") == "Y") / len(rows))


_cache = {}


def load():
    if "h" not in _cache:
        _cache["h"] = dict(suppliers=supplier_stats(), orders=order_stats())
    return _cache["h"]

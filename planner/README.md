# Production planner (Milestone 1)

Deterministic draft for the open simulator day, validated by dry run only. It never submits a live plan.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp -n .env.example .env
.venv/bin/python app/server.py                       # simulator on :8090
.venv/bin/python -m planner                          # draft + dry run, prints plan and reasons
.venv/bin/python -m planner --outage S2              # confirmed full S2 outage (no message parsing)
.venv/bin/python -m planner --outage S2:240 --json   # partial outage, full JSON output
.venv/bin/python -W ignore -m unittest discover -s tests -v
```

The planner CLI and simulator use settings in the root `.env`. If you change
`SIM_PORT`, the CLI uses the new port automatically unless you set `SIM_URL`
or pass `--base`.

Interface for Milestone 2:

```python
from planner import ApiClient, plan_day
r = plan_day(ApiClient.http(base), outages={"S2": 480}, scrap={"S5": 0.04})
# r["ok"], r["plan"] (validated plan to submit after approval), r["draft"]["explanations"],
# r["draft"]["projection"|"held"|"unmet"|"capacity"|"priority"], r["validation"]["attempts"|"changes"|"outcomes"]
```

`outages` = minutes lost today per station (from parsed messages); `scrap` = yield overrides per station or `(station, product)`. Both override the briefing.

## Materials and replenishment (Milestone 3)

`planner/materials.py` (`material_plan(master, briefing, facts)`), `planner/history.py` (statistics from `history/`).
The service calls it on every refresh (cached on briefing + facts; ~0.1–0.2 s) and puts the purchases whose decision
day has come into the same plan, dry run and approval as production.

| Step | How |
| --- | --- |
| Confirmed demand | Our production planner run forward day by day with unlimited material (routing, WIP, known outages, yield), × BOM effective on each day (ECNs from messages). Per day, order and consuming station. |
| Forecast demand | `history/orders_history.csv`: rate and mean size per product (2.1 orders/day); orders arrive from tomorrow, start the day they arrive, one station per day, due = arrival + mean requested lead. Kept separate; shown with its assumptions. |
| Supply | Briefing stock; quality holds dated once (before today = already in stock, today = after arrivals, future = on that day); POs: original promise, revised ETA from notices (in message order, only POs placed before the notice, repeated notice once), history slip (p80) as risk only, never added on top of a notice. Overdue PO without notice: assumed tomorrow, flagged. |
| Walk | Per day: arrivals, then holds, then confirmed, then forecast. First negative balance = shortage (confirmed before forecast). |
| Options | Wait, reschedule (earliest due first), normal purchase per supplier, expedite. Each sized several ways (bridge to next supply, confirmed need, full need to arrival + 5 days), rounded exactly like the simulator (MOQ, multiple). Cost = late penalty still expected (normal: weighted by the supplier's historical slip distribution) + expedite premium + local price premium + holding of extra stock + obsolete exposure (part phased out by an ECN). |
| Decision day | Normal: last order day − supplier p80 slip; expedite: shortage day − 2. Forecast-only: early warning while an in-time normal order can still be placed later; never expedited. Due today → purchase in the plan; otherwise flagged with its decision day. |

Validation: the dry run must execute each purchase with the shown supplier, quantity, expedite flag and arrival day,
otherwise the revision fails (`planner/validate.py`). With the AI unavailable, narrow rules in `planner/extract.py`
read supplier delays, ECNs and quality holds (marked "fallback rules", never breakdowns).

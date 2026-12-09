# System design

## Users and daily flow

Planners review revisions, inspect the evidence and approve or reject the full daily plan. Viewers can sign in to monitor the same production, machine and material data. The simulator provides the order book, WIP, station state, stock, open purchase orders and inbox.

1. A simulator event triggers a briefing refresh. Polling backs up the event stream.
2. The extractor turns unstructured notices into validated planning facts. The structured order book remains authoritative for order changes.
3. The planner applies facts to production and replenishment, sends the proposed plan to the simulator as a dry run, then publishes a revision with the before-and-after quantities and reasons.
4. A planner reviews the revision and approves it. The service rechecks the current day and simulator state before submission. The simulator executes immediately in manual mode or at the cutoff in auto mode.

## Architecture and AI split

| Component | Responsibility |
| --- | --- |
| Simulator and transport | Supplies master data, briefing, events, validation and execution under simulator constraints. [Simulator](../../app/) |
| Inbox extraction | A versioned prompt and structured schema capture changes such as breakdowns, supplier delays and engineering changes. Uncertainty stays visible. OpenAI can use a bounded read-only station lookup for equipment names. [Extractor](../../planner/extract.py) |
| Production rules | Use routing, WIP, material stock, setup times, yield, remaining capacity and late-penalty risk. Compare the estimated benefit of overtime with its cost and carry on with work that can proceed around an outage. [Production planner](../../planner/production.py) |
| Replenishment rules | Project confirmed demand and separate history-based forecast demand. Apply the effective BOM, quality holds, revised purchase-order ETAs and supplier reliability. Compare waiting, rescheduling, normal purchasing and expediting. [Materials planner](../../planner/materials.py) |
| Service and dashboard | Manage revisions, explain changes and provide drill-downs. The three-day outlook and tomorrow's provisional station schedule share a stock- and capacity-constrained projection. [Planning service](../../planner/service.py) · [Outlook](../../planner/outlook.py) |

The model handles language and can consult a small master-data directory. Deterministic code controls quantities, cost trade-offs, validation and submission. This keeps planning decisions traceable to validated inputs, simulator results and human approval.

## Dashboard screens

These screenshots use an isolated practice run with a Day 6 S2 outage and a synthetic account.

| Screen | What it helps the planner decide |
| --- | --- |
| [Overview](evidence/01-overview.png) | See the incident, affected orders, urgent materials and the scope of approval. |
| [Production](evidence/02-production.png) | Find an order, check due dates and inspect station progress, planned runs and constraints. |
| [Tomorrow’s production plan](evidence/03-tomorrow.png) | Preview planned units and held work by station using the stated recovery and material assumptions. |
| [Machines and capacity outlook](evidence/04-machines.png) | Check status, capacity, planned load and remaining buffer, including the next three planning days when available. |
| [Materials](evidence/05-materials.png) | Prioritise shortages and inspect purchase recommendations, expected arrivals and stock coverage. |

## Approval, security and load

- Signed-in viewers can read the dashboard. Planners can also approve, reject and retry. The dashboard renders inbox content as text. API responses are marked `no-store`. Keep the local simulator bound to localhost and store credentials in a private `.env`.
- Extraction uses a fixed tool allowlist, a response schema, master-data validation, bounded retries and deadlines, local traces and deterministic fallback. The station lookup can read station identity and regular shift minutes. Submission belongs to the planner workflow.
- Bounded event queues coalesce bursts. The service caches material calculations and snapshots and limits concurrent extraction workers. Revision checks and the simulator's state check keep competing approvals from executing the same plan twice.

[Access, load and tool evidence](evaluation.md#correctness-speed-and-load)

## Operating assumptions

The outlook assumes the current-day draft or submitted plan runs as projected and expected receipts arrive. Future capacity uses regular shifts and displays recovery uncertainty. Supplier slips, tomorrow's incoming orders and unconfirmed repairs can change the projection. The evaluated deployment is local, with synthetic factory data.

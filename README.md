# Kenari Electronics Production Planner

An AI-assisted planning system for a simulated electronics factory. It uses orders, station capacity, inventory and factory messages to revise production and material purchasing plans. A planner reviews each proposed revision and approves it before the simulator executes it.

![Kenari Electronics planner dashboard](handoff/submission/evidence/01-overview.png)

## What the system does

- **Overview** shows what changed, which orders are affected, and what the planner recommends.
- **Production** shows today's queue and a provisional schedule for tomorrow by station.
- **Machines** shows station availability, repair estimates and the next three planning days of capacity.
- **Materials** shows projected shortages, supplier arrival estimates and purchasing recommendations.

The AI extracts structured facts from incoming messages. Planning rules use those facts to calculate runs and purchases. The simulator checks the proposed plan in a dry run before it reaches the approval screen. The default configuration uses rules for message extraction, so the practice run works without an API key.

## Run locally

From the repository root, install dependencies and create the local settings file.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp -n .env.example .env
```

In `.env`, set `KENARI_USERS` to a planner account in `name:planner:token` format. Choose your own name and private token.

Start the simulator and dashboard in separate terminals from the repository root.

```sh
.venv/bin/python app/server.py
```

```sh
.venv/bin/python dashboard/server.py
```

Open the [local dashboard](http://127.0.0.1:8100/) and sign in using the account name and token. The default simulator is in manual mode, so approving a plan runs it and advances the day.

## Practice demo

With both services running and `ALLOW_RESET=1`, run the first command in a third terminal to reset the practice simulator to Day 6. Wait for the dashboard to show a verified draft. Run the second command to inject an S2 breakdown, then open **Compare drafts** to review the revised plan.

```sh
.venv/bin/python tools/demo.py prepare
.venv/bin/python tools/demo.py breakdown
```

## Documentation

- Setup, configuration and verification commands in the [hand-in guide](HAND_IN.md).
- Architecture, human approval, security and screenshots in the [design report](handoff/submission/design.md).
- Baseline comparison, parsing checks, replan timing, load checks and AI spend in the [evaluation report](handoff/submission/evaluation.md).

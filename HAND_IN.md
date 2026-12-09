# Kenari Electronics production planner

The system replans production and replenishment as factory conditions change. A planner reviews the changes and approves a simulator-validated daily plan.

**Submission package ready.** It contains the source code, run instructions, design, dashboard screenshots, and evaluation with cost estimates.

## Run the application

From the extracted project root, create an environment and install dependencies.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp -n .env.example .env
```

In `.env`, set `KENARI_USERS` with your own private values. Replace each placeholder before launching.

```dotenv
KENARI_USERS=reviewer:planner:replace-with-private-token,observer:viewer:replace-with-another-private-token
```

Start the simulator and dashboard in separate terminals.

```sh
.venv/bin/python app/server.py
.venv/bin/python dashboard/server.py
```

Open the [planner dashboard](http://127.0.0.1:8100/). Enter the account name and its token in the sign-in form. The template starts in manual practice mode with rules fallback, so an AI account is optional for setup. To enable live GPT-6 Luna extraction, configure `KENARI_PROVIDER=openai`, `KENARI_AI=on`, `KENARI_MODEL=gpt-6-luna` and a private `OPENAI_API_KEY` in `.env`. [Dashboard settings](dashboard/README.md)

## Implementation and evidence

| Feature or check | Where to review it |
| --- | --- |
| Understand inbox changes, forecast materials, replan production and explain changes | [System design and AI split](handoff/submission/design.md) · [Planner code](planner/) |
| Planner visibility for orders, stations, materials and plan changes | [Dashboard screenshots](handoff/submission/design.md#dashboard-screens) |
| Human approval, access, fallback, concurrent load and AI harness | [System design](handoff/submission/design.md#approval-security-and-load) · [Verification results](handoff/submission/evaluation.md#correctness-speed-and-load) |
| Factory evaluation, parsing accuracy, replan latency and AI cost | [Evaluation and cost](handoff/submission/evaluation.md) |

## Reproduce the checks

```sh
.venv/bin/python -B -W ignore -m unittest discover -s tests
KENARI_TRACE= .venv/bin/python -B -W ignore tools/run_scenarios.py
.venv/bin/python -B -W ignore tools/verify_phase2.py --viewers 24
```

These checks use isolated simulator instances. The load harness makes local HTTP requests.

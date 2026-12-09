# Planner dashboard (Milestones 2–3): Approval First

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp -n .env.example .env
.venv/bin/python app/server.py                   # simulator, first terminal
.venv/bin/python dashboard/server.py             # dashboard http://127.0.0.1:8100
```

Both commands load the root `.env` on startup. Use one `KEY=value` per line.
Put comments on separate lines. Values may be quoted, and existing terminal
environment variables take precedence. Restart the corresponding process
after editing settings.

- **Local sign-in** — set `KENARI_USERS=name:planner:token` or
  `KENARI_USERS=name:viewer:token` in `.env`. Use commas between users.
  Both roles can read planning data after sign-in. Planners can approve, reject,
  and retry validation. The simulator is a separate service intended for localhost.
  You can instead provide the same records one per line in `config/users.local`.
- **Simulator connection** — the dashboard uses `SIM_PORT` on the local machine.
  Set `SIM_URL` to use a different simulator. `SIM_HTTP_TIMEOUT` sets request
  timeout and `KENARI_REFRESH_EVERY` sets the backup polling interval in seconds.
- **AI extraction** — the template starts with `KENARI_AI=off` for the rules
  fallback. Set `KENARI_AI=on` and choose `KENARI_PROVIDER=anthropic` with
  Anthropic credentials, or `KENARI_PROVIDER=openai` with `OPENAI_API_KEY` and
  `KENARI_MODEL=gpt-6-luna`. OpenAI can call a read-only station directory when
  a message names equipment without its station code. Set `KENARI_AI_TOOLS=off`
  to disable the lookup. The effort, timeout and trace path are in the
  template. Keep real credentials in your local `.env`.

For the S2 breakdown and supplier delay demo, set `ALLOW_RESET=1` in `.env`
and run:

```bash
.venv/bin/python tools/demo.py prepare     # practice1 without E046, baseline replayed to Day 6
.venv/bin/python tools/demo.py breakdown   # S2 reflow oven down (E046 loss and message)
.venv/bin/python tools/demo.py delay       # KL Trade deliveries due Day 6 arrive Day 8
```

Flow: simulator SSE → refresh `/briefing` → extract facts from new messages (validated against master data and day) →
planning inputs → `plan_day` (draft + dry runs) → revision → planner approves the latest revision → live `POST /plan`.
Every refresh and every approval re-runs the dry run, so changes the briefing does not show still invalidate a draft.

Milestone 3: the review card lists **Purchases in this plan** (before/after, supplier, quantity and arrival day confirmed by
the dry run, value, premium, penalty avoided; reason on hover; "details" opens the material). **Material watch** lists
shortages first with status and decision day. **Materials** shows shortages and decisions (first short day, last normal-order
day, decision day, recommendation), forecast assumptions and supplier reliability, ECNs and holds, and every material with
its 10-day balance strip; expanding one shows the day-by-day walk, demand by order and station (forecast in italics),
supply with promised vs expected arrival and uncertainty, and the option comparison.
